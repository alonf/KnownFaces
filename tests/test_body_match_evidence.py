"""Run with pytest or in the installed image against a disposable synthetic gallery."""

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import numpy as np
from PIL import Image

from knownfaces import body_matching, photo_store
from knownfaces.photo_store import PhotoStore, owner_id
from knownfaces.remote_policy import RemotePolicy
from knownfaces.store import timestamp


class NoFaces:
    threshold = 0.82

    def inspect(self, data, **options):
        return "image/png", []


@contextmanager
def synthetic_gallery():
    policy = RemotePolicy.model_validate(
        dict(
            tenant_id=uuid4(),
            api_id=uuid4(),
            connector_id=uuid4(),
            authorized_user_oid=uuid4(),
            resource="https://fixture.invalid/mcp",
            photo_review={
                "app_origin": "https://review.invalid",
                "permissions": ["label"],
            },
        )
    )
    actor = owner_id(policy)

    def descriptor(image, *_):
        # The first reference and the independent probe match. The third reference
        # also clears the threshold, with a slightly lower cosine score.
        score = {10: 1.0, 20: 0.4, 30: 0.94, 40: 1.0, 41: 1.0}[
            image.getpixel((0, 0))[0]
        ]
        return np.array([score, (1 - score**2) ** 0.5], np.float32), None

    with (
        TemporaryDirectory() as directory,
        patch.object(photo_store, "body_boxes", return_value=[[0, 0, 60, 120]]),
        patch.object(body_matching, "extract", side_effect=descriptor),
    ):
        store = PhotoStore(Path(directory) / "synthetic.db", NoFaces(), policy)
        with store.connection(write=True) as db:
            pid = str(uuid4())
            db.execute("INSERT INTO people VALUES(?,?)", (pid, "Fixture participant"))
            db.execute("INSERT INTO photo_reference_people VALUES(?,?)", (pid, actor))
            db.execute(
                "INSERT INTO matching_participants VALUES(?,?,0,1,?)",
                (pid, actor, timestamp()),
            )

        def photo(marker):
            buf = BytesIO()
            Image.new("RGB", (80, 160), (marker, 50, 100)).save(buf, "PNG")
            saved = store.save(
                actor, "fixture", str(marker), buf.getvalue(), timestamp()
            )
            return store.analyze(actor, saved["snapshotId"])

        def tag(record, name):
            item = record["people"][0]
            return store.change(
                actor,
                record["snapshotId"],
                record["imageRevision"],
                item["personObservationId"],
                None,
                item["revision"],
                name,
                True,
                request_id=str(uuid4()),
            )

        yield store, actor, pid, photo, tag


def test_body_match_requires_surviving_evidence():
    with synthetic_gallery() as (store, actor, pid, photo, tag):
        first = tag(photo(10), "Fixture participant")
        tag(photo(20), "Fixture participant")
        probe = photo(40)
        sid = probe["snapshotId"]

        def read():
            return store.read(actor, sid)["people"][0]

        assert read()["result"] == "possible_body"
        assert read()["modelMatch"]["similarity"] == 1
        first = tag(first, "Fixture participant")
        assert read()["modelMatch"]["similarity"] == 1
        # Existing decisions from the previous release have no sample evidence.
        with store.connection(write=True) as db:
            db.execute("DELETE FROM body_match_evidence WHERE snapshot=?", (sid,))
        assert read()["modelMatch"] is None
        probe = store.analyze(actor, sid)
        assert read()["result"] == "possible_body"
        decision = dict(snapshotId=sid, status="possible_body", people=probe["people"])
        sent = store.claim_alert(actor, "fixture", "40", decision)
        key = sent["deliveryKey"]
        tag(first, "Corrected tag")
        # Subsequent recoveries see the committed withdrawal.
        assert read()["modelMatch"] is None
        assert read()["result"] == "no_match"
        queued = next(
            p
            for p in store.recent(actor, "needs-review")["items"]
            if p["snapshotId"] == sid
        )
        assert queued["status"] == "no_match"
        recovered = store.delivery(actor, "fixture", "40", False)
        assert recovered["deliveryKey"] == key and recovered["status"] == "no_match"
        assert recovered["people"][0]["identity"] is None
        # Fresh, independently qualifying references can sustain the match.
        first = tag(store.read(actor, first["snapshotId"]), "Fixture participant")
        # A replacement at the same region cannot revive an old decision.
        assert read()["modelMatch"] is None
        alternate = tag(photo(30), "Fixture participant")
        store.analyze(actor, sid)
        tag(first, "Corrected tag")
        assert read()["modelMatch"]["similarity"] == 0.94
        assert read()["identity"]["personId"] == pid
        # A later analysis may independently identify the same person. A retry
        # of the earlier notification cannot adopt that new sample or score.
        retry = store.delivery(actor, "fixture", "40", False)
        assert retry["deliveryKey"] == key
        assert (
            retry["status"] == "no_match" and retry["people"][0]["modelMatch"] is None
        )
        confirmed = tag(store.read(actor, sid), "Owner assertion")
        tag(alternate, "Other correction")
        assert read()["result"] == "confirmed"
        assert read()["ownerLabel"] == confirmed["people"][0]["ownerLabel"]
        assert read()["modelMatch"] is None
        with store.connection() as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM person_body_samples WHERE person=?", (pid,)
                ).fetchone()[0]
                == 1
            )


