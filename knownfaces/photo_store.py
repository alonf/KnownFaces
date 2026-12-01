"""Home-only original photos, per-photo observations and consented references."""

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID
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
CREATE TABLE IF NOT EXISTS photo_reference_requests (
 snapshot TEXT NOT NULL REFERENCES ring_photos ON DELETE CASCADE, request_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, PRIMARY KEY(snapshot,request_id));
CREATE TABLE IF NOT EXISTS photo_reference_people (
 person TEXT PRIMARY KEY REFERENCES people ON DELETE CASCADE, owner TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_reference_consent (
 face TEXT PRIMARY KEY REFERENCES ring_refs ON DELETE CASCADE, confirmed_name TEXT NOT NULL);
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
CREATE INDEX IF NOT EXISTS photo_review_recent ON ring_photos(owner,captured DESC,id DESC);
CREATE TABLE IF NOT EXISTS photo_cursor_key (singleton INTEGER PRIMARY KEY CHECK(singleton=1), key BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS photo_page_handles (
 handle TEXT PRIMARY KEY, cursor TEXT NOT NULL UNIQUE, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_migrations (name TEXT PRIMARY KEY);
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


REVIEW_COLUMNS = "id,owner,location,camera,event,captured,expires,digest,width,height,status,observations,face_results"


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


def reconcile_manual(manual, detected):
    """Keep the owner's original region and journal only for an unambiguous detection."""
    candidates = [[] for _ in manual]
    claimants = [0] * len(detected)
    for i, item in enumerate(manual):
        x, y, w, h = item["box"]
        for j, region in enumerate(detected):
            dx, dy, dw, dh = region["box"]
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
                item["faceId"] = detected[j]["faceId"]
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
    dismissed = []
    linked = {}
    for item in targets:
        key = item.get("personObservationId") or item["faceId"]
        count, stack = edits.get(key, (0, []))
        item["revision"] = item.get("revision", 0) + count
        item["canUndo"] = bool(stack)
        raw = item.get("modelMatch")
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
                    k: linked[f["faceId"]][k]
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
                t.get("modelMatch")
                and t["identity"]
                and t["identity"].get("personId") == t["modelMatch"]["personId"]
                for t in active
            )
            else "confirmed"
            if any(t["ownerLabel"] for t in active)
            else "no_match"
            if faces
            else "no_usable_face"
            if people
            else "no_person_detected"
        )
    return dict(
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
        needsReview=photo["status"] in ("pending", "failed")
        or any(t["result"] not in ("confirmed", "match") for t in active),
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
            if t["identity"] and t["identity"]["personId"]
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
                            "needsReview",
                        )
                    }
                )
            return dict(items=items, next=None)

    def gallery_rows(self, db):
        return db.execute(
            """SELECT person_id,embedding FROM (
            SELECT person_id,embedding,row_number() OVER(PARTITION BY person_id ORDER BY rowid DESC) n
            FROM samples WHERE exemplar=2 AND snapshot_id IS NULL AND
            (id IN (SELECT sample FROM ring_refs) OR person_id IN (SELECT value FROM json_each(?))))
            WHERE n<=8 ORDER BY person_id""",
            (json.dumps([str(v) for v in self.policy.subjects.values()]),),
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
            return view(authorize_row(db, self.policy, actor, sid), review, db)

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
            targets = result["people"] + [
                f for f in result["faces"] if not f["personObservationId"]
            ]
            return (
                marked(row, () if clean else targets, candidates) if preview else result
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
                    people = reconcile_manual(manual, people)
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
    ):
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
            request_id=request_id,
        )

    def named_people(self, db, name):
        return db.execute(
            """SELECT id FROM people WHERE full_name=? AND
            (id IN (SELECT person FROM ring_refs WHERE owner=?)
             OR id IN (SELECT person FROM photo_reference_people WHERE owner=?)
             OR id IN (SELECT value FROM json_each(?))) LIMIT 2""",
            (
                name,
                owner_id(self.policy),
                owner_id(self.policy),
                json.dumps([str(v) for v in self.policy.subjects.values()]),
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
                person = self.save_reference_sample(
                    db, actor, sid, fid, active, confirmed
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
        request_id=None,
    ):
        if (
            not approved
            or revision < 0
            or action not in ("label", "reject", "dismiss", "undo")
        ):
            raise ValueError("Select an action and confirm the exact observation")
        if (target is None) == (box is None) or box is not None and action != "label":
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
            items = record["people"] + [
                f for f in record["faces"] if not f["personObservationId"]
            ]
            if box is not None:
                validate_box(box, row)
                matches = [p for p in items + record["dismissed"] if p["box"] == box]
                if len(matches) > 1 or any("targetId" in p for p in matches):
                    raise Conflict("Select the exact observation")
                if matches:
                    item = matches[0]
                else:
                    people = json.loads(row["observations"])
                    if not name or len(people) >= 128:
                        raise ValueError("Cannot create observation")
                    item = observation(box, "manual")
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
            if action == "reject" and candidate != (item.get("modelMatch") or {}).get(
                "personId"
            ):
                raise Conflict("Model candidate changed")
            if action == "undo" and not (item.get("canUndo") or "targetId" in item):
                raise Conflict("No correction to undo")
            person = None
            if name:
                ids = self.named_people(db, name)
                if len(ids) == 1:
                    person = ids[0][0]
                if action == "reject" and person == candidate:
                    raise ValueError("Replacement is the rejected identity")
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
