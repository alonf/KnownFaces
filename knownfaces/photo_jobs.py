"""Home-side durable analysis requests. Only the remote MCP process runs a worker."""

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import logging
import sqlite3
from threading import Event, Thread
import time

from .store import Missing

MAX_ATTEMPTS = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_analysis_jobs (
 snapshot TEXT PRIMARY KEY REFERENCES ring_photos ON DELETE CASCADE,
 state TEXT NOT NULL, reason TEXT, attempts INTEGER NOT NULL DEFAULT 0,
 ready_at REAL NOT NULL DEFAULT 0);
"""
READY = """SELECT j.snapshot,p.owner,p.event,j.attempts FROM photo_analysis_jobs j
 JOIN ring_photos p ON p.id=j.snapshot
 WHERE j.state='analyzing' OR (j.state='waiting' AND j.ready_at<=?)
 ORDER BY j.ready_at,j.rowid LIMIT 1"""


def trace(stage, sid, event, **fields):
    # A source event key is caller-controlled and can contain personal information.
    logging.getLogger("uvicorn.error").info(
        "photo_analysis %s",
        json.dumps(
            dict(
                stage=stage,
                snapshotId=sid,
                eventKeyHash=sha256(event.encode()).hexdigest(),
                **fields,
            )
        ),
    )


def request(db, photo, reason=None, *, reanalyze=False):
    sid = photo["id"]
    if reason:
        if photo["status"] not in ("pending", "failed"):
            return
        db.execute(
            "INSERT OR IGNORE INTO photo_analysis_jobs(snapshot,state,reason) VALUES(?,'not_run',?)",
            (sid, reason),
        )
    elif reanalyze or photo["status"] in ("pending", "failed"):
        db.execute(
            """INSERT INTO photo_analysis_jobs(snapshot,state) VALUES(?,'waiting')
            ON CONFLICT(snapshot) DO UPDATE SET state='waiting',reason=NULL,attempts=0,ready_at=0
            WHERE state='not_run' OR (? AND state IN ('complete','failed'))""",
            (sid, reanalyze),
        )


def progress(db, photo):
    row = db.execute(
        "SELECT state,reason FROM photo_analysis_jobs WHERE snapshot=?", (photo["id"],)
    ).fetchone()
    if row:
        return dict(state=row["state"], reason=row["reason"])
    if photo["status"] == "pending":
        return dict(state="not_run", reason="no_recorded_request")
    return dict(
        state="failed" if photo["status"] == "failed" else "complete", reason=None
    )


class AnalysisWorker:
    def __init__(self, store):
        self.store = store
        self.wake = Event()
        self.stop = Event()

    def start(self):
        self.stop.clear()
        self.thread = Thread(target=self.run, name="photo-analysis", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.thread.join()

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if self.step():
                    continue
            except sqlite3.OperationalError:
                logging.getLogger("uvicorn.error").warning(
                    "Photo analysis database temporarily unavailable"
                )
            self.wake.wait(1)

    def step(self):
        store = self.store
        with store.connection() as db:
            if not db.execute(READY, (time.time(),)).fetchone():
                return False
        # Crash-released, cross-process worker lock. Inference never holds this
        # transaction on the gallery itself. A successor can reclaim 'analyzing'.
        with closing(
            sqlite3.connect(str(store.path) + ".analysis-lock", timeout=0)
        ) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return False
                raise
            with store.connection(write=True) as db:
                job = db.execute(READY, (time.time(),)).fetchone()
                if not job:
                    return False
                sid, owner, event, attempts = job
                if not store.policy.recognize_enabled or attempts >= MAX_ATTEMPTS:
                    state, reason = (
                        ("failed", "interrupted")
                        if store.policy.recognize_enabled
                        else ("not_run", "disabled")
                    )
                    db.execute(
                        "UPDATE photo_analysis_jobs SET state=?,reason=? WHERE snapshot=?",
                        (state, reason, sid),
                    )
                    return True
                db.execute(
                    "UPDATE photo_analysis_jobs SET state='analyzing',reason=NULL,attempts=attempts+1 WHERE snapshot=?",
                    (sid,),
                )
            trace("started", sid, event, attempt=attempts + 1)
            try:
                result = store.analyze(owner, sid, job=True)
                trace("finished", sid, event, result=result["status"])
                return True
            except Missing:
                state, reason = "not_run", "snapshot_unavailable"
            except Exception as exc:
                state = "waiting" if attempts + 1 < MAX_ATTEMPTS else "failed"
                reason = "processing_error"
                trace(
                    "attempt_failed",
                    sid,
                    event,
                    errorType=type(exc).__name__,
                    attempt=attempts + 1,
                )
            with store.connection(write=True) as db:
                db.execute(
                    "UPDATE photo_analysis_jobs SET state=?,reason=?,ready_at=? WHERE snapshot=?",
                    (state, reason, time.time() + 2**attempts, sid),
                )
            return True

    async def result(self, owner, sid):
        self.wake.set()
        while True:
            if not await asyncio.to_thread(self.pending, sid):
                record = await asyncio.to_thread(self.store.read, owner, sid)
                record.pop("nextPhotosCursor", None)
                return record
            await asyncio.sleep(0.08)

    def pending(self, sid):
        with self.store.connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM photo_analysis_jobs WHERE snapshot=? AND state IN ('waiting','analyzing')",
                    (sid,),
                ).fetchone()
                is not None
            )