def test_alert_recovery_uses_one_read_transaction():
    with synthetic_gallery() as (store, actor, pid, photo, tag):
        first = tag(photo(10), "Fixture participant")
        store.claim_alert(actor, "fixture", "40", photo(40))
        # Commit a correction on a second connection just after recovery reads
        # the authorized photo. WAL readers should still see the original snapshot.
        authorize = photo_store.authorize_row

        def interleave(db, *args):
            row = authorize(db, *args)
            with patch.object(photo_store, "authorize_row", authorize):
                tag(first, "Corrected tag")
            return row

        with patch.object(photo_store, "authorize_row", side_effect=interleave):
            in_flight = store.delivery(actor, "fixture", "40", False)
        assert in_flight["people"][0]["identity"]["personId"] == pid
        assert store.delivery(actor, "fixture", "40", False)["status"] == "no_match"


def test_recovery_uses_only_the_original_scores_and_samples():
    with synthetic_gallery() as (store, actor, _, photo, tag):
        alternate = tag(photo(30), "Fixture participant")
        # A newer, stronger match must not inflate an already claimed alert.
        other_probe = photo(41)
        other_sid = other_probe["snapshotId"]
        receipt = store.claim_alert(actor, "fixture", "41", other_probe)
        assert receipt["people"][0]["modelMatch"]["similarity"] == 0.94
        tag(photo(10), "Fixture participant")
        assert (
            store.analyze(actor, other_sid)["people"][0]["modelMatch"]["similarity"]
            == 1
        )
        retained = store.delivery(actor, "fixture", "41", False)
        assert retained["people"][0]["modelMatch"]["similarity"] == 0.94
        tag(alternate, "Other correction")
        assert store.delivery(actor, "fixture", "41", False)["status"] == "no_match"


def test_legacy_alert_without_original_evidence_drops_body_suggestion():
    with synthetic_gallery() as (store, actor, _, photo, tag):
        tag(photo(10), "Fixture participant")
        receipt = store.claim_alert(actor, "fixture", "40", photo(40))
        assert receipt["status"] == "possible_body"
        with store.connection(write=True) as db:
            db.execute(
                "DELETE FROM alert_body_evidence WHERE delivery_key=?",
                (receipt["deliveryKey"],),
            )
        recovered = store.delivery(actor, "fixture", "40", False)
        assert recovered["deliveryKey"] == receipt["deliveryKey"]
        assert (
            recovered["status"] == "no_match"
            and recovered["people"][0]["identity"] is None
        )


if __name__ == "__main__":
    test_body_match_requires_surviving_evidence()
    test_alert_recovery_uses_one_read_transaction()
    test_recovery_uses_only_the_original_scores_and_samples()
    test_legacy_alert_without_original_evidence_drops_body_suggestion()
    print(
        "Synthetic reference correction and alert recovery passed inside the installed image"
    )
