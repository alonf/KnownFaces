"""Home-only original photos, per-photo observations and consented references."""

import asyncio
import hashlib
import sqlite3
import json
from datetime import UTC, datetime, timedelta
from io import BytesIO

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from .store import Conflict, Missing, Store, label, one, timestamp, uid
from .vision import Face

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
CREATE TABLE IF NOT EXISTS ring_sightings (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE,
 person TEXT NOT NULL REFERENCES people ON DELETE CASCADE, PRIMARY KEY(snapshot,person));
CREATE TABLE IF NOT EXISTS ring_changes (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, target TEXT NOT NULL, actor TEXT NOT NULL,
 at TEXT NOT NULL, operation TEXT NOT NULL, revision INTEGER NOT NULL,
 owner_approved INTEGER NOT NULL, subject_opted_in INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ring_alerts (
 owner TEXT NOT NULL, location TEXT NOT NULL, camera TEXT NOT NULL, event TEXT NOT NULL, at TEXT NOT NULL,
 delivery_key TEXT NOT NULL UNIQUE, decision TEXT, snapshot TEXT, delivered INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(owner,location,camera,event));
CREATE TABLE IF NOT EXISTS ring_deleted (source_key TEXT PRIMARY KEY, expires TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS ring_tombstone AFTER DELETE ON ring_photos
BEGIN
 INSERT OR REPLACE INTO ring_deleted VALUES(OLD.source_key,OLD.expires);
 UPDATE ring_alerts SET decision=NULL,snapshot=NULL WHERE snapshot=OLD.id;
END;
"""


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


def body_boxes(image):
    # Bundled OpenCV pedestrian detector; no body descriptors are persisted.
    small = image.copy()
    small.thumbnail((800, 800))
    if small.width < 64 or small.height < 128:
        return []
    hog = cv2.HOGDescriptor()
    hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
    boxes, _ = hog.detectMultiScale(
        np.asarray(small)[:, :, ::-1].copy(), winStride=(8, 8)
    )
    sx, sy = image.width / small.width, image.height / small.height
    return [
        [int(x * sx), int(y * sy), int(w * sx), int(h * sy)] for x, y, w, h in boxes
    ]


def contains(body, face):
    x, y, w, h = body
    fx, fy, fw, fh = face
    return x <= fx + fw / 2 < x + w and y <= fy + fh / 2 < y + h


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
        or photo["location"] != actor
        or actor != owner_id(policy)
    ):
        raise Missing("Snapshot unavailable")
    return photo


def revision_of(photo):
    return hashlib.sha256((photo["id"] + ":" + photo["digest"]).encode()).hexdigest()


def view(photo, review):
    return dict(
        snapshotId=photo["id"],
        imageRevision=revision_of(photo),
        cameraId=photo["camera"],
        eventId=photo["event"],
        capturedAt=photo["captured"],
        width=photo["width"],
        height=photo["height"],
        status=photo["status"],
        people=json.loads(photo["observations"]),
        faces=json.loads(photo["face_results"]),
        appUrl=review.app_origin,
        reviewUrl=review.app_origin + "/?snapshot=" + photo["id"],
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


def marked(photo, candidates=()):
    image = raster(photo["original"])
    scale = min(1, 960 / max(image.size))
    image.thumbnail((960, 960))
    draw = ImageDraw.Draw(image)
    boxes = [
        (str(i), p["box"], "orange")
        for i, p in enumerate(json.loads(photo["observations"]), 1)
    ]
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
    def claim_alert(self, actor, camera, event, decision):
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
                authorize_row(db, self.policy, actor, decision["snapshotId"])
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
            return key if inserted else None

    def delivery(self, actor, camera, event, ack):
        with self.connection(write=ack) as db:
            row = one(
                db,
                "SELECT * FROM ring_alerts WHERE owner=? AND location=? AND camera=? AND event=?",
                (actor, actor, camera, event),
            )
            if ack:
                db.execute(
                    "UPDATE ring_alerts SET delivered=1,decision=NULL WHERE delivery_key=?",
                    (row["delivery_key"],),
                )
            if ack or row["delivered"] or not row["decision"]:
                return {"action": "already_handled"}
            if row["snapshot"]:
                authorize_row(db, self.policy, actor, row["snapshot"])
            return dict(json.loads(row["decision"]), deliveryKey=row["delivery_key"])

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
        self.policy = policy
        with self.connection() as db:
            db.executescript(SCHEMA)

    def gallery_rows(self, db):
        return db.execute(
            """SELECT person_id,embedding FROM (
            SELECT person_id,embedding,row_number() OVER(PARTITION BY person_id ORDER BY rowid DESC) n
            FROM samples WHERE exemplar=2 AND snapshot_id IS NULL AND
            (id IN (SELECT sample FROM ring_refs) OR person_id IN (SELECT value FROM json_each(?))))
            WHERE n<=8 ORDER BY person_id""",
            (json.dumps([str(v) for v in self.policy.subjects.values()]),),
        )

    def previous(self, actor, camera, event):
        if (
            actor != owner_id(self.policy)
            or len(camera) > 200
            or not event.strip()
            or len(event) > 256
        ):
            raise ValueError("Event or camera unavailable")
        with self.connection() as db:
            check_event(db, actor, camera, event)
            row = db.execute(
                "SELECT id FROM ring_photos WHERE location=? AND camera=? AND event=?",
                (actor, camera, event),
            ).fetchone()
            if row:
                return view(
                    authorize_row(db, self.policy, actor, row[0]),
                    self.policy.photo_review,
                )

    def save(self, actor, camera, event, data, captured):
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
            return view(authorize_row(db, self.policy, actor, sid), review)

    def read(self, actor, sid, preview=False, candidates=(), image_revision=None):
        with self.connection() as db:
            row = authorize_row(db, self.policy, actor, sid)
            if candidates and (
                len(candidates) > 8 or image_revision != revision_of(row)
            ):
                raise ValueError(
                    "Supply the current image revision and at most eight candidate boxes"
                )
            return (
                marked(row, candidates)
                if preview
                else view(row, self.policy.photo_review)
            )

    def analyze(self, actor, sid):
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
                    _, faces = self.vision.inspect(encoded.getvalue())
                    bodies = body_boxes(image)
                    people = [observation(b, "body") for b in bodies]
                    detected = []
                    bindings = [
                        [i for i, b in enumerate(bodies) if contains(b, f.box)]
                        for f in faces
                    ]
                    for face, indices in zip(faces, bindings):
                        fid = None
                        if (
                            min(face.box[2:]) >= 16
                            and np.isfinite(face.vector).all()
                            and np.linalg.norm(face.vector) > 0
                            and face.crop
                        ):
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
                    with self.connection(write=True) as write:
                        authorize_row(write, self.policy, actor, sid)
                        write.execute(
                            "UPDATE ring_photos SET status='failed' WHERE id=? AND status IN ('pending','failed')",
                            (sid,),
                        )
                    return self.read(actor, sid)
            with self.connection(write=True) as write:
                current = authorize_row(write, self.policy, actor, sid)
                if initial and current["status"] in ("pending", "failed"):
                    manual = json.loads(current["observations"])
                    for fid, face in detected:
                        write.execute(
                            "INSERT INTO ring_faces VALUES(?,?,?,?,?,?)",
                            (
                                fid,
                                sid,
                                json.dumps(face.box),
                                face.score,
                                face.vector.astype(np.float32).tobytes(),
                                face.crop,
                            ),
                        )
                    people += manual
                else:
                    people = json.loads(current["observations"])
                targets = {p["faceId"]: p for p in people if p["faceId"]}
                ids = [
                    r[0]
                    for r in write.execute(
                        "SELECT id FROM ring_faces WHERE snapshot=? ORDER BY rowid",
                        (sid,),
                    )
                ]
                vectors = [self.face(write, sid, fid) for fid in ids]
                hits = self.matches(write, vectors)
                results = []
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
                        if initial and current["status"] in ("pending", "failed"):
                            write.execute(
                                "INSERT OR IGNORE INTO ring_sightings VALUES(?,?)",
                                (sid, pid),
                            )
                        result["modelMatch"] = dict(
                            personId=pid,
                            name=one(
                                write, "SELECT full_name FROM people WHERE id=?", (pid,)
                            )[0],
                            similarity=similarity,
                        )
                    if person:
                        person.update(
                            modelResult=result["modelResult"],
                            modelMatch=result["modelMatch"],
                        )
                    results.append(result)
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
                return view(
                    authorize_row(write, self.policy, actor, sid),
                    self.policy.photo_review,
                )

    @staticmethod
    def face(db, sid, fid):
        r = one(db, "SELECT * FROM ring_faces WHERE snapshot=? AND id=?", (sid, fid))
        return Face(
            json.loads(r["box"]),
            r["score"],
            np.frombuffer(r["vector"], np.float32),
            r["crop"],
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
        enroll=False,
        consent=False,
    ):
        if not approved or (enroll and not consent):
            raise ValueError(
                "Explicit owner approval and separate enrollment consent required"
            )
        if (target is None) == (box is None):
            raise ValueError("Select exactly one observation or box")
        with self.connection(write=True) as db:
            row = authorize_row(db, self.policy, actor, sid)
            if revision_of(row) != digest:
                raise Conflict("Image revision has changed")
            people = json.loads(row["observations"])
            if box is not None:
                validate_box(box, row)
                exact = [p for p in people if p["box"] == box]
                if len(exact) > 1:
                    raise Conflict("Select a specific observation")
                if not exact and (name is None or len(people) >= 128):
                    raise ValueError("Cannot create observation")
                person = exact[0] if exact else observation(box, "manual")
                if not exact:
                    people.append(person)
            else:
                person = next(
                    (p for p in people if p["personObservationId"] == target), None
                )
                if person is None:
                    raise Missing("Observation unavailable")
            if person["revision"] != revision:
                raise Conflict("Review the current marked observation before editing")
            if enroll:
                fid = person["faceId"]
                if not fid or not person["ownerLabel"]:
                    raise ValueError("Select a labeled observation with a usable face")
                if db.execute(
                    "SELECT 1 FROM ring_refs WHERE face=?", (fid,)
                ).fetchone():
                    raise Conflict("Face already enrolled")
                pid = uid()
                db.execute(
                    "INSERT INTO people VALUES(?,?)", (pid, person["ownerLabel"])
                )
                sample = self.add_sample(db, pid, None, self.face(db, sid, fid), 2)
                db.execute(
                    "INSERT INTO ring_refs VALUES(?,?,?,?,?)",
                    (fid, pid, sample, actor, timestamp()),
                )
            else:
                person["ownerLabel"] = label(name) if name is not None else None
            person["revision"] += 1
            status = row["status"]
            if status == "no_person_detected":
                status = "no_usable_face"
            db.execute(
                "UPDATE ring_photos SET observations=?,status=? WHERE id=?",
                (json.dumps(people), status, sid),
            )
            db.execute(
                "INSERT INTO ring_changes VALUES(?,?,?,?,?,?,?,?)",
                (
                    sid,
                    person["personObservationId"],
                    actor,
                    timestamp(),
                    "enroll" if enroll else "label",
                    person["revision"],
                    int(approved),
                    int(enroll and consent),
                ),
            )
            return view(
                authorize_row(db, self.policy, actor, sid), self.policy.photo_review
            )
