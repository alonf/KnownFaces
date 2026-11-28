"""Synthetic end-to-end HTTP/MCP and signed-in local review. No external accounts."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from uuid import uuid4

import jwt
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from knownfaces import ring_media, ring_store
from knownfaces.app import create_app
from knownfaces.remote import build_remote
from knownfaces.remote_oauth import EntraVerifier
from knownfaces.remote_policy import RemotePolicy
from knownfaces.remote_store import RemoteStore
from knownfaces.retention import maintain
from knownfaces.vision import Face
from test_remote import invoke as call
from test_remote import resource, signing_key  # noqa: F401 (shared pytest fixtures)


def photo(color, rotate=False):
    out = BytesIO()
    im = Image.new("RGB", (320, 240), color)
    exif = Image.Exif()
    if rotate:
        exif[274] = 6
    im.save(out, "JPEG", exif=exif)
    return out.getvalue()


class Vision:
    def inspect(self, data):
        image = Image.open(BytesIO(data))
        red, green, _ = image.getpixel((0, 0))
        faces = []
        for i, present in enumerate([red > 150, green > 150]):
            if present:
                faces.append(
                    Face(
                        [20 + i * 150, 25, 24, 32],
                        0.98,
                        np.eye(128, dtype=np.float32)[i],
                        b"crop",
                    )
                )
        return "image/png", faces


@pytest.fixture
def flow(tmp_path, monkeypatch, request):
    _, token, old, _, _ = request.getfixturevalue("resource")
    keypair = request.getfixturevalue("signing_key")
    policy = RemotePolicy.model_validate(
        old.model_dump()
        | {
            "subjects": {},
            "snapshots": {},
            "cameras": {"cam": "primary"},
            "ring": {
                "app_origin": "https://review.example.invalid",
                "bridge_origin": "https://ring.example.invalid",
                "cameras": {"cam": "loc"},
                "receiver_id": "test-receiver",
                "permissions": ["intake", "label", "enroll"],
            },
        }
    )
    policyfile = tmp_path / "policy.json"
    policyfile.write_text(policy.model_dump_json())
    monkeypatch.setenv("KF_REVIEW_POLICY", str(policyfile))
    local = create_app(tmp_path, Vision())
    db = RemoteStore(local.state.store.path, Vision(), policy)
    verifier = EntraVerifier(policy)
    key = jwt.PyJWK.from_dict(
        jwt.algorithms.RSAAlgorithm.to_jwk(keypair.public_key(), as_dict=True)
        | {"kid": "synthetic-key", "use": "sig", "alg": "RS256"}
    )
    verifier.keys.get_signing_keys = lambda **kwargs: [key]

    async def receiver(config, cam, event):
        if event == "wait":
            return None
        if event == "broken":
            raise ValueError("unavailable")
        return photo(
            {"two": (255, 255, 0), "face": (255, 0, 0), "back": (0, 0, 255)}.get(
                event, (0, 0, 0)
            ),
            event == "miss",
        ), datetime.now(UTC).isoformat()

    monkeypatch.setattr(ring_media, "receive", receiver)
    monkeypatch.setattr(
        ring_store,
        "body_boxes",
        lambda im: [[0, 5, 100, 180]] if im.getpixel((0, 0))[2] > 150 else [],
    )
    scopes = " ".join(
        "knownfaces." + s for s in ("read", "intake", "label", "enroll", "recognize")
    )
    with (
        TestClient(
            build_remote(policy, db, verifier), base_url=policy.resource[:-4]
        ) as remote,
        TestClient(local) as ui,
    ):

        def invoke(name, params, scope=scopes):
            reply = call(remote, token(scope), name, params)
            if reply.status_code != 200:
                return {"error": reply.status_code}
            result = reply.json()["result"]
            if result.get("isError"):
                return {"error": result["content"][0]["text"]}
            return result.get("structuredContent") or result["content"]

        invoke.remote_app = remote.app
        invoke.bearer = token(scopes)
        yield invoke, ui, db, policyfile


def test_event_lifecycle(flow, tmp_path):
    import json

    invoke, ui, db, policyfile = flow
    assert invoke("knownfaces_app", {})["appUrl"] == "https://review.example.invalid"

    def submit(event, scope=None):
        args = ("submit_ring_photo", dict(cameraId="cam", eventId=event))
        return invoke(*args, scope=scope) if scope else invoke(*args)

    assert "error" in submit("face", "knownfaces.read")
    receipt = submit("face", "knownfaces.intake")
    assert "people" not in receipt and receipt["status"] == "saved"
    a = submit("face")
    assert a["status"] == "no_match"
    assert submit("face") == a and len(a["people"]) == 1
    sid = a["snapshotId"]
    p = a["people"][0]
    edit = dict(
        snapshotId=sid,
        imageRevision=a["imageRevision"],
        personObservationId=p["personObservationId"],
        revision=0,
        ownerApproved=True,
    )
    assert "error" in invoke(
        "label_ring_person", edit | {"ownerLabel": "Example"}, "knownfaces.read"
    )
    assert "error" in invoke(
        "label_ring_person", edit | {"ownerLabel": "Example", "ownerApproved": False}
    )
    result = invoke("label_ring_person", edit | {"ownerLabel": "דמות בדיקה"})
    assert result["people"][0]["ownerLabel"] == "דמות בדיקה"
    reviewpath = "/v1/ring-review/" + sid
    assert (
        ui.get(reviewpath).status_code == 401
        and ui.get(reviewpath + "/preview").status_code == 401
    )
    creds = json.loads((tmp_path / "credentials.json").read_text())
    assert (
        ui.get(
            reviewpath, headers={"authorization": "Bearer " + creds["read"]}
        ).status_code
        == 403
    )
    assert (
        ui.post(
            "/login", json={"token": creds["admin"]}, headers={"x-knownfaces-ui": "1"}
        ).status_code
        == 200
    )
    assert ui.get(result["reviewUrl"].split(".invalid")[1]).status_code == 200
    assert ui.get(reviewpath).json()["people"] == result["people"]
    assert ui.get(reviewpath + "/preview").headers["content-type"] == "image/jpeg"
    assert invoke("preview_ring_photo", {"snapshotId": sid})[0]["type"] == "image"
    edit["revision"] = 1
    assert "error" in invoke("enroll_ring_face", edit | {"subjectOptedIn": False})
    assert "error" in invoke(
        "enroll_ring_face", edit | {"subjectOptedIn": True}, "knownfaces.label"
    )
    enrolled = invoke("enroll_ring_face", edit | {"subjectOptedIn": True})
    assert enrolled["people"][0]["modelResult"] == "no_match"
    again = invoke("analyze_ring_photo", {"snapshotId": sid})
    assert again["status"] == "match" and again["people"][0]["faceId"] == p["faceId"]
    assert again["people"][0]["modelMatch"]["name"] == result["people"][0]["ownerLabel"]
    with db.connection() as sql:
        assert [
            sql.execute("SELECT count(*) FROM " + t).fetchone()[0]
            for t in ("ring_photos", "samples", "deliveries")
        ] == [1, 1, 0]
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM ring_sightings").fetchone()[0] == 0
    next_photo = submit("two")
    assert next_photo["status"] == "match"
    invoke("analyze_ring_photo", {"snapshotId": next_photo["snapshotId"]})
    now = datetime.now(UTC)
    history = invoke(
        "visit_history",
        dict(
            subject=again["people"][0]["modelMatch"]["personId"],
            start=(now - timedelta(hours=1)).isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
        ),
    )
    assert len(history["observations"]) == 1
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM ring_sightings").fetchone()[0] == 1
    policy = json.loads(policyfile.read_text())
    policy["ring"]["cameras"] = {"else": "loc"}
    policyfile.write_text(json.dumps(policy))
    assert (
        ui.get(reviewpath).status_code == 404
        and ui.get(reviewpath + "/preview").status_code == 404
    )
    maintain(db.path, forget=again["people"][0]["modelMatch"]["personId"], apply=True)
    assert "error" in invoke("review_ring_photo", {"snapshotId": sid})


def test_back_missed_two_and_limits(flow):
    invoke, ui, db, _ = flow

    def submit(event):
        return invoke("submit_ring_photo", dict(cameraId="cam", eventId=event))

    assert (
        submit("wait")["status"] == "pending" and submit("broken")["status"] == "failed"
    )
    assert "error" in invoke(
        "submit_ring_photo", dict(cameraId="unapproved", eventId="back")
    )
    back = submit("back")
    p = back["people"][0]
    assert p["faceId"] is None and back["status"] == "no_usable_face"
    edit = dict(
        snapshotId=back["snapshotId"],
        imageRevision=back["imageRevision"],
        revision=0,
        ownerApproved=True,
        personObservationId=p["personObservationId"],
    )
    assert (
        invoke("label_ring_person", edit | {"ownerLabel": "Back"})["people"][0][
            "ownerLabel"
        ]
        == "Back"
    )
    assert "error" in invoke(
        "enroll_ring_face", edit | {"revision": 1, "subjectOptedIn": True}
    )
    assert len(submit("two")["people"]) == 2
    missed = submit("miss")
    assert (missed["width"], missed["height"]) == (240, 320) and missed[
        "status"
    ] == "no_person_detected"
    args = dict(
        snapshotId=missed["snapshotId"],
        imageRevision=missed["imageRevision"],
        box=[2, 4, 100, 150],
        revision=0,
        ownerApproved=True,
        ownerLabel="Manual",
    )
    assert "error" in invoke("label_ring_person", args | {"imageRevision": "wrong"})
    assert "error" in invoke("label_ring_person", args | {"box": [220, 5, 30, 10]})
    assert "error" in invoke(
        "label_ring_person",
        edit
        | {
            "snapshotId": missed["snapshotId"],
            "imageRevision": missed["imageRevision"],
            "ownerLabel": "Wrong target",
        },
    )
    preview = dict(
        snapshotId=missed["snapshotId"],
        imageRevision=missed["imageRevision"],
        candidateBoxes=[args["box"]],
    )
    assert invoke("preview_ring_photo", preview)[0]["type"] == "image"
    assert "error" in invoke("preview_ring_photo", preview | {"imageRevision": "stale"})
    assert not invoke("review_ring_photo", {"snapshotId": missed["snapshotId"]})[
        "people"
    ]
    manual = invoke("label_ring_person", args)["people"][0]
    assert manual["source"] == "manual" and manual["faceId"] is None
    args.pop("box")
    args["personObservationId"] = manual["personObservationId"]
    assert (
        invoke("label_ring_person", args | {"revision": 1, "ownerLabel": "Correction"})[
            "people"
        ][0]["ownerLabel"]
        == "Correction"
    )
    assert (
        invoke("label_ring_person", args | {"revision": 2, "ownerLabel": None})[
            "people"
        ][0]["ownerLabel"]
        is None
    )
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM samples").fetchone()[0] == 0
    maintain(db.path, apply=True, now=datetime.now(UTC) + timedelta(days=8))
    assert "error" in invoke("review_ring_photo", {"snapshotId": missed["snapshotId"]})


def test_notifications_and_withdrawal(flow):
    invoke, _, db, _ = flow
    args = dict(cameraId="cam", eventId="face", personVisible=True)
    outcome = invoke("prepare_ring_alert", args)
    assert (
        outcome["action"] == "send_once"
        and outcome["status"] == "no_match"
        and outcome["reviewUrl"]
    )
    assert invoke("prepare_ring_alert", args) == {"action": "already_handled"}
    delivery = dict(cameraId="cam", eventId="face", delivered=False)
    assert invoke("ring_alert_delivery", delivery) == outcome
    assert invoke("ring_alert_delivery", delivery | {"delivered": True}) == {
        "action": "already_handled"
    }
    assert invoke("ring_alert_delivery", delivery) == {"action": "already_handled"}
    assert invoke("prepare_ring_alert", args | {"urgent": True}) == {
        "action": "send_urgent_immediately"
    }
    assert (
        invoke("prepare_ring_alert", args | {"eventId": "miss"})["status"]
        == "no_usable_face"
    )
    assert (
        invoke(
            "prepare_ring_alert",
            args | {"eventId": "wait", "eventReceivedAt": "2020-01-01T00:00:00Z"},
        )["status"]
        == "pending"
    )
    assert (
        maintain(db.path, ring_snapshot=outcome["snapshotId"], apply=True)[
            "ring_snapshots"
        ]
        == 1
    )
    assert "error" in invoke("submit_ring_photo", dict(cameraId="cam", eventId="face"))


def test_budget_preserves_photo_and_urgent_never_waits():
    import asyncio
    from knownfaces.ring_alert import prepare

    async def scenario():
        counts = []

        async def submit():
            counts.append("submit")
            return {
                "snapshotId": "test",
                "reviewUrl": "https://owner.invalid/?snapshot=test",
            }

        async def slow(sid):
            await asyncio.sleep(2)

        async def picture(sid):
            return b"synthetic preview"

        async def claim(decision):
            counts.append("claim")
            return True

        args = dict(
            submit=submit,
            analyze=slow,
            preview=picture,
            claim=claim,
            wait=0.03,
            deadline=0.3,
            visible=True,
            photo_age=None,
        )
        urgent, _ = await prepare(urgent=True, **args)
        assert urgent["action"] == "send_urgent_immediately" and not counts
        result, img = await asyncio.wait_for(prepare(urgent=False, **args), 0.6)
        assert result["status"] == "pending" and result["snapshotId"] == "test"
        assert img == b"synthetic preview" and counts == ["submit", "claim"]

    asyncio.run(scenario())


def test_bound_ring_handoff(tmp_path, monkeypatch):
    import asyncio
    from knownfaces.remote_policy import RingPolicy

    policy = RingPolicy(
        app_origin="https://home.invalid",
        bridge_origin="https://ring.invalid",
        cameras={"camera": "home"},
        receiver_id="receiver",
    )
    token = tmp_path / "receiver"
    token.write_text("test-only")
    monkeypatch.setattr(ring_media, "TOKEN_PATH", token)
    item = str(uuid4())
    ready = dict(
        status="ready",
        source="event",
        location_id="home",
        device_id="camera",
        event_id="event",
        item_id=item,
        uri=f"https://ring.invalid/media/items/{item}?grant=" + "z" * 43,
        mime_type="image/jpeg",
        captured_at=datetime.now(UTC).isoformat(),
        expires_at=(datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
    )

    async def share(origin, headers, args):
        assert origin == policy.bridge_origin and headers == {
            "Authorization": "Bearer test-only"
        }
        assert args == dict(
            location_id="home",
            device_id="camera",
            event_id="event",
            receiver_id="receiver",
            kind="photo",
        )
        return ready

    monkeypatch.setattr(ring_media, "request_share", share)
    calls = []

    def download(url, headers):
        calls.append(url.hostname)
        return b"synthetic"

    monkeypatch.setattr(ring_media, "download", download)

    def receive():
        return asyncio.run(ring_media.receive(policy, "camera", "event"))

    assert receive()[0] == b"synthetic"
    for field, value in [
        ("uri", "https://other.invalid/media/items/" + item + "?grant=" + "z" * 43),
        ("device_id", "else"),
        ("event_id", "wrong"),
        ("location_id", "another"),
        ("mime_type", "video/mp4"),
        ("expires_at", "2020-01-01T00:00:00Z"),
    ]:
        before = ready[field]
        ready[field] = value
        with pytest.raises(ValueError, match="unavailable"):
            receive()
        ready[field] = before
    assert calls == ["ring.invalid"]

    def revoked(*args):
        raise PermissionError("secret grant must not escape")

    monkeypatch.setattr(ring_media, "download", revoked)
    with pytest.raises(ValueError, match="^Ring photo unavailable$"):
        receive()


def test_streamable_mcp_client(flow):
    import asyncio
    import socket
    import threading
    import time
    import httpx2
    import uvicorn
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    invoke, _, _, _ = flow
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        # The outer test fixture owns the ASGI lifespan.
        server = uvicorn.Server(
            uvicorn.Config(
                invoke.remote_app, log_level="error", lifespan="off", access_log=False
            )
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()

        async def scenario():
            async with httpx2.AsyncClient(
                headers={
                    "Host": "agent.example.invalid",
                    "Authorization": "Bearer " + invoke.bearer,
                },
                trust_env=False,
            ) as http:
                async with Client(
                    streamable_http_client(url, http_client=http)
                ) as client:

                    async def call(name, args):
                        result = await client.call_tool(name, args)
                        assert not result.is_error, result.content
                        return result.structured_content

                    receipt = await call(
                        "submit_ring_photo", {"cameraId": "cam", "eventId": "face"}
                    )
                    person = receipt["people"][0]
                    args = {
                        "snapshotId": receipt["snapshotId"],
                        "imageRevision": receipt["imageRevision"],
                        "revision": 0,
                        "personObservationId": person["personObservationId"],
                        "ownerApproved": True,
                    }
                    await call(
                        "label_ring_person", args | {"ownerLabel": "Synthetic visitor"}
                    )
                    await call(
                        "enroll_ring_face",
                        args | {"revision": 1, "subjectOptedIn": True},
                    )
                    result = await call(
                        "analyze_ring_photo", {"snapshotId": receipt["snapshotId"]}
                    )
                    assert (
                        result["status"] == "match"
                        and result["people"][0]["ownerLabel"] == "Synthetic visitor"
                    )
                    back = await call(
                        "submit_ring_photo", {"cameraId": "cam", "eventId": "back"}
                    )
                    assert back["people"][0]["faceId"] is None
                    reply = await client.call_tool(
                        "preview_ring_photo", {"snapshotId": back["snapshotId"]}
                    )
                    assert any(item.type == "image" for item in reply.content)

        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.02)
            assert server.started
            asyncio.run(asyncio.wait_for(scenario(), 25))
        finally:
            server.should_exit = True
            thread.join(6)


def test_snapshot_conflicts_scope_and_original(flow):
    from concurrent.futures import ThreadPoolExecutor
    from knownfaces.ring_store import RingStore, owner_id
    from knownfaces.store import Conflict, Missing

    _, _, base, path = flow
    policy = RemotePolicy.load(path)
    store = RingStore(base.path, Vision(), policy)
    owner = owner_id(policy)
    jpg = photo((255, 0, 0), True)
    at = datetime.now(UTC).isoformat()

    def intake(_):
        return store.save(owner, "cam", "race", jpg, at)

    with ThreadPoolExecutor(4) as workers:
        receipts = list(workers.map(intake, range(4)))
    sid = receipts[0]["snapshotId"]
    assert all(r == receipts[0] for r in receipts)
    with pytest.raises(Conflict):
        store.save(owner, "cam", "race", photo((0, 0, 0)), at)
    with pytest.raises(Missing):
        store.read("other-operator", sid)
    with pytest.raises(ValueError):
        store.save(owner, "cam", "large", b"x" * (ring_media.MAX_PHOTO + 1), at)
    other = store.save(owner, "cam", "different", jpg, at)
    with pytest.raises(Conflict):
        store.change(
            owner,
            other["snapshotId"],
            receipts[0]["imageRevision"],
            None,
            [1, 2, 3, 4],
            0,
            "Label",
            True,
        )
    with base.connection() as db:
        assert (
            db.execute(
                "SELECT original FROM ring_photos WHERE id=?", (sid,)
            ).fetchone()[0]
            == jpg
        )
    assert all(base.admit_ring(owner) for _ in range(30))
    assert not base.admit_ring(owner)


def test_ambiguous_face_and_detector_failure(flow, monkeypatch):
    invoke, _, _, _ = flow
    monkeypatch.setattr(
        ring_store, "body_boxes", lambda im: [[0, 0, 100, 160], [5, 5, 110, 170]]
    )
    result = invoke("submit_ring_photo", dict(cameraId="cam", eventId="face"))
    assert len(result["people"]) == 2 and all(
        p["faceId"] is None for p in result["people"]
    )
    assert (
        len(result["faces"]) == 1 and result["faces"][0]["personObservationId"] is None
    )

    def unavailable(im):
        raise RuntimeError("Detector unavailable")

    monkeypatch.setattr(ring_store, "body_boxes", unavailable)
    result = invoke("submit_ring_photo", dict(cameraId="cam", eventId="back"))
    assert result["status"] == "failed" and result["reviewUrl"]
