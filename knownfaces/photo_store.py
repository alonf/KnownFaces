"""Home-only original photos, per-photo observations and consented references."""

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import json
import os
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID
from itertools import chain, groupby
from io import BytesIO

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from .store import Conflict, Missing, Store, label, one, timestamp, uid
from .vision import Face
from . import body_matching, photo_jobs
from .photo_alert import recognition_fields
from .person_detection import body_boxes, contains, grade, regional_faces, within_people

MAX_PHOTO = 4 * 1024 * 1024
MAX_BASE64 = 4 * ((MAX_PHOTO + 2) // 3)

# Keep the original SQLite table names for compatibility with installed galleries.
SCHEMA = """
CREATE TABLE IF NOT EXISTS ring_photos (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, location TEXT NOT NULL, camera TEXT NOT NULL, event TEXT NOT NULL,
 captured TEXT NOT NULL, expires TEXT NOT NULL, digest TEXT NOT NULL, original BLOB NOT NULL,
 width INTEGER NOT NULL, height INTEGER NOT NULL, status TEXT NOT NULL, observations TEXT NOT NULL,
 face_results TEXT NOT NULL DEFAULT '[]', source_key TEXT NOT NULL,
 UNIQUE(location,camera,event));
CREATE TABLE IF NOT EXISTS ring_faces (
 id TEXT PRIMARY KEY, snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE,
 box TEXT NOT NULL, score REAL NOT NULL, vector BLOB NOT NULL, crop BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS ring_refs (
 face TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES people ON DELETE CASCADE,
 sample TEXT NOT NULL REFERENCES samples ON DELETE CASCADE, owner TEXT NOT NULL, approved TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_reference_requests (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, request_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, PRIMARY KEY(snapshot,request_id));
CREATE TABLE IF NOT EXISTS photo_reference_people (
 person TEXT PRIMARY KEY REFERENCES people ON DELETE CASCADE, owner TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_reference_consent (
 face TEXT PRIMARY KEY REFERENCES ring_refs ON DELETE CASCADE, confirmed_name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_reference_bindings (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL,
 person TEXT NOT NULL REFERENCES people ON DELETE CASCADE, name TEXT NOT NULL, PRIMARY KEY(snapshot,target));
CREATE TABLE IF NOT EXISTS matching_consent_events (person TEXT NOT NULL REFERENCES people ON DELETE CASCADE,owner TEXT NOT NULL, at TEXT NOT NULL,face INTEGER NOT NULL,body INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS participant_consent_history ON matching_consent_events(owner,person);
CREATE TABLE IF NOT EXISTS person_body_samples (
 snapshot TEXT NOT NULL, target TEXT NOT NULL, person TEXT NOT NULL REFERENCES matching_participants ON DELETE CASCADE,
 digest TEXT NOT NULL, model TEXT NOT NULL, vector BLOB NOT NULL, PRIMARY KEY(snapshot,target));
CREATE INDEX IF NOT EXISTS body_sample_person ON person_body_samples(person);
CREATE TABLE IF NOT EXISTS body_match_evidence (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL,
 sample_snapshot TEXT NOT NULL, sample_target TEXT NOT NULL, score REAL NOT NULL,
 PRIMARY KEY(snapshot,target,sample_snapshot,sample_target),
 FOREIGN KEY(sample_snapshot,sample_target) REFERENCES person_body_samples(snapshot,target) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS body_match_sample ON body_match_evidence(sample_snapshot,sample_target);
CREATE TABLE IF NOT EXISTS matching_decisions (snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE,target TEXT NOT NULL, at TEXT NOT NULL, result TEXT NOT NULL, person TEXT REFERENCES people ON DELETE SET NULL);
CREATE TABLE IF NOT EXISTS person_tag_outcomes (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL,
 outcome TEXT NOT NULL, PRIMARY KEY(snapshot,target));
CREATE TABLE IF NOT EXISTS ring_sightings (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE,
 person TEXT NOT NULL REFERENCES people ON DELETE CASCADE, PRIMARY KEY(snapshot,person));
CREATE TABLE IF NOT EXISTS ring_changes (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL, actor TEXT NOT NULL,
 at TEXT NOT NULL, operation TEXT NOT NULL, revision INTEGER NOT NULL,
 owner_approved INTEGER NOT NULL, subject_opted_in INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS photo_edits (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL,
 request_id TEXT, fingerprint TEXT NOT NULL, action TEXT NOT NULL, candidate TEXT,
 name TEXT, person TEXT, UNIQUE(snapshot,request_id));
CREATE INDEX IF NOT EXISTS photo_edits_target ON photo_edits(snapshot,target);
CREATE TABLE IF NOT EXISTS photo_geometry_undo (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL,
 edit_number INTEGER NOT NULL, before_state TEXT NOT NULL, after_state TEXT NOT NULL,
 old_vector BLOB, old_crop BLOB, PRIMARY KEY(snapshot,target,edit_number));
CREATE TABLE IF NOT EXISTS photo_queue_edits (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, request_id TEXT NOT NULL,
 revision INTEGER NOT NULL, state TEXT NOT NULL, observation_edits INTEGER NOT NULL,
 PRIMARY KEY(snapshot,request_id), UNIQUE(snapshot,revision));
CREATE INDEX IF NOT EXISTS photo_review_recent ON ring_photos(owner,captured DESC,id DESC);
CREATE TABLE IF NOT EXISTS photo_cursor_key (singleton INTEGER PRIMARY KEY CHECK(singleton=1), key BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS photo_page_handles (
 handle TEXT PRIMARY KEY, cursor TEXT NOT NULL UNIQUE, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_migrations (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ring_alerts (
 owner TEXT NOT NULL, location TEXT NOT NULL, camera TEXT NOT NULL, event TEXT NOT NULL, at TEXT NOT NULL,
 delivery_key TEXT NOT NULL UNIQUE, decision TEXT, snapshot TEXT, delivered INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(owner,location,camera,event));
CREATE TABLE IF NOT EXISTS alert_body_evidence (
 delivery_key TEXT NOT NULL REFERENCES ring_alerts(delivery_key) ON DELETE CASCADE,
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL, person TEXT NOT NULL,
 sample_snapshot TEXT NOT NULL, sample_target TEXT NOT NULL, score REAL NOT NULL,
 PRIMARY KEY(delivery_key,target,sample_snapshot,sample_target),
 FOREIGN KEY(sample_snapshot,sample_target) REFERENCES person_body_samples(snapshot,target) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS alert_body_sample ON alert_body_evidence(sample_snapshot,sample_target);
CREATE TABLE IF NOT EXISTS ring_deleted (source_key TEXT PRIMARY KEY, expires TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS ring_tombstone AFTER DELETE ON ring_photos
BEGIN
 INSERT OR REPLACE INTO ring_deleted VALUES(OLD.source_key,OLD.expires);
 UPDATE ring_alerts SET decision=NULL,snapshot=NULL WHERE snapshot=OLD.id;
END;
"""


REVIEW_COLUMNS = "id,owner,location,camera,event,captured,expires,digest,width,height,status,observations,face_results"


def set_matching_consent(db, owner, person, face, body):
    prior = db.execute(
        "SELECT owner FROM matching_participants WHERE person=?", (person,)
    ).fetchone()
    if prior and prior[0] != owner:
        raise PermissionError("Participant belongs to a different owner")
    db.execute(
        """INSERT INTO matching_participants VALUES(?,?,?,?,?) ON CONFLICT(person) DO UPDATE SET
        face=excluded.face,body=excluded.body,approved_at=excluded.approved_at WHERE owner=excluded.owner""",
        (
            person,
            owner,
            int(face),
            int(body),
            timestamp(),
        ),
    )
    if not body:
        db.execute("DELETE FROM person_body_samples WHERE person=?", (person,))
    if not face:
        db.execute(
            "DELETE FROM samples WHERE id IN (SELECT sample FROM ring_refs WHERE person=? AND owner=?)",
            (person, owner),
        )
    # The same cached gallery serves future comparisons after withdrawal or renewed consent.
    db.execute("UPDATE metadata SET gallery_revision=gallery_revision+1")
    db.execute(
        "INSERT INTO matching_consent_events VALUES(?,?,?,?,?)",
        (
            person,
            owner,
            timestamp(),
            int(face),
            int(body),
        ),
    )


def owner_id(policy):
    return hashlib.sha256(
        f"{policy.tenant_id}:{policy.authorized_user_oid}:{policy.connector_id}".encode()
    ).hexdigest()


def check_event(db, location, camera, event):
    key = hashlib.sha256(json.dumps([location, camera, event]).encode()).hexdigest()
    if db.execute(
        "SELECT 1 FROM ring_deleted WHERE source_key=? AND expires>?",
        (key, timestamp()),
    ).fetchone():
        raise Missing("Snapshot was withdrawn")
    return key


def raster(data):
    if not 0 < len(data) <= MAX_PHOTO:
        raise ValueError("Photo exceeds intake limit")
    with Image.open(BytesIO(data)) as im:
        if (
            im.format not in {"JPEG", "PNG"}
            or getattr(im, "n_frames", 1) != 1
            or im.width * im.height > 12_000_000
        ):
            raise ValueError("Expected a single JPEG or PNG of at most 12 megapixels")
        return ImageOps.exif_transpose(im).convert("RGB")


def reconcile_manual(manual, detected, face_regions):
    """Keep the owner's original region and journal only for an unambiguous detection."""
    candidates = [[] for _ in manual]
    claimants = [0] * len(detected)
    for i, item in enumerate(manual):
        x, y, w, h = item["box"]
        for j, region in enumerate(detected):
            dx, dy, dw, dh = region["box"]
            # A face found inside a manually drawn body can be much smaller
            # than that body. Keep ambiguous groups in the same two-sided check.
            if (
                region["source"] == "face"
                and x <= dx
                and y <= dy
                and dx + dw <= x + w
                and dy + dh <= y + h
            ):
                fid = region.get("faceId")
                compatible = (
                    fid is not None
                    and item.get("faceId") in (None, fid)
                    and (
                        not item.get("faceBox")
                        or contains(item["faceBox"], region["box"])
                    )
                )
                candidates[i].append((j, compatible))
                claimants[j] += 1
                continue
            intersection = max(0, min(x + w, dx + dw) - max(x, dx)) * max(
                0, min(y + h, dy + dh) - max(y, dy)
            )
            union = w * h + dw * dh - intersection
            iou = intersection / union if union > 0 else 0
            # Count plausible competitors on both sides before accepting a strong match.
            if iou >= 0.5:
                candidates[i].append((j, iou >= 2 / 3))
                claimants[j] += 1

    merged = set()
    for item, matches in zip(manual, candidates):
        if len(matches) == 1:
            j, strong = matches[0]
            if strong and claimants[j] == 1:
                fid = detected[j].get("faceId")
                region = item.get("faceBox")
                if fid and (
                    not region
                    or (fid in face_regions and contains(region, face_regions[fid]))
                ):
                    item["faceId"] = item.get("faceId") or fid
                item["revision"] += 1
                merged.add(j)
    return [region for j, region in enumerate(detected) if j not in merged] + manual


# 32-byte canonical UTC timestamp, 16 UUID bytes and a SHA-256 MAC, unpadded.
CURSOR_PATH = r"v1_[A-Za-z0-9_-]{107}"


def cursor_mac(key, actor, section, position):
    context = f"photo-review/v1/{actor}/{section}/".encode()
    return hmac.digest(key, context + position, "sha256")


def page_cursor(key, actor, section, last):
    position = last["capturedAt"].encode("ascii") + UUID(last["snapshotId"]).bytes
    packed = position + cursor_mac(key, actor, section, position)
    return "v1_" + base64.urlsafe_b64encode(packed).rstrip(b"=").decode()


def page_position(key, actor, section, cursor):
    if not re.fullmatch(CURSOR_PATH, cursor):
        raise ValueError("Invalid review cursor")
    encoded = cursor[3:].encode("ascii")
    packed = base64.urlsafe_b64decode(encoded + b"=")
    position, signature = packed[:-32], packed[-32:]
    if not hmac.compare_digest(
        signature, cursor_mac(key, actor, section, position)
    ) or (base64.urlsafe_b64encode(packed).rstrip(b"=") != encoded):
        raise ValueError("Invalid review cursor")
    return position[:32].decode("ascii"), str(UUID(bytes=position[32:]))


def observation(box, source):
    return dict(
        personObservationId=uid(),
        box=box,
        source=source,
        faceId=None,
        modelResult="no_usable_face",
        ownerLabel=None,
        revision=0,
    )


def authorize_row(db, policy, actor, sid):
    photo = one(
        db,
        "SELECT * FROM ring_photos WHERE id=? AND owner=? AND expires>?",
        (str(sid), actor, timestamp()),
    )
    if (
        not policy.photo_review
        or UUID(str(sid)) in policy.photo_review.revoked_snapshots
        or photo["location"] != actor
        or actor != owner_id(policy)
    ):
        raise Missing("Snapshot unavailable")
    return photo


def revision_of(photo):
    return hashlib.sha256((photo["id"] + ":" + photo["digest"]).encode()).hexdigest()


def view(photo, review, db):
    people = json.loads(photo["observations"])
    faces = json.loads(photo["face_results"])
    # Linked face and person share a single correction target. An ambiguous face
    # remains independently selectable and never inherits a nearby body's edits.
    targets = people + [f for f in faces if not f["personObservationId"]]
    edits = {}
    for row in db.execute(
        "SELECT * FROM photo_edits WHERE snapshot=? ORDER BY rowid", (photo["id"],)
    ):
        count, stack = edits.setdefault(row["target"], [0, []])
        edits[row["target"]][0] = count + 1
        if row["action"] == "undo":
            stack.pop()
        else:
            stack.append(row)
    references = {
        r["face"]: dict(personId=r["person"], name=r["full_name"])
        for r in db.execute(
            """SELECT r.face,r.person,p.full_name FROM ring_refs r
            JOIN ring_faces f ON f.id=r.face JOIN people p ON p.id=r.person WHERE f.snapshot=?""",
            (photo["id"],),
        )
    }
    bindings = {
        r["target"]: r
        for r in db.execute(
            "SELECT * FROM photo_reference_bindings WHERE snapshot=?", (photo["id"],)
        )
    }
    outcomes = {
        r["target"]: json.loads(r["outcome"])
        for r in db.execute(
            "SELECT target,outcome FROM person_tag_outcomes WHERE snapshot=?",
            (photo["id"],),
        )
    }
    dismissed = []
    linked = {}
    for item in targets:
        key = item.get("personObservationId") or item["faceId"]
        count, stack = edits.get(key, (0, []))
        item["revision"] = item.get("revision", 0) + count
        item["canUndo"] = bool(stack)
        raw = item.get("modelMatch")
        if raw and raw.get("modality") == "body":
            score = db.execute(
                """SELECT max(e.score) FROM body_match_evidence e
                JOIN person_body_samples s ON (s.snapshot,s.target)=(e.sample_snapshot,e.sample_target)
                JOIN matching_participants m ON m.person=s.person
                WHERE e.snapshot=? AND e.target=? AND s.person=? AND m.owner=? AND m.body=1
                AND s.model=? AND s.digest<>?""",
                (
                    photo["id"],
                    key,
                    raw["personId"],
                    photo["owner"],
                    body_matching.VERSION,
                    photo["digest"],
                ),
            ).fetchone()[0]
            # Pre-upgrade decisions have no verifiable sample provenance.
            if score is None:
                item.update(modelMatch=None, modelResult="no_match")
            else:
                item["modelMatch"] = dict(raw, similarity=round(score, 4))

        name = item.get("ownerLabel")
        person = None
        hidden = False
        for decision in stack:
            if decision["action"] == "dismiss":
                hidden = True
            elif decision["action"] in ("reject", "label"):
                if (
                    decision["candidate"]
                    and raw
                    and decision["candidate"] == raw["personId"]
                ):
                    item.update(modelMatch=None, modelResult="no_match")
                # A rejection changes the model evidence. Only an explicit name
                # (or a label edit, including a clear) changes the owner's assertion.
                if decision["action"] == "label" or decision["name"] is not None:
                    name, person = decision["name"], decision["person"]
        item["reference"] = references.get(item.get("faceId"))
        if key in outcomes:
            item["tagOutcome"] = outcomes[key]
        if name and not person and key in bindings and bindings[key]["name"] == name:
            person = bindings[key]["person"]
        item["ownerLabel"] = name
        match = item.get("modelMatch")
        if name:
            person = person or (
                match["personId"] if match and name == match["name"] else None
            )
            item.update(result="confirmed", identity={"name": name, "personId": person})
        else:
            item.update(
                result=photo["status"]
                if photo["status"] in ("pending", "failed")
                else item["modelResult"],
                identity=match,
            )
        if hidden:
            dismissed.append(
                dict(
                    targetId=key,
                    revision=item["revision"],
                    box=item["box"],
                    faceId=item.get("faceId"),
                    reference=item["reference"],
                )
            )
        if item.get("faceId") and item.get("personObservationId"):
            linked[item["faceId"]] = item
    hidden_ids = {t["targetId"] for t in dismissed}
    people = [p for p in people if p["personObservationId"] not in hidden_ids]
    faces = [
        f for f in faces if (f["personObservationId"] or f["faceId"]) not in hidden_ids
    ]
    for f in faces:
        if f["faceId"] in linked:
            f.update(
                {
                    # A manually marked person carries no model match.
                    k: linked[f["faceId"]].get(k)
                    for k in (
                        "result",
                        "identity",
                        "ownerLabel",
                        "modelMatch",
                        "modelResult",
                        "reference",
                        "revision",
                    )
                }
            )
    active = people + [f for f in faces if not f["personObservationId"]]
    status = photo["status"]
    if status not in ("pending", "failed"):
        status = (
            "match"
            if any(
                t["modelResult"] == "match"
                and t.get("modelMatch")
                and t["identity"]
                and t["identity"].get("personId") == t["modelMatch"]["personId"]
                for t in active
            )
            else "confirmed"
            if any(t["ownerLabel"] for t in active)
            else "possible_body"
            if any(t["result"] == "possible_body" for t in active)
            else "no_match"
            if faces or any(t["modelResult"] == "no_match" for t in active)
            else "no_usable_face"
            if people
            else "no_person_detected"
        )
    queue = db.execute(
        "SELECT revision,state,observation_edits FROM photo_queue_edits WHERE snapshot=? ORDER BY revision DESC LIMIT 1",
        (photo["id"],),
    ).fetchone()
    disposition = queue["state"] if queue else "auto"
    needs_review = photo["status"] in ("pending", "failed") or any(
        t["result"] != "confirmed" for t in active
    )
    if disposition in ("bad", "empty", "reviewed"):
        needs_review = False
    elif disposition == "restore" and queue["observation_edits"] == sum(
        n for n, _ in edits.values()
    ):
        needs_review = True
    analysis = photo_jobs.progress(db, photo)
    if analysis["state"] == "failed":
        status = "failed"
    return dict(
        analysis=analysis,
        snapshotId=photo["id"],
        imageRevision=revision_of(photo),
        cameraId=photo["camera"],
        eventId=photo["event"],
        capturedAt=photo["captured"],
        width=photo["width"],
        height=photo["height"],
        status=status,
        people=people,
        faces=faces,
        dismissed=dismissed,
        needsReview=needs_review,
        queueRevision=queue["revision"] if queue else 0,
        disposition=disposition,
        confirmedNames=sorted({t["ownerLabel"] for t in active if t["ownerLabel"]}),
        appUrl=review.app_origin + "/photos",
        reviewUrl=review.app_origin
        + ("/photos/" if review.network == "internet" else "/?snapshot=")
        + photo["id"],
        networkRequirement=review.network,
    )


def validate_box(box, photo):
    if len(box) != 4 or any(type(n) is not int for n in box):
        raise ValueError("Expected four integer pixel coordinates")
    x, y, w, h = box
    if (
        x < 0
        or y < 0
        or w < 1
        or h < 1
        or x + w > photo["width"]
        or y + h > photo["height"]
    ):
        raise ValueError("Box outside the displayed image")


def marked(photo, targets=(), candidates=()):
    image = raster(photo["original"])
    scale = min(1, 960 / max(image.size))
    image.thumbnail((960, 960))
    draw = ImageDraw.Draw(image)
    boxes = [(str(i), p["box"], "orange") for i, p in enumerate(targets, 1)]
    for i, box in enumerate(candidates):
        validate_box(box, photo)
        boxes.append((chr(ord("A") + i), box, "cyan"))
    for number, box, color in boxes:
        x, y, w, h = [round(v * scale) for v in box]
        draw.rectangle((x, y, x + w, y + h), outline=color, width=3)
        draw.text(
            (x + 2, y + 2),
            str(number),
            fill="white",
            stroke_width=2,
            stroke_fill="black",
        )
    out = BytesIO()
    image.save(out, "JPEG", quality=80)
    return out.getvalue()


async def retention_loop(store):
    def prune():
        with store.connection() as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='ring_photos'"
            ).fetchone():
                return
            db.execute("PRAGMA secure_delete=ON")
            db.execute("DELETE FROM ring_photos WHERE expires<=?", (timestamp(),))
            # Older galleries may start retention before the review store is opened.
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='photo_page_handles'"
            ).fetchone():
                db.execute(
                    "DELETE FROM photo_page_handles WHERE expires<=?", (timestamp(),)
                )
            db.execute("DELETE FROM ring_deleted WHERE expires<=?", (timestamp(),))
            db.execute(
                "DELETE FROM ring_alerts WHERE at<?",
                ((datetime.now(UTC) - timedelta(days=7)).isoformat(),),
            )
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    while True:
        try:
            await asyncio.to_thread(prune)
        except sqlite3.OperationalError:
            pass  # Retry on the next tick if a concurrent writer held the database.
        await asyncio.sleep(60)


class PhotoStore(Store):
    # Reuse the legacy location column as a per-principal upload namespace.
    # No caller-supplied source identifier authorizes access to a photo.
    def claim_alert(self, actor, camera, event, decision, *, visible=False):
        location = actor
        if (
            actor != owner_id(self.policy)
            or len(camera) > 200
            or not event.strip()
            or len(event) > 256
        ):
            raise ValueError("Event unavailable")
        with self.connection(write=True) as db:
            if decision.get("snapshotId"):
                photo = authorize_row(db, self.policy, actor, decision["snapshotId"])
                if (photo["camera"], photo["event"]) != (camera, event):
                    raise ValueError("Snapshot does not belong to this event")
                if decision["status"] not in ("failed", "pending", "not_run"):
                    # Finalize the first notification and capture its supporting samples
                    # in one transaction. Never promote a timeout or a denied comparison.
                    record = view(photo, self.policy.photo_review, db)
                    decision = {**decision, **recognition_fields(record, visible)}
            key = hashlib.sha256(
                json.dumps([actor, location, camera, event]).encode()
            ).hexdigest()
            inserted = db.execute(
                "INSERT OR IGNORE INTO ring_alerts VALUES(?,?,?,?,?,?,?,?,0)",
                (
                    actor,
                    location,
                    camera,
                    event,
                    timestamp(),
                    key,
                    json.dumps(decision),
                    decision.get("snapshotId"),
                ),
            ).rowcount
            if not inserted:
                return {"action": "already_handled"}
            for item in decision.get("people", []):
                match = item.get("modelMatch")
                if match and match.get("modality") == "body":
                    db.execute(
                        """INSERT INTO alert_body_evidence
                        SELECT ?,e.snapshot,e.target,s.person,e.sample_snapshot,e.sample_target,e.score
                        FROM body_match_evidence e JOIN person_body_samples s
                        ON (s.snapshot,s.target)=(e.sample_snapshot,e.sample_target)
                        WHERE e.snapshot=? AND e.target=? AND s.person=?""",
                        (
                            key,
                            decision["snapshotId"],
                            item["personObservationId"],
                            match["personId"],
                        ),
                    )
            return dict(decision, deliveryKey=key)

    def delivery(self, actor, camera, event, ack):
        with self.connection(write=ack) as db:
            if not ack:
                db.execute("BEGIN")
            row = one(
                db,
                "SELECT * FROM ring_alerts WHERE owner=? AND location=? AND camera=? AND event=?",
                (actor, actor, camera, event),
            )
            if ack:
                db.execute(
                    "DELETE FROM alert_body_evidence WHERE delivery_key=?",
                    (row["delivery_key"],),
                )
                db.execute(
                    "UPDATE ring_alerts SET delivered=1,decision=NULL WHERE delivery_key=?",
                    (row["delivery_key"],),
                )
            if ack or row["delivered"] or not row["decision"]:
                return {"action": "already_handled"}
            decision = json.loads(row["decision"])
            if row["snapshot"]:
                photo = authorize_row(db, self.policy, actor, row["snapshot"])
                # An undelivered notification can outlive the samples it cited.
                # Only retract or refresh body evidence already in that notification.
                reported = [
                    p
                    for p in decision.get("people", [])
                    if (p.get("modelMatch") or {}).get("modality") == "body"
                ]
                if reported:
                    current = {
                        p["personObservationId"]: p.get("modelMatch")
                        for p in view(photo, self.policy.photo_review, db)["people"]
                    }
                    # Old receipts without evidence cannot recover a biometric suggestion.
                    scores = {
                        (r["target"], r["person"]): r["score"]
                        for r in db.execute(
                            """SELECT e.target,e.person,max(e.score) AS score FROM alert_body_evidence e
                        JOIN person_body_samples s ON (s.snapshot,s.target)=(e.sample_snapshot,e.sample_target)
                        JOIN matching_participants m ON m.person=s.person AND m.person=e.person
                        WHERE e.delivery_key=? AND e.snapshot=? AND m.owner=? AND m.body=1
                        AND s.model=? AND s.digest<>? GROUP BY e.target,e.person""",
                            (
                                row["delivery_key"],
                                photo["id"],
                                actor,
                                body_matching.VERSION,
                                photo["digest"],
                            ),
                        )
                    }
                    for person in reported:
                        original = person["modelMatch"]
                        score = scores.get(
                            (person["personObservationId"], original["personId"])
                        )
                        match = current.get(person["personObservationId"])
                        if (
                            score is None
                            or not match
                            or match.get("modality") != "body"
                            or match["personId"] != original["personId"]
                        ):
                            match = None
                        else:
                            match = dict(original, similarity=round(score, 4))
                        person["modelMatch"] = match
                        if not match:
                            person["modelResult"] = "no_match"
                        if person["result"] == "possible_body":
                            person.update(
                                identity=match,
                                result="possible_body" if match else "no_match",
                            )
                    if decision["status"] == "possible_body" and not any(
                        p["result"] == "possible_body" for p in reported
                    ):
                        decision.update(status="no_match", description="Unknown")
            return dict(decision, deliveryKey=row["delivery_key"])

    def alerted(self, actor, camera, event):
        with self.connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM ring_alerts WHERE owner=? AND location=? AND camera=? AND event=?",
                    (actor, actor, camera, event),
                ).fetchone()
                is not None
            )

    def __init__(self, path, vision, policy):
        super().__init__(path, vision)
        # Camera stills score lower than portraits. Only clear faces are compared.
        self.threshold = float(os.getenv("KF_MATCH", "0.40"))
        self.policy = policy
        with self.connection() as db:
            db.executescript(SCHEMA + photo_jobs.SCHEMA)
        with self.connection(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO photo_cursor_key VALUES(1, ?)",
                (secrets.token_bytes(32),),
            )
            self.cursor_key = db.execute(
                "SELECT key FROM photo_cursor_key WHERE singleton=1"
            ).fetchone()[0]
            if db.execute(
                "INSERT OR IGNORE INTO photo_migrations VALUES('effective-sightings-v1')"
            ).rowcount:
                for row in db.execute("SELECT " + REVIEW_COLUMNS + " FROM ring_photos"):
                    self.sync_sightings(db, view(row, policy.photo_review, db))

    @staticmethod
    def sync_sightings(db, record):
        sid = record["snapshotId"]
        targets = record["people"] + record["faces"]
        ids = {
            t["identity"]["personId"]
            for t in targets
            if t["result"] in ("match", "confirmed")
            and t["identity"]
            and t["identity"]["personId"]
        }
        db.execute("DELETE FROM ring_sightings WHERE snapshot=?", (sid,))
        db.executemany(
            "INSERT INTO ring_sightings SELECT ?,id FROM people WHERE id=?",
            [(sid, pid) for pid in ids],
        )

    def finish(self, db, actor, sid):
        record = view(
            authorize_row(db, self.policy, actor, sid), self.policy.photo_review, db
        )
        self.sync_sightings(db, record)
        return record

    def set_queue(self, actor, sid, digest, revision, state, request_id):
        if state not in ("bad", "empty", "reviewed", "restore") or not request_id:
            raise ValueError("Select a review state")
        with self.connection(write=True) as db:
            photo = authorize_row(db, self.policy, actor, sid)
            record = view(photo, self.policy.photo_review, db)
            if record["imageRevision"] != digest:
                raise Conflict("Photo changed")
            prior = db.execute(
                "SELECT revision,state FROM photo_queue_edits WHERE snapshot=? AND request_id=?",
                (sid, request_id),
            ).fetchone()
            if prior:
                if tuple(prior) != (revision + 1, state):
                    raise Conflict("Request ID already used")
                return record
            if revision != record["queueRevision"]:
                raise Conflict("Refresh this photo before changing its review state")
            db.execute(
                "INSERT INTO photo_queue_edits SELECT ?,?,?,?,count(*) FROM photo_edits WHERE snapshot=?",
                (sid, request_id, revision + 1, state, sid),
            )
            return view(photo, self.policy.photo_review, db)

    def recent(self, actor, section, cursor=None, limit=12, *, uuid_paths=False):
        if (
            actor != owner_id(self.policy)
            or section not in ("recent", "needs-review")
            or not 1 <= limit <= 24
        ):
            raise ValueError("Invalid review page")
        # A UUID-only edge needs a persistent handle for a signed continuation.
        # Reserve the writer up front only for that mixed-version response.
        with self.connection(write=uuid_paths) as db:
            if not uuid_paths:
                db.execute("BEGIN")
            now = timestamp()
            args = [actor, now]
            clause = ""
            if cursor is not None:
                clause = " AND (captured,id)<(?,?)"
                if len(cursor) == 36:
                    handle = db.execute(
                        "SELECT cursor FROM photo_page_handles WHERE handle=? AND expires>?",
                        (cursor, now),
                    ).fetchone()
                    if handle is None:
                        raise ValueError("Invalid review cursor")
                    cursor = handle["cursor"]
                args.extend(page_position(self.cursor_key, actor, section, cursor))
            rows = db.execute(
                "SELECT "
                + REVIEW_COLUMNS
                + " FROM ring_photos WHERE owner=? AND location=owner AND expires>?"
                + clause
                + " ORDER BY captured DESC,id DESC",
                args,
            )
            items = []
            for row in rows:
                if UUID(row["id"]) in self.policy.photo_review.revoked_snapshots:
                    continue
                record = view(row, self.policy.photo_review, db)
                if section == "needs-review" and not record["needsReview"]:
                    continue
                if len(items) == limit:
                    token = page_cursor(self.cursor_key, actor, section, items[-1])
                    if uuid_paths:
                        expires = (datetime.now(UTC) + timedelta(days=1)).isoformat(
                            timespec="microseconds"
                        )
                        token = db.execute(
                            """INSERT INTO photo_page_handles VALUES(?,?,?)
                            ON CONFLICT(cursor) DO UPDATE SET expires=excluded.expires
                            RETURNING handle""",
                            (uid(), token, expires),
                        ).fetchone()[0]
                    return dict(items=items, next=token)
                items.append(
                    {
                        k: record[k]
                        for k in (
                            "snapshotId",
                            "reviewUrl",
                            "cameraId",
                            "capturedAt",
                            "status",
                            "analysis",
                            "needsReview",
                            "confirmedNames",
                            "disposition",
                        )
                    }
                )
            return dict(items=items, next=None)

    def gallery_rows(self, db):
        return db.execute(
            """SELECT person_id,embedding FROM (
            SELECT person_id,embedding,row_number() OVER(PARTITION BY person_id ORDER BY rowid DESC) n
            FROM samples WHERE exemplar=2 AND snapshot_id IS NULL AND person_id NOT IN (SELECT person FROM matching_participants WHERE face=0) AND
            (id IN (SELECT sample FROM ring_refs) OR person_id IN (SELECT value FROM json_each(?))))
            WHERE n<=8 ORDER BY person_id""",
            (json.dumps([str(v) for v in self.policy.subjects.values()]),),
        )

    def save(
        self, actor, camera, event, data, captured, *, recognize=False, reason=None
    ):
        review = self.policy.photo_review
        location = actor
        if (
            actor != owner_id(self.policy)
            or len(camera) > 200
            or not event.strip()
            or len(event) > 256
        ):
            raise ValueError("Invalid photo submission")
        image = raster(data)
        captured = timestamp(captured)
        instant = datetime.fromisoformat(captured)
        expires = instant + timedelta(days=review.retention_days)
        now = datetime.now(UTC)
        if expires <= now or instant > now + timedelta(seconds=60):
            raise ValueError("Capture time outside retention window")
        digest = hashlib.sha256(data).hexdigest()
        with self.connection(write=True) as db:
            key = check_event(db, location, camera, event)
            row = db.execute(
                "SELECT id,digest,captured FROM ring_photos WHERE location=? AND camera=? AND event=?",
                (location, camera, event),
            ).fetchone()
            if row:
                if row["digest"] != digest or row["captured"] != captured:
                    raise Conflict("Conflicting event photo")
                sid = row["id"]
            else:
                if (
                    db.execute("SELECT count(*) FROM ring_photos").fetchone()[0]
                    >= review.max_snapshots
                ):
                    raise ValueError("Snapshot quota reached")
                sid = uid()
                db.execute(
                    "INSERT INTO ring_photos VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'[]',?)",
                    (
                        sid,
                        actor,
                        location,
                        camera,
                        event,
                        captured,
                        expires.isoformat(timespec="microseconds"),
                        digest,
                        data,
                        image.width,
                        image.height,
                        "pending",
                        "[]",
                        key,
                    ),
                )
            row = authorize_row(db, self.policy, actor, sid)
            if recognize:
                photo_jobs.request(db, row, reason)
            return view(row, review, db)

    def request_analysis(self, actor, sid, reason=None, *, reanalyze=False):
        with self.connection(write=True) as db:
            row = authorize_row(db, self.policy, actor, sid)
            photo_jobs.request(db, row, reason, reanalyze=reanalyze)
            return view(row, self.policy.photo_review, db)

    def read(
        self, actor, sid, preview=False, candidates=(), image_revision=None, clean=False
    ):
        with self.connection() as db:
            db.execute("BEGIN")
            row = authorize_row(db, self.policy, actor, sid)
            if candidates and (
                len(candidates) > 8 or image_revision != revision_of(row)
            ):
                raise ValueError(
                    "Supply the current image revision and at most eight candidate boxes"
                )
            result = view(row, self.policy.photo_review, db)
            if not preview:
                result["nextPhotosCursor"] = page_cursor(
                    self.cursor_key, actor, "recent", result
                )
            targets = result["people"] + [
                f for f in result["faces"] if not f["personObservationId"]
            ]
            return (
                marked(row, () if clean else targets, candidates) if preview else result
            )

    def prior_person_regions(self, db, photo):
        # Only look at earlier, accessible photos from this owner's exact camera
        # and image geometry. A past box proposes a search area, never a person.
        review = self.policy.photo_review
        earliest = datetime.fromisoformat(photo["captured"]) - timedelta(
            days=review.retention_days
        )
        rows = db.execute(
            "SELECT "
            + REVIEW_COLUMNS
            + """ FROM ring_photos AS p WHERE owner=? AND location=?
            AND camera=? AND width=? AND height=? AND captured>=? AND captured<? AND expires>?
            AND EXISTS (
                SELECT 1 FROM json_each(p.observations) AS o
                WHERE json_extract(o.value,'$.source') IN ('manual','body')
                AND (json_extract(o.value,'$.ownerLabel') IS NOT NULL OR EXISTS (
                    SELECT 1 FROM photo_edits AS e WHERE e.snapshot=p.id
                    AND e.target=json_extract(o.value,'$.personObservationId') AND e.name IS NOT NULL
                ))
            ) ORDER BY captured DESC,id DESC""",
            (
                photo["owner"],
                photo["owner"],
                photo["camera"],
                photo["width"],
                photo["height"],
                earliest.isoformat(timespec="microseconds"),
                photo["captured"],
                timestamp(),
            ),
        )
        seen = set()
        for prior in rows:
            if UUID(prior["id"]) in review.revoked_snapshots:
                continue
            # Replay corrections before a box can consume the hint budget.
            reviewed = view(prior, review, db)
            if reviewed["disposition"] in ("bad", "empty"):
                continue
            for person in reviewed["people"]:
                box = tuple(person["box"])
                if (
                    person["ownerLabel"]
                    and person["source"] in ("body", "manual")
                    and box not in seen
                ):
                    seen.add(box)
                    yield person["box"]
                    if len(seen) == 12:
                        return

    def analyze(self, actor, sid, *, job=False):
        # Serialize inference and gallery cache usage. Recheck authorization and expiry
        # inside the committing transaction; labels can change while inference runs.
        with self.lock, self.connection() as db:
            row = authorize_row(db, self.policy, actor, sid)
            initial = row["status"] in ("pending", "failed")
            if initial:
                try:
                    image = raster(row["original"])
                    encoded = BytesIO()
                    image.save(encoded, "JPEG", quality=92)
                    _, faces = self.vision.inspect(encoded.getvalue(), lenient=True)
                    bodies = body_boxes(image)
                    marked_regions = (
                        [
                            item["box"]
                            for item in view(row, self.policy.photo_review, db)[
                                "people"
                            ]
                            if item["source"] == "manual"
                        ]
                        if json.loads(row["observations"])
                        else []
                    )
                    # A weak face counts only inside a person found in this image.
                    faces = within_people(
                        faces, marked_regions + bodies, self.vision.threshold
                    )
                    faces = regional_faces(
                        image,
                        chain(
                            marked_regions, bodies, self.prior_person_regions(db, row)
                        ),
                        faces,
                        partial(self.vision.inspect, region=True),
                    )
                    people = [observation(b, "body") for b in bodies]
                    if job:
                        photo_jobs.trace(
                            "detected",
                            sid,
                            row["event"],
                            faces=len(faces),
                            bodies=len(bodies),
                        )
                    detected = []
                    bindings = [
                        [i for i, b in enumerate(bodies) if contains(b, f.box)]
                        for f in faces
                    ]
                    for face, indices in zip(faces, bindings):
                        fid = None
                        if face.usable:
                            fid = uid()
                            detected.append((fid, face))
                        if not indices:
                            person = observation(face.box, "face")
                            people.append(person)
                        elif (
                            len(indices) == 1
                            and sum(indices[0] in ids for ids in bindings) == 1
                        ):
                            person = people[indices[0]]
                        else:
                            # Keep the face separately. Ambiguous bodies cannot supply an enrollment target.
                            continue
                        person["faceId"] = fid
                except Exception:
                    if job:
                        raise
                    with self.connection(write=True) as write:
                        authorize_row(write, self.policy, actor, sid)
                        write.execute(
                            "UPDATE ring_photos SET status='failed' WHERE id=? AND status IN ('pending','failed')",
                            (sid,),
                        )
                    return self.read(actor, sid)
            # Compute image features outside the gallery write transaction. A slow
            # body model must not hold up the alert claim or a concurrent owner edit.
            additions = []
            if initial:
                existing = list(
                    db.execute("SELECT id,box FROM ring_faces WHERE snapshot=?", (sid,))
                )
                for fid, face in detected:
                    if any(
                        body_matching.overlaps(json.loads(r["box"]), face.box) > 0.65
                        for r in existing
                    ):
                        people = [
                            p
                            for p in people
                            if p.get("faceId") != fid or p["source"] != "face"
                        ]
                        for p in people:
                            if p.get("faceId") == fid:
                                p["faceId"] = None
                    else:
                        additions.append(
                            (
                                fid,
                                sid,
                                json.dumps(face.box),
                                face.score,
                                face.vector.astype(np.float32).tobytes(),
                                face.crop,
                            )
                        )
                people = reconcile_manual(
                    json.loads(row["observations"]),
                    people,
                    {fid: face.box for fid, face in detected},
                )
            else:
                people = json.loads(row["observations"])
            gallery_query = """SELECT p.person,i.full_name,s.vector,s.snapshot,s.target FROM person_body_samples s
                JOIN matching_participants p ON p.person=s.person JOIN people i ON i.id=p.person
                WHERE p.owner=? AND p.body=1 AND s.digest<>? AND s.model=?"""
            gallery_args = (actor, row["digest"], body_matching.VERSION)
            had_body_gallery = (
                db.execute(gallery_query + " LIMIT 1", gallery_args).fetchone()
                is not None
            )
            features = {}
            if had_body_gallery:
                oriented = raster(row["original"])
                for item in people:
                    if item.get("source") != "face":
                        features[item["personObservationId"]], _ = self.body_vector(
                            row, item, people, oriented
                        )
            with self.connection(write=True) as write:
                current = authorize_row(write, self.policy, actor, sid)
                if (
                    current["observations"] != row["observations"]
                    or current["status"] != row["status"]
                ):
                    raise Conflict("Observations changed during analysis")
                write.executemany(
                    "INSERT INTO ring_faces VALUES(?,?,?,?,?,?)", additions
                )
                targets = {p["faceId"]: p for p in people if p["faceId"]}
                ids = [
                    r[0]
                    for r in write.execute(
                        "SELECT id FROM ring_faces WHERE snapshot=? ORDER BY rowid",
                        (sid,),
                    )
                ]
                vectors = [self.face(write, sid, fid) for fid in ids]
                clear = [i for i, face in enumerate(vectors) if face.clear]
                hits = {
                    clear[i]: hit
                    for i, hit in self.matches(
                        write, [vectors[i] for i in clear]
                    ).items()
                }
                results = []
                previous = {f["faceId"]: f for f in json.loads(current["face_results"])}
                for i, fid in enumerate(ids):
                    person = targets.get(fid)
                    result = dict(
                        faceId=fid,
                        box=vectors[i].box,
                        detectionScore=vectors[i].score,
                        personObservationId=person["personObservationId"]
                        if person
                        else None,
                        modelResult="match" if i in hits else "no_match",
                        modelMatch=None,
                    )
                    if i in hits:
                        pid, similarity = hits[i]
                        result["modelMatch"] = dict(
                            personId=pid,
                            name=one(
                                write, "SELECT full_name FROM people WHERE id=?", (pid,)
                            )[0],
                            similarity=similarity,
                        )
                    old = previous.get(fid)
                    result["revision"] = old.get("revision", 0) if old else 0
                    if old and (old.get("modelMatch") or {}).get("personId") != (
                        result["modelMatch"] or {}
                    ).get("personId"):
                        result["revision"] += 1
                        if person:
                            person["revision"] += 1
                    if person:
                        person.update(
                            modelResult=result["modelResult"],
                            modelMatch=result["modelMatch"],
                        )
                    results.append(result)
                body_gallery = list(write.execute(gallery_query, gallery_args))
                if body_gallery and not had_body_gallery:
                    raise Conflict("Matching library changed during analysis")
                write.execute(
                    "DELETE FROM body_match_evidence WHERE snapshot=?", (sid,)
                )
                support = {}
                for item in people:
                    previous_body = (item.get("modelMatch") or {}).get(
                        "modality"
                    ) == "body"
                    if previous_body:
                        item.update(
                            modelMatch=None,
                            modelResult="no_match"
                            if item["faceId"]
                            else "no_usable_face",
                        )
                    if body_gallery and item.get("source") != "face":
                        vec = features[item["personObservationId"]]
                        scored = (
                            body_matching.candidate(vec, body_gallery)
                            if vec is not None
                            else None
                        )
                        hit, refs = scored if scored else (None, [])
                        face_match = item.get("modelMatch")
                        if vec is not None and not face_match:
                            item["modelResult"] = "no_match"
                        if hit and not face_match:
                            item.update(modelMatch=hit, modelResult="possible_body")
                            support[item["personObservationId"]] = refs
                        elif (
                            hit
                            and face_match
                            and hit["personId"] != face_match["personId"]
                        ):
                            item.update(modelMatch=None, modelResult="no_match")
                candidates = [
                    p["modelMatch"]["personId"] for p in people if p.get("modelMatch")
                ]
                prior_people = {
                    p["personObservationId"]: p
                    for p in json.loads(current["observations"])
                }
                for item in people:
                    hit = item.get("modelMatch") or {}
                    if (
                        hit.get("modality") == "body"
                        and candidates.count(hit["personId"]) > 1
                    ):
                        item.update(
                            modelMatch=None,
                            modelResult="no_match"
                            if item["faceId"]
                            else "no_usable_face",
                        )
                    if item["modelResult"] == "possible_body":
                        target = item["personObservationId"]
                        write.executemany(
                            "INSERT INTO body_match_evidence VALUES(?,?,?,?,?)",
                            [
                                (sid, target, source, region, score)
                                for source, region, score in support[target]
                            ],
                        )
                    old = (
                        prior_people.get(item["personObservationId"], {}).get(
                            "modelMatch"
                        )
                        or {}
                    )
                    if old.get("modality") == "body" or hit.get("modality") == "body":
                        if old != (item.get("modelMatch") or {}):
                            item["revision"] += 1
                decisions = people + [
                    f for f in results if not f["personObservationId"]
                ]
                write.executemany(
                    "INSERT INTO matching_decisions VALUES(?,?,?,?,?)",
                    [
                        (
                            sid,
                            item.get("personObservationId") or item["faceId"],
                            timestamp(),
                            item["modelResult"],
                            (item.get("modelMatch") or {}).get("personId"),
                        )
                        for item in decisions
                    ],
                )
                status = (
                    "match"
                    if hits
                    else "no_match"
                    if results
                    else "no_usable_face"
                    if people
                    else "no_person_detected"
                )
                write.execute(
                    "UPDATE ring_photos SET status=?,observations=?,face_results=? WHERE id=?",
                    (status, json.dumps(people), json.dumps(results), sid),
                )
                if job:
                    photo_jobs.trace(
                        "compared",
                        sid,
                        current["event"],
                        usableFaces=len(vectors),
                        bodyReferences=len(body_gallery),
                        usableBodies=sum(v is not None for v in features.values()),
                    )
                    write.execute(
                        "UPDATE photo_analysis_jobs SET state='complete',reason=NULL WHERE snapshot=?",
                        (sid,),
                    )
                return self.finish(write, actor, sid)

    @staticmethod
    def face(db, sid, fid):
        r = one(db, "SELECT * FROM ring_faces WHERE snapshot=? AND id=?", (sid, fid))
        return Face(
            json.loads(r["box"]),
            r["score"],
            np.frombuffer(r["vector"], np.float32),
            r["crop"],
        )

    def participant_choices(self, actor):
        with self.connection() as db:
            db.execute("BEGIN")
            profiles = [
                dict(
                    personId=r[0],
                    name=r[1],
                    matchingConsent=bool(r[2]),
                    partialConsent=bool(r[3]),
                    consentRevision=r[4],
                )
                for r in db.execute(
                    """SELECT id,full_name,coalesce(m.face AND m.body,0),
                    coalesce(m.face != m.body, EXISTS (
                        SELECT 1 FROM ring_refs r JOIN photo_reference_consent c ON c.face=r.face
                        WHERE r.person=people.id AND r.owner=?1
                    )),
                    (SELECT count(*) FROM matching_consent_events WHERE owner=?1 AND person=id) FROM people LEFT JOIN matching_participants m ON m.person=id AND m.owner=?1 WHERE full_name IS NOT NULL AND
                (id IN (SELECT person FROM photo_reference_people WHERE owner=?1)
                OR id IN (SELECT person FROM ring_refs WHERE owner=?1)
                OR id IN (SELECT value FROM json_each(?2))) ORDER BY full_name,id""",
                    (
                        actor,
                        json.dumps([str(x) for x in self.policy.subjects.values()]),
                    ),
                )
            ]
            # Free-text tags are reusable name suggestions, without creating a gallery identity.
            rows = db.execute(
                """SELECT e.snapshot,e.target,e.name,e.action FROM photo_edits e
                JOIN ring_photos p ON p.id=e.snapshot WHERE p.owner=? AND p.location=p.owner
                AND p.expires>? ORDER BY e.snapshot,e.target,e.rowid""",
                (actor, timestamp()),
            )
            names = set()
            for (sid, _), edits in groupby(
                rows, key=lambda r: (r["snapshot"], r["target"])
            ):
                if UUID(sid) in self.policy.photo_review.revoked_snapshots:
                    continue
                stack = []
                for edit in edits:
                    if edit["action"] == "undo":
                        stack.pop()
                    else:
                        stack.append(edit)
                name = None
                for edit in stack:
                    if edit["action"] == "dismiss":
                        name = None
                        break
                    if edit["action"] == "label" or edit["name"] is not None:
                        name = edit["name"]
                if name:
                    names.add(name)
            names.difference_update(p["name"] for p in profiles)
            return profiles + [
                dict(
                    personId=None,
                    name=name,
                    matchingConsent=False,
                    partialConsent=False,
                    consentRevision=0,
                )
                for name in sorted(names)
            ]

    @staticmethod
    def body_vector(row, item, people, image=None):
        if item.get("source") not in ("manual", "body"):
            return None, "No selected body region"
        others = [
            p["box"]
            for p in people
            if p.get("personObservationId") != item["personObservationId"]
        ]
        return body_matching.extract(
            image if image is not None else raster(row["original"]), item["box"], others
        )

    @staticmethod
    def geometry(photo, target):
        """Capture just the target's geometry. Model output and references are never replayed."""
        person = next(
            (
                p
                for p in json.loads(photo["observations"])
                if p["personObservationId"] == target
            ),
            None,
        )
        fid = person.get("faceId") if person else target
        face = next(
            (f for f in json.loads(photo["face_results"]) if f["faceId"] == fid), None
        )
        return {
            "person": {
                k: person[k]
                for k in ("box", "source", "faceId", "faceBox")
                if k in person
            }
            if person
            else None,
            "face": {
                k: face[k]
                for k in ("faceId", "box", "detectionScore", "personObservationId")
            }
            if face
            else None,
        }

    def journal_geometry(self, db, original, target, old_evidence):
        sid = original["id"]
        before = self.geometry(original, target)
        # Undoing the first tag on a newly drawn observation retains its stable region.
        if not before["person"] and not before["face"]:
            return
        current = one(
            db, "SELECT observations,face_results FROM ring_photos WHERE id=?", (sid,)
        )
        after = self.geometry(current, target)
        if before == after:
            return
        # The new link may have used an existing independent detection. Undo detaches it.
        fid = (after["face"] or {}).get("faceId")
        before["detach"] = any(
            f["faceId"] == fid and not f["personObservationId"]
            for f in json.loads(original["face_results"])
        )
        number = db.execute(
            "SELECT count(*) FROM photo_edits WHERE snapshot=? AND target=?",
            (sid, target),
        ).fetchone()[0]
        removed = before["face"] and before["face"]["faceId"] != fid
        vector, crop = old_evidence if removed else (None, None)
        db.execute(
            "INSERT INTO photo_geometry_undo VALUES(?,?,?,?,?,?,?)",
            (sid, target, number, json.dumps(before), json.dumps(after), vector, crop),
        )

    def undo_geometry(self, db, photo, target, edit_number):
        sid = photo["id"]
        saved = db.execute(
            "SELECT * FROM photo_geometry_undo WHERE snapshot=? AND target=? AND edit_number=?",
            (sid, target, edit_number),
        ).fetchone()
        if saved is None:
            return
        before, after = (
            json.loads(saved["before_state"]),
            json.loads(saved["after_state"]),
        )
        if self.geometry(photo, target) != after:
            raise Conflict(
                "The region changed after this edit. Refresh before correcting it."
            )
        people, faces = (
            json.loads(photo["observations"]),
            json.loads(photo["face_results"]),
        )
        current = next((p for p in people if p["personObservationId"] == target), None)
        old_face, new_face = before["face"], after["face"]
        old_id = old_face and old_face["faceId"]
        new_id = new_face and new_face["faceId"]
        # Undo changes observation geometry only. Drop samples from the moved region;
        # consent, including any intervening withdrawal, is independent of this edit.
        if new_id and new_id != old_id:
            db.execute(
                "DELETE FROM samples WHERE id IN (SELECT sample FROM ring_refs WHERE face=?)",
                (new_id,),
            )
            db.execute("UPDATE metadata SET gallery_revision=gallery_revision+1")
            if before["detach"]:
                next(f for f in faces if f["faceId"] == new_id)[
                    "personObservationId"
                ] = None
            else:
                faces = [f for f in faces if f["faceId"] != new_id]
                db.execute(
                    "DELETE FROM ring_faces WHERE snapshot=? AND id=?", (sid, new_id)
                )
        db.execute(
            "DELETE FROM person_body_samples WHERE snapshot=? AND target=?",
            (sid, target),
        )
        db.execute(
            "DELETE FROM body_match_evidence WHERE snapshot=? AND target=?",
            (sid, target),
        )
        raw_revision = current["revision"] if current else 0
        if before["person"]:
            for key in ("faceBox", "faceId", "box", "source"):
                current.pop(key, None)
            current.update(
                before["person"],
                modelMatch=None,
                modelResult="no_match" if old_face else "no_usable_face",
            )
        elif current:
            people.remove(current)
        if old_face:
            f = next((f for f in faces if f["faceId"] == old_id), None)
            if f is None:
                db.execute(
                    "INSERT INTO ring_faces VALUES(?,?,?,?,?,?)",
                    (
                        old_id,
                        sid,
                        json.dumps(old_face["box"]),
                        old_face["detectionScore"],
                        saved["old_vector"],
                        saved["old_crop"],
                    ),
                )
                f = {"revision": raw_revision}
                faces.append(f)
            f.update(
                old_face,
                modelMatch=None,
                modelResult="no_match",
                revision=max(f["revision"], raw_revision),
            )
        db.execute(
            "UPDATE ring_photos SET observations=?,face_results=? WHERE id=?",
            (json.dumps(people), json.dumps(faces), sid),
        )
        db.execute(
            "DELETE FROM photo_geometry_undo WHERE snapshot=? AND target=? AND edit_number=?",
            (sid, target, edit_number),
        )

    def set_face_region(self, db, row, item, record, box):
        validate_box(box, row)
        sid = row["id"]
        people = json.loads(
            one(db, "SELECT observations FROM ring_photos WHERE id=?", (sid,))[0]
        )
        faces = json.loads(row["face_results"])
        fid = item.get("faceId")
        key = item.get("personObservationId") or fid
        x, y, w, h = box
        if item.get("source") in ("manual", "body"):
            bx, by, bw, bh = item["box"]
            if not (bx <= x and by <= y and x + w <= bx + bw and y + h <= by + bh):
                raise ValueError("Keep the selected face inside this person")
        raw = next((p for p in people if p["personObservationId"] == key), None)
        enclosed = [f for f in faces if f["faceId"] != fid and contains(box, f["box"])]
        if len(enclosed) == 1 and not fid and raw is not None:
            face = enclosed[0]
            if face["box"] == box and not face.get("personObservationId"):
                selected = next(
                    (f for f in record["faces"] if f["faceId"] == face["faceId"]), None
                )
                if selected and not (
                    selected.get("canUndo")
                    or selected.get("reference")
                    or selected.get("ownerLabel")
                ):
                    # An explicit exact face and person may resolve an ambiguous detector link.
                    # Never move a face that already has an independent correction journal.
                    if not db.execute(
                        "SELECT 1 FROM photo_edits WHERE snapshot=? AND target=?",
                        (sid, face["faceId"]),
                    ).fetchone():
                        raw.update(
                            faceId=face["faceId"],
                            faceBox=box,
                            modelMatch=face.get("modelMatch"),
                            modelResult=face["modelResult"],
                        )
                        item.update(raw)
                        face["personObservationId"] = key
                        db.execute(
                            "UPDATE ring_photos SET observations=?,face_results=? WHERE id=?",
                            (json.dumps(people), json.dumps(faces), sid),
                        )
                        return
        if enclosed or any(
            p["personObservationId"] != key and contains(p["box"], box)
            for p in record["people"]
        ):
            raise Conflict(
                "Face region overlaps another observation. Select the exact person and detected face."
            )
        if raw is None:
            # Preserve the correction target when an independent face becomes a manual region.
            raw = observation(box, "face")
            raw.update(
                personObservationId=key,
                revision=next(f["revision"] for f in faces if f["faceId"] == fid),
            )
            people.append(raw)
        if raw.get("faceBox") == box:
            return
        if (
            fid
            and item.get("personObservationId")
            and self.face(db, sid, fid).box == box
        ):
            raw["faceBox"] = item["faceBox"] = box
            db.execute(
                "UPDATE ring_photos SET observations=? WHERE id=?",
                (json.dumps(people), sid),
            )
            return
        if fid:
            db.execute(
                "DELETE FROM samples WHERE id IN (SELECT sample FROM ring_refs WHERE face=?)",
                (fid,),
            )
            db.execute("UPDATE metadata SET gallery_revision=gallery_revision+1")
            db.execute("DELETE FROM ring_faces WHERE snapshot=? AND id=?", (sid, fid))
            faces = [f for f in faces if f["faceId"] != fid]
        if raw["source"] == "face":
            raw["box"] = box
        raw.update(
            faceBox=box, faceId=None, modelMatch=None, modelResult="no_usable_face"
        )
        item.update(raw)
        db.execute(
            "UPDATE ring_photos SET observations=?,face_results=? WHERE id=?",
            (json.dumps(people), json.dumps(faces), sid),
        )

    def selected_face(self, db, row, item, people):
        """Detect only in the authorized region; do not compare faces or analyze the whole frame."""
        sid = row["id"]
        region = item.get("faceBox") or item["box"]
        if not item.get("personObservationId") or any(
            other["personObservationId"] != item["personObservationId"]
            and body_matching.overlaps(region, other["box"]) > 0.25
            for other in people
        ):
            return None
        x, y, w, h = region
        if min(w, h) < 16:
            return None
        saved = json.loads(row["face_results"])
        # Existing independent face observations must retain their own correction journal.
        if any(contains(region, f["box"]) for f in saved):
            return None
        image = raster(row["original"]).crop((x, y, x + w, y + h))
        encoded = BytesIO()
        image.save(encoded, "JPEG", quality=92)
        try:
            _, faces = self.vision.inspect(encoded.getvalue())
            if not faces or (len(faces) == 1 and not faces[0].clear):
                # The owner selected this person, so search the region enlarged.
                _, found = self.vision.inspect(encoded.getvalue(), region=True)
                if not faces or (len(found) == 1 and grade(found[0]) > grade(faces[0])):
                    faces = found
        except (ValueError, OSError, cv2.error):
            return None
        if len(faces) != 1:
            return None
        f = faces[0]
        fx, fy, fw, fh = f.box
        if not f.usable or fx < 0 or fy < 0 or fx + fw > w or fy + fh > h:
            return None
        box = [x + fx, y + fy, fw, fh]
        fid = uid()
        db.execute(
            "INSERT INTO ring_faces VALUES(?,?,?,?,?,?)",
            (
                fid,
                sid,
                json.dumps(box),
                f.score,
                f.vector.astype(np.float32).tobytes(),
                f.crop,
            ),
        )
        raw = json.loads(
            one(db, "SELECT observations FROM ring_photos WHERE id=?", (sid,))[0]
        )
        next(p for p in raw if p["personObservationId"] == item["personObservationId"])[
            "faceId"
        ] = fid
        saved.append(
            dict(
                faceId=fid,
                box=box,
                detectionScore=f.score,
                personObservationId=item["personObservationId"],
                modelResult="no_match",
                modelMatch=None,
                revision=0,
            )
        )
        db.execute(
            "UPDATE ring_photos SET observations=?,face_results=? WHERE id=?",
            (json.dumps(raw), json.dumps(saved), sid),
        )
        return fid

    def update_tag_samples(
        self, db, row, actor, key, item, people, person, name, action
    ):
        sid, fid = row["id"], item.get("faceId")
        profile = db.execute(
            "SELECT face,body FROM matching_participants WHERE owner=? AND person=?",
            (actor, person),
        ).fetchone()
        active = db.execute(
            "SELECT person,sample FROM ring_refs WHERE owner=? AND face=?", (actor, fid)
        ).fetchone()
        if active and (active[0] != person or action == "dismiss"):
            db.execute(
                "INSERT OR IGNORE INTO photo_reference_people VALUES(?,?)",
                (active[0], actor),
            )
            db.execute("DELETE FROM samples WHERE id=?", (active[1],))
            db.execute("UPDATE metadata SET gallery_revision=gallery_revision+1")
        if action == "undo":
            db.execute(
                "DELETE FROM person_body_samples WHERE snapshot=? AND target=? AND person IS NOT ?",
                (sid, key, person),
            )
            db.execute(
                "DELETE FROM person_tag_outcomes WHERE snapshot=? AND target=?",
                (sid, key),
            )
            return
        face = body = False
        reasons = []
        if action == "label" and profile and name:
            if profile["face"] and not fid:
                fid = self.selected_face(db, row, item, people)
            # An existing reference for this same person stays as it is.
            clear = bool(fid) and (
                bool(active and active[0] == person) or self.face(db, sid, fid).clear
            )
            if profile["face"] and clear:
                if not active or active[0] != person:
                    sample = self.add_sample(
                        db, person, None, self.face(db, sid, fid), 2
                    )
                    db.execute(
                        "INSERT INTO ring_refs VALUES(?,?,?,?,?)",
                        (fid, person, sample, actor, timestamp()),
                    )
                    db.execute(
                        "INSERT INTO photo_reference_consent VALUES(?,?)", (fid, name)
                    )
                face = True
            else:
                reasons.append(
                    "Face matching disabled"
                    if not profile["face"]
                    else "Face too small or unclear for a reference"
                    if fid
                    else "No linked usable face"
                )
            if profile["body"]:
                vector, reason = self.body_vector(row, item, people)
                if vector is not None:
                    sample = (
                        person,
                        row["digest"],
                        body_matching.VERSION,
                        vector.tobytes(),
                    )
                    existing = db.execute(
                        "SELECT person,digest,model,vector FROM person_body_samples WHERE snapshot=? AND target=?",
                        (sid, key),
                    ).fetchone()
                    # REPLACE cascades to dependent evidence; an unchanged save must not.
                    if existing is None or tuple(existing) != sample:
                        db.execute(
                            "INSERT OR REPLACE INTO person_body_samples VALUES(?,?,?,?,?,?)",
                            (sid, key, *sample),
                        )
                    body = True
                else:
                    reasons.append(reason)
            else:
                reasons.append("Body matching disabled")
        else:
            reasons.append("No matching opt-in enabled for this save")
        if not body:
            db.execute(
                "DELETE FROM person_body_samples WHERE snapshot=? AND target=?",
                (sid, key),
            )
        outcome = dict(
            samples="Face and body"
            if face and body
            else "Face only"
            if face
            else "Body only"
            if body
            else "Tag only",
            reasons=reasons,
        )
        db.execute(
            "INSERT OR REPLACE INTO person_tag_outcomes(snapshot,target,outcome) VALUES(?,?,?)",
            (sid, key, json.dumps(outcome)),
        )

    def change(
        self,
        actor,
        sid,
        digest,
        target,
        box,
        revision,
        name,
        approved,
        request_id=None,
        identity_id=None,
        consent=None,
        consent_revision=None,
        scopes=(),
        face_box=None,
    ):
        if consent is not None and "knownfaces.enroll" not in (
            set(scopes) & self.policy.enabled_scopes
        ):
            raise PermissionError("Enrollment permission required to change consent")
        if (consent is None) != (consent_revision is None) or (
            consent_revision is not None
            and (type(consent_revision) is not int or consent_revision < 0)
        ):
            raise ValueError("Supply the current consentRevision with a consent change")
        if consent is not None and (not name or not request_id):
            raise ValueError("A consent change requires a confirmed name and retry ID")
        return self.edit(
            actor,
            sid,
            digest,
            target,
            revision,
            "label",
            approved,
            name=name,
            box=box,
            identity_id=identity_id,
            consent=consent,
            consent_revision=consent_revision,
            face_box=face_box,
            request_id=request_id,
        )

    def named_people(self, db, name, limit=2):
        return db.execute(
            """SELECT id FROM people WHERE full_name=? AND
            (id IN (SELECT person FROM ring_refs WHERE owner=?)
             OR id IN (SELECT person FROM photo_reference_people WHERE owner=?)
             OR id IN (SELECT value FROM json_each(?))) LIMIT ?""",
            (
                name,
                owner_id(self.policy),
                owner_id(self.policy),
                json.dumps([str(v) for v in self.policy.subjects.values()]),
                limit,
            ),
        ).fetchall()

    def save_reference_sample(self, db, actor, sid, fid, active, confirmed):
        if active:
            if active["name"] != confirmed:
                raise Conflict(
                    "Remove the existing reference before changing its identity"
                )
            return active["personId"]
        ids = self.named_people(db, confirmed)
        if len(ids) > 1:
            raise Conflict("Multiple library identities have that name")
        person = ids[0][0] if ids else uid()
        if not ids:
            db.execute("INSERT INTO people VALUES(?,?)", (person, confirmed))
        sample = self.add_sample(db, person, None, self.face(db, sid, fid), 2)
        db.execute(
            "INSERT INTO ring_refs VALUES(?,?,?,?,?)",
            (fid, person, sample, actor, timestamp()),
        )
        db.execute("INSERT INTO photo_reference_consent VALUES(?,?)", (fid, confirmed))
        return person

    def reference(
        self,
        actor,
        scopes,
        sid,
        digest,
        target,
        revision,
        operation,
        approved,
        consent=False,
        name=None,
        request_id=None,
        *,
        by_face=True,
    ):
        required = {"knownfaces.enroll"}
        if name is not None:
            required.add("knownfaces.label")
        if not required.issubset(self.policy.enabled_scopes & set(scopes)):
            raise PermissionError("Reference permission required")
        if approved is not True or operation not in ("add", "remove"):
            raise ValueError("Confirm the selected reference operation")
        if operation == "add" and consent is not True:
            raise ValueError("Record the subject's opt-in before enrollment")
        if operation == "remove" and (consent or name is not None):
            raise ValueError(
                "Removal requires only the selected reference and owner approval"
            )
        if name is not None:
            name = label(name)
        fingerprint = hashlib.sha256(
            json.dumps([digest, target, by_face, revision, operation, name]).encode()
        ).hexdigest()
        # Older MCP clients identify a retry by its complete revision-bound intent.
        request_id = request_id or fingerprint
        with self.connection(write=True) as db:
            row = authorize_row(db, self.policy, actor, sid)
            record = view(row, self.policy.photo_review, db)
            if digest != record["imageRevision"]:
                raise Conflict("Image revision changed")
            prior = db.execute(
                "SELECT fingerprint FROM photo_reference_requests WHERE snapshot=? AND request_id=?",
                (sid, request_id),
            ).fetchone()
            if prior:
                if prior[0] != fingerprint:
                    raise Conflict("Request ID already used for another operation")
                return record

            # A clearly linked face shares its person's revision and label journal.
            visible = record["people"] + [
                f for f in record["faces"] if not f["personObservationId"]
            ]
            candidates = visible + (
                record["dismissed"] if operation == "remove" else []
            )
            selector = "faceId" if by_face else "personObservationId"
            item = next((i for i in candidates if i.get(selector) == target), None)
            if not target or not item:
                raise Missing("Select the exact observation")
            if revision != item["revision"]:
                raise Conflict("Refresh the observation before changing its reference")
            fid = item["faceId"]
            if not fid:
                raise ValueError("This region has no usable face. Save a tag only.")
            key = item.get("personObservationId") or item.get("targetId") or fid
            active = item["reference"]
            if operation == "add":
                confirmed = name or item["ownerLabel"]
                if not confirmed:
                    raise ValueError("Confirm a name for this face")
                if not active and not self.face(db, sid, fid).clear:
                    raise ValueError(
                        "This face is too small or unclear for a reference. Save a tag only."
                    )
                person = self.save_reference_sample(
                    db, actor, sid, fid, active, confirmed
                )
                db.execute(
                    "INSERT OR REPLACE INTO photo_reference_bindings VALUES(?,?,?,?)",
                    (sid, key, person, confirmed),
                )
                if name is not None and name != item["ownerLabel"]:
                    revision += 1
                    self.record_edit(
                        db,
                        actor,
                        sid,
                        key,
                        revision,
                        "label",
                        fingerprint,
                        name=name,
                        person=person,
                    )
            elif active:
                sample = one(
                    db,
                    "SELECT sample FROM ring_refs WHERE face=? AND owner=?",
                    (fid, actor),
                )[0]
                # Keep this owner-confirmed identity available for subsequent
                # enrollment even when this was its last reference sample.
                db.execute(
                    "INSERT OR IGNORE INTO photo_reference_people VALUES(?,?)",
                    (active["personId"], actor),
                )
                db.execute("DELETE FROM samples WHERE id=?", (sample,))
                db.execute("UPDATE metadata SET gallery_revision=gallery_revision+1")

            if (operation == "add") != bool(active):
                # Keep reference edits out of the tag/correction undo stack.
                column = "face_results" if key == fid else "observations"
                raw = json.loads(row[column])
                id_field = "faceId" if key == fid else "personObservationId"
                next(i for i in raw if i[id_field] == key)["revision"] += 1
                db.execute(
                    f"UPDATE ring_photos SET {column}=? WHERE id=?",
                    (json.dumps(raw), sid),
                )
                db.execute(
                    "INSERT INTO ring_changes VALUES(?,?,?,?,?,?,1,?)",
                    (
                        sid,
                        key,
                        actor,
                        timestamp(),
                        "enroll" if operation == "add" else "remove_reference",
                        revision + 1,
                        int(consent),
                    ),
                )
            db.execute(
                "INSERT INTO photo_reference_requests VALUES(?,?,?)",
                (sid, request_id, fingerprint),
            )
            return self.finish(db, actor, sid)

    def edit(
        self,
        actor,
        sid,
        digest,
        target,
        revision,
        action,
        approved,
        *,
        name=None,
        candidate=None,
        box=None,
        identity_id=None,
        consent=None,
        consent_revision=None,
        face_box=None,
        request_id=None,
    ):
        if (
            not approved
            or revision < 0
            or action not in ("label", "reject", "dismiss", "undo")
        ):
            raise ValueError("Select an action and confirm the exact observation")
        if (target is None and box is None and face_box is None) or (
            box is not None and action != "label"
        ):
            raise ValueError("Select exactly one observation or a box to label")
        if (
            (candidate is not None) != (action == "reject")
            or name is not None
            and action not in ("label", "reject")
        ):
            raise ValueError("Unexpected candidate or name for action")
        if name is not None:
            name = label(name)
        fingerprint = hashlib.sha256(
            json.dumps(
                [digest, target, revision, action, name, candidate, box]
                + ([str(identity_id)] if identity_id else [])
                + (
                    [{"consent": consent, "consentRevision": consent_revision}]
                    if consent is not None
                    else []
                )
                + ([{"faceBox": face_box}] if face_box is not None else [])
            ).encode()
        ).hexdigest()
        with self.connection(write=True) as db:
            row = authorize_row(db, self.policy, actor, sid)
            record = view(row, self.policy.photo_review, db)
            if record["imageRevision"] != digest:
                raise Conflict("Image revision has changed")
            prior = db.execute(
                "SELECT fingerprint FROM photo_edits WHERE snapshot=? AND request_id=?",
                (sid, request_id),
            ).fetchone()
            if prior:
                if prior[0] != fingerprint:
                    raise Conflict("Request ID already used for a different edit")
                return record
            original = row
            items = record["people"] + [
                f for f in record["faces"] if not f["personObservationId"]
            ]
            face_only = target is None and box is None and face_box is not None
            if face_only:
                box = face_box
            if box is not None and not target:
                validate_box(box, row)
                matches = [p for p in items + record["dismissed"] if p["box"] == box]
                if not matches:
                    # Expand an isolated face-only region while retaining its IDs and journal.
                    isolated = [
                        p
                        for p in items
                        if p.get("source") == "face" and contains(box, p["box"])
                    ]
                    if len(isolated) == 1 and not any(
                        body_matching.overlaps(box, p["box"]) > 0.25
                        for p in items
                        if p is not isolated[0]
                    ):
                        if revision != isolated[0]["revision"]:
                            raise Conflict(
                                "Select the current observation before resizing"
                            )
                        matches = isolated
                if len(matches) > 1 or any("targetId" in p for p in matches):
                    raise Conflict("Select the exact observation")
                if matches:
                    item = matches[0]
                else:
                    people = json.loads(row["observations"])
                    if not name or len(people) >= 128:
                        raise ValueError("Cannot create observation")
                    item = observation(box, "face" if face_only else "manual")
                    people.append(item)
                    db.execute(
                        "UPDATE ring_photos SET observations=? WHERE id=?",
                        (json.dumps(people), sid),
                    )
                target = item.get("personObservationId") or item["faceId"]
            else:
                item = next(
                    (
                        p
                        for p in items
                        if (p.get("personObservationId") or p["faceId"]) == target
                    ),
                    None,
                )
                if not item and action == "undo":
                    item = next(
                        (p for p in record["dismissed"] if p["targetId"] == target),
                        None,
                    )
                if not item:
                    raise Missing("Observation unavailable")
            if item["revision"] != revision:
                raise Conflict("Review the current observation before editing")
            region_edit = box is not None or face_box is not None
            old_evidence = None
            if region_edit and item.get("faceId"):
                old_evidence = db.execute(
                    "SELECT vector,crop FROM ring_faces WHERE snapshot=? AND id=?",
                    (sid, item["faceId"]),
                ).fetchone()
            if box is not None and target and item["box"] != box:
                validate_box(box, row)
                if "source" not in item and item.get("faceId") == target:
                    if any(
                        contains(box, f["box"])
                        for f in record["faces"]
                        if f["faceId"] != target
                    ) or any(
                        body_matching.overlaps(box, p["box"]) > 0.25
                        for p in record["people"]
                    ):
                        raise Conflict(
                            "Select the existing body and exact face region for this group"
                        )
                    raw_people = json.loads(row["observations"])
                    raw_face = next(
                        f
                        for f in json.loads(row["face_results"])
                        if f["faceId"] == target
                    )
                    person = observation(item["box"], "face")
                    person.update(
                        personObservationId=target,
                        faceId=target,
                        revision=raw_face["revision"],
                        modelResult=raw_face["modelResult"],
                        modelMatch=raw_face.get("modelMatch"),
                    )
                    raw_people.append(person)
                    faces = json.loads(row["face_results"])
                    next(f for f in faces if f["faceId"] == target)[
                        "personObservationId"
                    ] = target
                    db.execute(
                        "UPDATE ring_photos SET observations=?,face_results=? WHERE id=?",
                        (json.dumps(raw_people), json.dumps(faces), sid),
                    )
                    item.update(person)
                    row = authorize_row(db, self.policy, actor, sid)
                if (
                    item.get("source") not in ("manual", "body", "face")
                    or item.get("faceId")
                    and face_box is None
                    and not contains(box, self.face(db, sid, item["faceId"]).box)
                ):
                    raise ValueError("Keep the selected face inside the body region")
                if item.get("faceId") and any(
                    f["faceId"] != item["faceId"] and contains(box, f["box"])
                    for f in record["faces"]
                ):
                    raise ValueError("Adjusted box contains more than one face")
                raw_people = json.loads(row["observations"])
                raw_item = next(
                    p for p in raw_people if p["personObservationId"] == target
                )
                raw_item.update(box=box, source="manual")
                item.update(box=box, source="manual")
                db.execute(
                    "UPDATE ring_photos SET observations=? WHERE id=?",
                    (json.dumps(raw_people), sid),
                )
            if action == "reject" and candidate != (item.get("modelMatch") or {}).get(
                "personId"
            ):
                raise Conflict("Model candidate changed")
            if action == "undo" and not (item.get("canUndo") or "targetId" in item):
                raise Conflict("No correction to undo")
            person = None
            if name:
                ids = self.named_people(db, name)
                if identity_id:
                    if not any(
                        entry[0] == str(identity_id)
                        for entry in self.named_people(db, name, limit=-1)
                    ):
                        raise ValueError("Identity does not match the selected name")
                    person = str(identity_id)
                elif len(ids) == 1:
                    person = ids[0][0]
                elif len(ids) > 1:
                    raise Conflict("Select the identity ID for this name")
                if action == "reject" and person == candidate:
                    raise ValueError("Replacement is the rejected identity")
            if consent is not None:
                current_revision = db.execute(
                    "SELECT count(*) FROM matching_consent_events WHERE owner=? AND person=?",
                    (actor, person),
                ).fetchone()[0]
                if current_revision != consent_revision:
                    raise Conflict(
                        "Consent changed. Refresh this person before recording a new decision."
                    )
                if not person:
                    if db.execute(
                        "SELECT 1 FROM people WHERE full_name=?", (name,)
                    ).fetchone():
                        raise Conflict(
                            "This name already belongs to an identity outside this review library"
                        )
                    person = uid()
                    db.execute("INSERT INTO people VALUES(?,?)", (person, name))
                db.execute(
                    "INSERT OR IGNORE INTO photo_reference_people VALUES(?,?)",
                    (person, actor),
                )
                set_matching_consent(db, actor, person, consent, consent)
            if face_box is not None:
                self.set_face_region(db, row, item, record, face_box)
                row = authorize_row(db, self.policy, actor, sid)
            if action == "undo":
                # Select the last edit still on this observation's undo stack.
                stack = []
                for number, (kind,) in enumerate(
                    db.execute(
                        "SELECT action FROM photo_edits WHERE snapshot=? AND target=? ORDER BY rowid",
                        (sid, target),
                    ),
                    1,
                ):
                    if kind == "undo":
                        stack.pop()
                    else:
                        stack.append(number)
                self.undo_geometry(db, row, target, stack[-1])
            self.record_edit(
                db,
                actor,
                sid,
                target,
                revision + 1,
                action,
                fingerprint,
                name=name,
                person=person,
                candidate=candidate,
                request_id=request_id,
            )
            if (
                action == "label"
                or action == "dismiss"
                or (action == "reject" and name)
            ):
                self.update_tag_samples(
                    db,
                    row,
                    actor,
                    target,
                    item,
                    record["people"],
                    person,
                    name,
                    "label" if name else action,
                )
            elif action == "undo":
                after = view(
                    authorize_row(db, self.policy, actor, sid),
                    self.policy.photo_review,
                    db,
                )
                restored = next(
                    (
                        p
                        for p in after["people"] + after["faces"]
                        if (p.get("personObservationId") or p.get("faceId")) == target
                    ),
                    {},
                )
                retained = (
                    (restored.get("identity") or {}).get("personId")
                    if restored.get("ownerLabel")
                    else None
                )
                self.update_tag_samples(
                    db,
                    row,
                    actor,
                    target,
                    item,
                    record["people"],
                    retained,
                    None,
                    action,
                )
            if region_edit:
                self.journal_geometry(db, original, target, old_evidence)
            return self.finish(db, actor, sid)

    @staticmethod
    def record_edit(
        db,
        actor,
        sid,
        target,
        revision,
        action,
        fingerprint,
        *,
        name=None,
        person=None,
        candidate=None,
        request_id=None,
    ):
        db.execute(
            "INSERT INTO photo_edits VALUES(?,?,?,?,?,?,?,?)",
            (sid, target, request_id, fingerprint, action, candidate, name, person),
        )
        db.execute(
            "INSERT INTO ring_changes VALUES(?,?,?,?,?,?,1,0)",
            (sid, target, actor, timestamp(), action, revision),
        )
