"""Synthetic end-to-end HTTP/MCP and signed-in local review. No external accounts."""

from datetime import UTC, datetime, timedelta
from io import BytesIO

import jwt
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import base64
from knownfaces import photo_store
from knownfaces.app import create_app
from knownfaces.remote import build_remote
from knownfaces.remote_oauth import EntraVerifier
from knownfaces.remote_policy import PhotoPolicy, RemotePolicy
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


def upload(event, camera="cam"):
    data = photo(
        {"two": (255, 255, 0), "face": (255, 0, 0), "back": (0, 0, 255)}.get(
            event, (0, 0, 0)
        ),
        event == "miss",
    )
    return dict(
        cameraId=camera,
        eventId=event,
        capturedAt=CAPTURE,
        imageBase64=base64.b64encode(data).decode(),
    )


CAPTURE = datetime.now(UTC).isoformat()


class Vision:
    threshold = 0.82

    def inspect(self, data, *, lenient=False, region=False):
        # The color marker describes the whole frame. A person crop adds nothing.
        if region:
            return "image/png", []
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
            "photo_review": {
                "app_origin": "https://review.example.invalid",
                "permissions": ["intake", "label", "enroll"],
                # Most tests keep a saved photo unanalyzed until they ask. A home
                # from an earlier release has no such setting and never analyzes on save.
                **(
                    {"analyze_on_save": getattr(request, "param", None) == "analyze"}
                    if "analyze_on_save" in PhotoPolicy.model_fields
                    else {}
                ),
                **(
                    {
                        "network": "internet",
                        "app_origin": old.resource.removesuffix("/mcp"),
                        "browser_client_id": "d8704786-d505-4a39-b3a1-4e18c82f9931",
                    }
                    if getattr(request, "param", None) == "internet"
                    else {}
                ),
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

    monkeypatch.setattr(
        photo_store,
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

        invoke.http = remote
        invoke.token = token
        invoke.verifier = verifier
        invoke.remote_app = remote.app
        invoke.bearer = token(scopes)
        yield invoke, ui, db, policyfile


def test_event_lifecycle(flow, tmp_path):
    import json

    invoke, ui, db, policyfile = flow
    assert (
        invoke("knownfaces_app", {})["appUrl"]
        == "https://review.example.invalid/photos"
    )

    def submit(event, scope=None):
        args = ("submit_photo", upload(event))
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
        "label_person",
        edit | {"ownerLabel": "Example"},
        "knownfaces.read knownfaces.intake knownfaces.recognize",
    )
    assert "error" in invoke(
        "label_person", edit | {"ownerLabel": "Example", "ownerApproved": False}
    )
    result = invoke("label_person", edit | {"ownerLabel": "דמות בדיקה"})
    assert result["people"][0]["ownerLabel"] == "דמות בדיקה"
    reviewpath = "/v1/photo-review/" + sid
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
    assert invoke("preview_photo", {"snapshotId": sid})[0]["type"] == "image"
    edit["revision"] = 1
    assert "error" in invoke("enroll_face", edit | {"subjectOptedIn": False})
    assert "error" in invoke(
        "enroll_face", edit | {"subjectOptedIn": True}, "knownfaces.label"
    )
    enrolled = invoke("enroll_face", edit | {"subjectOptedIn": True})
    assert enrolled["people"][0]["modelResult"] == "no_match"
    again = invoke("analyze_photo", {"snapshotId": sid})
    assert again["status"] == "match" and again["people"][0]["faceId"] == p["faceId"]
    assert again["people"][0]["modelMatch"]["name"] == result["people"][0]["ownerLabel"]
    with db.connection() as sql:
        assert [
            sql.execute("SELECT count(*) FROM " + t).fetchone()[0]
            for t in ("ring_photos", "samples", "deliveries")
        ] == [1, 1, 0]
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM ring_sightings").fetchone()[0] == 1
    next_photo = submit("two")
    assert next_photo["status"] == "match"
    invoke("analyze_photo", {"snapshotId": next_photo["snapshotId"]})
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
        assert sql.execute("SELECT count(*) FROM ring_sightings").fetchone()[0] == 2
    policy = json.loads(policyfile.read_text())
    policy["photo_review"] = None
    policyfile.write_text(json.dumps(policy))
    assert (
        ui.get(reviewpath).status_code == 404
        and ui.get(reviewpath + "/preview").status_code == 404
    )
    maintain(db.path, forget=again["people"][0]["modelMatch"]["personId"], apply=True)
    assert "error" in invoke("review_photo", {"snapshotId": sid})


def test_back_missed_two_and_limits(flow):
    invoke, ui, db, _ = flow

    def submit(event):
        return invoke("submit_photo", upload(event))

    assert (
        invoke("submit_photo", upload("back", "unmapped"))["status"] == "no_usable_face"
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
        invoke("label_person", edit | {"ownerLabel": "Back"})["people"][0]["ownerLabel"]
        == "Back"
    )
    assert "error" in invoke(
        "enroll_face", edit | {"revision": 1, "subjectOptedIn": True}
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
    assert "error" in invoke("label_person", args | {"imageRevision": "wrong"})
    assert "error" in invoke("label_person", args | {"box": [220, 5, 30, 10]})
    assert "error" in invoke(
        "label_person",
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
    assert invoke("preview_photo", preview)[0]["type"] == "image"
    assert "error" in invoke("preview_photo", preview | {"imageRevision": "stale"})
    assert not invoke("review_photo", {"snapshotId": missed["snapshotId"]})["people"]
    manual = invoke("label_person", args)["people"][0]
    assert manual["source"] == "manual" and manual["faceId"] is None
    args.pop("box")
    args["personObservationId"] = manual["personObservationId"]
    assert (
        invoke("label_person", args | {"revision": 1, "ownerLabel": "Correction"})[
            "people"
        ][0]["ownerLabel"]
        == "Correction"
    )
    assert (
        invoke("label_person", args | {"revision": 2, "ownerLabel": None})["people"][0][
            "ownerLabel"
        ]
        is None
    )
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM samples").fetchone()[0] == 0
    maintain(db.path, apply=True, now=datetime.now(UTC) + timedelta(days=8))
    assert "error" in invoke("review_photo", {"snapshotId": missed["snapshotId"]})


def test_notifications_and_withdrawal(flow):
    invoke, _, db, _ = flow
    now = datetime.now(UTC).isoformat()
    timing = dict(personVisible=True, photoAvailableAt=now, eventReceivedAt=now)
    assert "error" in invoke("prepare_photo_alert", timing)
    first = invoke("submit_photo", upload("face") | {"recognize": False})
    missed = invoke("submit_photo", upload("miss") | {"recognize": False})
    args = timing | {"snapshotId": first["snapshotId"]}
    outcome = invoke("prepare_photo_alert", args)
    assert (
        outcome["action"] == "send_once"
        and outcome["status"] == "no_match"
        and outcome["reviewUrl"]
    )
    assert invoke("prepare_photo_alert", args) == {"action": "already_handled"}
    delivery = dict(cameraId="cam", eventId="face", delivered=False)
    assert invoke("photo_alert_delivery", delivery) == outcome
    assert invoke("photo_alert_delivery", delivery | {"delivered": True}) == {
        "action": "already_handled"
    }
    assert invoke("photo_alert_delivery", delivery) == {"action": "already_handled"}
    assert invoke("prepare_photo_alert", args | {"urgent": True}) == {
        "action": "send_urgent_immediately"
    }
    assert (
        invoke("prepare_photo_alert", args | {"snapshotId": missed["snapshotId"]})[
            "status"
        ]
        == "no_person_detected"
    )
    late = invoke("submit_photo", upload("wait") | {"recognize": False})
    late_args = args | {
        "snapshotId": late["snapshotId"],
        "eventReceivedAt": "2020-01-01T00:00:00Z",
    }
    result = invoke("prepare_photo_alert", late_args)
    assert (result["status"], result["useOriginalPhoto"], result["reviewUrl"]) == (
        "pending",
        True,
        late["reviewUrl"],
    )
    assert invoke("prepare_photo_alert", late_args) == {"action": "already_handled"}
    assert invoke("prepare_photo_alert", {"urgent": True, "personVisible": True}) == {
        "action": "send_urgent_immediately"
    }
    assert (
        maintain(db.path, ring_snapshot=outcome["snapshotId"], apply=True)[
            "ring_snapshots"
        ]
        == 1
    )
    assert "error" in invoke("submit_photo", upload("face"))


def test_budget_preserves_photo_and_urgent_never_waits():
    import asyncio
    from knownfaces.photo_alert import prepare

    async def scenario():
        counts = []

        saved = {
            "snapshotId": "test",
            "reviewUrl": "https://owner.invalid/?snapshot=test",
            "appUrl": "https://owner.invalid",
            "cameraId": "",
            "eventId": "test",
            "networkRequirement": "vpn",
        }

        async def slow():
            counts.append("recognition")
            await asyncio.sleep(2)

        async def claim(decision):
            counts.append("claim")
            return dict(decision, deliveryKey="key")

        result = await asyncio.wait_for(
            prepare(saved=saved, analyze=slow, claim=claim, budget=0.02, visible=True),
            0.6,
        )
        assert result["status"] == "pending" and result["useOriginalPhoto"]
        assert result["reviewUrl"] == saved["reviewUrl"] and counts == [
            "recognition",
            "claim",
        ]

    asyncio.run(scenario())


def test_bounded_upload_and_conflicts(flow):
    invoke, _, db, _ = flow
    args = upload("camera-free")
    del args["cameraId"]
    p = invoke("submit_photo", args)
    assert p["snapshotId"] and p["cameraId"] == ""
    assert invoke("submit_photo", args) == p
    assert "error" in invoke(
        "submit_photo", args | {"imageBase64": upload("face")["imageBase64"]}
    )
    assert "error" in invoke(
        "submit_photo",
        args | {"capturedAt": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()},
    )
    assert "error" in invoke(
        "submit_photo", args | {"imageBase64": "A" * (photo_store.MAX_BASE64 + 4)}
    )
    for value in (
        "https://example.invalid/private",
        "",
        "NO!",
        base64.b64encode(b"not a photo").decode(),
    ):
        assert "error" in invoke("submit_photo", args | {"imageBase64": value})
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM ring_photos").fetchone()[0] == 1


def test_png_above_legacy_transport_limit(flow):
    invoke, _, _, _ = flow
    out = BytesIO()
    rng = np.random.default_rng(42)
    Image.fromarray(rng.integers(0, 255, size=(256, 256, 3), dtype="uint8")).save(
        out, format="PNG"
    )
    payload = base64.b64encode(out.getvalue()).decode()
    assert len(payload) > 32768
    result = invoke(
        "submit_photo",
        {"eventId": "generated-png", "capturedAt": CAPTURE, "imageBase64": payload},
        "knownfaces.intake",
    )
    assert result["status"] == "saved" and result["width"] == 256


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

                    receipt = await call("submit_photo", upload("face"))
                    person = receipt["people"][0]
                    args = {
                        "snapshotId": receipt["snapshotId"],
                        "imageRevision": receipt["imageRevision"],
                        "revision": 0,
                        "personObservationId": person["personObservationId"],
                        "ownerApproved": True,
                    }
                    await call(
                        "label_person", args | {"ownerLabel": "Synthetic visitor"}
                    )
                    await call(
                        "enroll_face",
                        args | {"revision": 1, "subjectOptedIn": True},
                    )
                    result = await call(
                        "analyze_photo", {"snapshotId": receipt["snapshotId"]}
                    )
                    assert (
                        result["status"] == "match"
                        and result["people"][0]["ownerLabel"] == "Synthetic visitor"
                    )
                    back = await call("submit_photo", upload("back"))
                    assert back["people"][0]["faceId"] is None
                    reply = await client.call_tool(
                        "preview_photo", {"snapshotId": back["snapshotId"]}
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
    from knownfaces.photo_store import PhotoStore, owner_id
    from knownfaces.store import Conflict, Missing

    _, _, base, path = flow
    policy = RemotePolicy.load(path)
    store = PhotoStore(base.path, Vision(), policy)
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
        store.save(owner, "cam", "large", b"x" * (photo_store.MAX_PHOTO + 1), at)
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
    assert all(base.admit_photo(owner) for _ in range(30))
    assert not base.admit_photo(owner)


def test_ambiguous_face_and_detector_failure(flow, monkeypatch):
    invoke, _, _, _ = flow
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda im: [[0, 0, 100, 160], [5, 5, 110, 170]]
    )
    result = invoke("submit_photo", upload("face"))
    assert len(result["people"]) == 2 and all(
        p["faceId"] is None for p in result["people"]
    )
    assert (
        len(result["faces"]) == 1 and result["faces"][0]["personObservationId"] is None
    )

    def unavailable(im):
        raise RuntimeError("Detector unavailable")

    monkeypatch.setattr(photo_store, "body_boxes", unavailable)
    result = invoke("submit_photo", upload("back"))
    assert result["status"] == "failed" and result["reviewUrl"]
    assert result["analysis"] == {"state": "failed", "reason": "processing_error"}
    assert invoke("submit_photo", upload("back")) == result
    with flow[2].connection() as sql:
        assert (
            sql.execute(
                "SELECT attempts FROM photo_analysis_jobs WHERE snapshot=?",
                (result["snapshotId"],),
            ).fetchone()[0]
            == 3
        )


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_internet_snapshot_authorization(flow):
    from uuid import UUID, uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    saved = invoke("submit_photo", upload("face"))
    sid = saved["snapshotId"]
    assert saved["reviewUrl"] == policy.resource.removesuffix("/mcp") + "/photos/" + sid
    assert saved == invoke("submit_photo", upload("face"))
    http = invoke.http
    page = http.get(saved["reviewUrl"])
    assert (
        page.status_code == 200
        and 'class="remote-review"' in page.text
        and "photo-preview" in page.text
    )
    assert (
        "no-store" in page.headers["cache-control"]
        and http.get("/photos/auth").status_code == 200
    )
    client = str(policy.photo_review.browser_client_id)

    def auth(scope="knownfaces.photo.view", **kw):
        return {
            "Authorization": "Bearer " + invoke.token(scope, **({"azp": client} | kw))
        }

    good = auth()
    for endpoint in ("/v1/photo-review/" + sid, "/v1/photo-review/" + sid + "/preview"):
        assert http.get(endpoint).status_code == 401
        for claim in ("oid", "azp", "tid", "aud", "iss"):
            assert (
                http.get(endpoint, headers=auth(**{claim: str(uuid4())})).status_code
                == 401
            )
        assert http.get(endpoint, headers=auth("knownfaces.read")).status_code == 403
        assert (
            http.get(endpoint, headers=auth(azp=str(policy.connector_id))).status_code
            == 401
        )
        r = http.get(endpoint, headers=good)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        if endpoint.endswith("preview"):
            assert r.headers["content-type"] == "image/jpeg"
        else:
            assert r.json()["people"] == saved["people"]
    assert http.post("/mcp", headers=good, json={}).status_code == 401
    for blocked in (
        "/v1/people",
        "/v1/references",
        "/login",
        "/v1/samples/test/crop",
        "/static/index.html",
    ):
        assert http.get(blocked, headers=good).status_code == 404
    assert http.post("/v1/photo-review/" + sid, headers=good).status_code == 404
    revoked = policy.model_copy(
        update={
            "photo_review": policy.photo_review.model_copy(
                update={"revoked_snapshots": {UUID(sid)}}
            )
        }
    )
    endpoints = ["/v1/photo-review/" + sid + suffix for suffix in ("", "/preview")]
    with TestClient(
        build_remote(revoked, store, invoke.verifier), base_url=policy.resource[:-4]
    ) as restricted:
        for endpoint in endpoints:
            assert restricted.get(endpoint, headers=good).status_code == 404
    with store.connection(write=True) as db:
        db.execute("UPDATE ring_photos SET expires='2000' WHERE id=?", (sid,))
    for endpoint in endpoints:
        assert http.get(endpoint, headers=good).status_code == 404


def test_read_can_be_revoked_while_intake_remains_enabled(flow):
    _, _, _, path = flow
    policy = RemotePolicy.load(path).model_copy(update={"read_enabled": False})
    assert "knownfaces.read" not in policy.enabled_scopes
    assert "knownfaces.intake" in policy.enabled_scopes


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_browser_labels_pending_photo_without_recognition(flow, monkeypatch):
    from uuid import uuid4

    invoke, _, db, path = flow
    policy = RemotePolicy.load(path)
    monkeypatch.setattr(
        photo_store.PhotoStore,
        "analyze",
        lambda *args: pytest.fail("Unexpected recognition"),
    )
    saved = invoke("submit_photo", upload("back") | {"recognize": False})
    sid = saved["snapshotId"]
    url = "/v1/photo-review/" + sid
    client = str(policy.photo_review.browser_client_id)

    def auth(scope, **claims):
        return {
            "Authorization": "Bearer "
            + invoke.token(scope, **({"azp": client} | claims))
        }

    view = "knownfaces.photo.view"
    both = view + " knownfaces.label"
    edit = dict(
        imageRevision=saved["imageRevision"],
        revision=0,
        box=[30, 12, 100, 150],
        ownerLabel="Synthetic person",
    )

    def post(headers, body):
        return invoke.http.post(url + "/label", headers=headers, json=body)

    public_record = invoke.http.get(url, headers=auth(view)).json()
    assert public_record["people"] == [] and public_record["status"] == "pending"
    assert invoke.http.get(url, headers=auth(view)).json()["canLabel"] is False
    assert invoke.http.get(url, headers=auth(both)).json()["canLabel"] is True
    assert post({}, edit).status_code == 401
    assert post(auth(view), edit).status_code == 403
    assert post(auth("knownfaces.label"), edit).status_code == 403
    assert post(auth(both, oid=str(uuid4())), edit).status_code == 401
    assert post(auth(both, azp=str(policy.connector_id)), edit).status_code == 401
    assert (
        post(auth(both) | {"origin": "https://unrelated.invalid"}, edit).status_code
        == 403
    )
    assert post(auth(both), edit | {"imageRevision": "f" * 64}).status_code == 409
    assert post(auth(both), edit | {"box": [0, 0, 9999, 10]}).status_code == 422
    assert post(auth(both), edit | {"enroll": True}).status_code == 422
    assert invoke.http.get(url, headers=auth(view)).json()["people"] == []
    done = post(auth(both), edit)
    assert done.status_code == 200
    [person] = done.json()["people"]
    assert person["ownerLabel"] == edit["ownerLabel"] and person["faceId"] is None
    assert invoke("review_photo", {"snapshotId": sid}, "knownfaces.read")["people"] == [
        person
    ]
    assert post(auth(both), edit).status_code == 409
    with db.connection() as sql:
        for table in ("people", "samples", "ring_refs", "ring_sightings"):
            assert sql.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
        assert sql.execute("SELECT count(*) FROM ring_changes").fetchone()[0] == 1


@pytest.mark.parametrize("transport", ["browser", "mcp"])
@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_correct_two_matches_and_history(flow, transport, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    # The reference photo now retains its own authorized sighting. Query a window
    # containing only the group photo under correction.
    seed = invoke(
        "submit_photo",
        upload("two")
        | {"capturedAt": (datetime.now(UTC) - timedelta(hours=2)).isoformat()},
    )
    for item, name in zip(seed["people"], ["Fixture A", "Fixture B"]):
        common = dict(
            snapshotId=seed["snapshotId"],
            imageRevision=seed["imageRevision"],
            personObservationId=item["personObservationId"],
            ownerApproved=True,
        )
        invoke("label_person", dict(common, revision=0, ownerLabel=name))
        assert "error" not in invoke(
            "enroll_face", dict(common, revision=1, subjectOptedIn=True)
        )
    with store.connection() as db:
        ids = dict(db.execute("SELECT full_name,id FROM people"))
    candidate = ids["Fixture A"]
    monkeypatch.setattr(
        photo_store.PhotoStore,
        "matches",
        lambda self, db, faces: {i: (candidate, 0.97) for i in range(len(faces))},
    )
    saved = invoke("submit_photo", upload("two") | {"eventId": "target"})
    sid = saved["snapshotId"]
    url = "/v1/photo-review/" + sid
    a, b = saved["people"]
    view = "knownfaces.photo.view"

    def headers(scopes):
        return {
            "Authorization": "Bearer "
            + invoke.token(scopes, azp=str(policy.photo_review.browser_client_id))
        }

    def edit(payload, writable=True):
        if transport == "browser":
            return invoke.http.post(
                url + "/correct",
                json=payload,
                headers=headers(view + (" knownfaces.label" if writable else "")),
            )
        result = invoke(
            "correct_photo_observation",
            dict(payload, snapshotId=sid, ownerApproved=True),
            scope="knownfaces.label" if writable else "knownfaces.read",
        )
        return None if "error" in result else result

    def args(item, action, **extra):
        return dict(
            targetId=item["personObservationId"],
            revision=item["revision"],
            action=action,
            requestId=str(uuid4()),
            imageRevision=saved["imageRevision"],
            **extra,
        )

    def read():
        return invoke.http.get(url, headers=headers(view)).json()

    def supported():
        with store.connection() as db:
            return {
                r[0]
                for r in db.execute(
                    "SELECT person FROM ring_sightings WHERE snapshot=?", (sid,)
                )
            }

    def success(response):
        return response is not None and (
            transport == "mcp" or response.status_code == 200
        )

    reject = args(a, "reject", candidateId=candidate)
    denied = edit(reject, False)
    assert denied is None or denied.status_code == 403
    assert supported() == {candidate} and read()["people"] == saved["people"]
    assert success(edit(reject)) and success(edit(reject))
    assert read()["people"][0]["result"] == "no_match" and supported() == {candidate}
    assert not success(edit(reject | {"replacementName": "Conflict"}))
    dismissed = args(b, "dismiss")
    assert success(edit(dismissed))
    assert len(read()["people"]) == len(read()["faces"]) == 1 and not supported()
    now = datetime.now(UTC)

    def history(subject):
        return invoke(
            "visit_history",
            dict(
                subject=subject,
                start=(now - timedelta(hours=1)).isoformat(),
                end=(now + timedelta(hours=1)).isoformat(),
            ),
        )

    assert history(candidate)["interpretation"] == "no_observations_in_window"
    assert read()["status"] == "no_match"
    assert invoke("analyze_photo", {"snapshotId": sid})["people"] == read()["people"]
    assert not supported()
    alert = invoke(
        "prepare_photo_alert",
        dict(
            snapshotId=sid,
            personVisible=True,
            photoAvailableAt=datetime.now(UTC).isoformat(),
            eventReceivedAt=datetime.now(UTC).isoformat(),
        ),
    )
    assert alert["status"] == "no_match" and alert["people"] == read()["people"]
    assert success(edit(args(read()["people"][0], "undo")))
    assert supported() == {candidate}
    corrected = args(
        read()["people"][0],
        "reject",
        candidateId=candidate,
        replacementName="Fixture B",
    )
    rival = corrected | {"requestId": str(uuid4())}
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(success(x) for x in pool.map(edit, [corrected, rival])) == [
            False,
            True,
        ]
    assert supported() == {ids["Fixture B"]}
    assert history(ids["Fixture B"])["interpretation"] == "last_seen"
    assert history(candidate)["interpretation"] == "no_observations_in_window"
    assert read()["people"][0]["identity"] == {
        "personId": ids["Fixture B"],
        "name": "Fixture B",
    }
    restore = args(b, "undo") | {"revision": read()["dismissed"][0]["revision"]}
    assert success(edit(restore)) and supported() == {candidate, ids["Fixture B"]}
    assert invoke("review_photo", {"snapshotId": sid})["people"] == read()["people"]
    assert read()["people"][1]["personObservationId"] == b["personObservationId"]
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM ring_refs").fetchone()[0] == 2
        raw = db.execute(
            "SELECT face_results FROM ring_photos WHERE id=?", (sid,)
        ).fetchone()[0]
        assert candidate in raw and ids["Fixture B"] not in raw


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_unlinked_face_and_owner_pages(flow, monkeypatch):
    from uuid import uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda im: [[0, 0, 100, 160], [5, 5, 110, 170]]
    )
    saved = invoke("submit_photo", upload("face"))
    face = saved["faces"][0]
    assert face["personObservationId"] is None
    args = dict(
        snapshotId=saved["snapshotId"],
        imageRevision=saved["imageRevision"],
        ownerApproved=True,
        targetId=face["faceId"],
        action="dismiss",
        revision=0,
        requestId=str(uuid4()),
    )
    result = invoke("correct_photo_observation", args)
    assert not result["faces"] and result["people"] == saved["people"]
    result = invoke(
        "correct_photo_observation",
        args | dict(action="undo", revision=1, requestId=str(uuid4())),
    )
    assert result["faces"][0]["faceId"] == face["faceId"]
    assert (
        invoke(
            "label_person",
            dict(
                snapshotId=saved["snapshotId"],
                faceId=face["faceId"],
                ownerApproved=True,
                imageRevision=saved["imageRevision"],
                revision=2,
                ownerLabel="Fixture visitor",
            ),
        )["faces"][0]["result"]
        == "confirmed"
    )
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM people").fetchone()
    pages = "/v1/photo-review/pages/recent"
    auth = {
        "Authorization": "Bearer "
        + invoke.token(
            "knownfaces.photo.view", azp=str(policy.photo_review.browser_client_id)
        )
    }
    assert invoke.http.get(pages).status_code == 401
    for i in range(13):
        invoke(
            "submit_photo",
            upload("back") | dict(eventId="page-" + str(i), recognize=False),
        )
    first = invoke.http.get(pages, headers=auth).json()
    second = invoke.http.get(pages + "/" + first["next"], headers=auth).json()
    assert (
        len(first["items"]) == 12 and len(second["items"]) == 2 and not second["next"]
    )
    assert len({p["snapshotId"] for p in first["items"] + second["items"]}) == 14
    assert invoke.http.get(pages + "?all=1", headers=auth).status_code == 404


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_review_home_excludes_revoked_expired_and_foreign(flow):
    from uuid import UUID

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    ids = [
        invoke("submit_photo", upload(str(i)) | {"recognize": False})["snapshotId"]
        for i in range(4)
    ]
    with store.connection(write=True) as db:
        db.execute("UPDATE ring_photos SET expires='2000' WHERE id=?", (ids[1],))
        db.execute("UPDATE ring_photos SET owner='other' WHERE id=?", (ids[2],))
    policy = policy.model_copy(
        update={
            "photo_review": policy.photo_review.model_copy(
                update={"revoked_snapshots": frozenset([UUID(ids[3])])}
            )
        }
    )
    photos = photo_store.PhotoStore(store.path, store.vision, policy)
    for section in ("recent", "needs-review"):
        page = photos.recent(photo_store.owner_id(policy), section)
        assert [item["snapshotId"] for item in page["items"]] == [ids[0]]


def test_first_analysis_respects_an_existing_manual_dismissal(flow):
    from uuid import uuid4

    invoke, _, _, _ = flow
    saved = invoke("submit_photo", upload("face") | {"recognize": False})
    common = dict(
        snapshotId=saved["snapshotId"],
        imageRevision=saved["imageRevision"],
        ownerApproved=True,
    )
    item = invoke(
        "label_person",
        dict(common, box=[20, 25, 24, 32], revision=0, ownerLabel="Fixture"),
    )["people"][0]
    target = item["personObservationId"]
    invoke(
        "correct_photo_observation",
        dict(
            common,
            targetId=target,
            revision=item["revision"],
            action="dismiss",
            requestId=str(uuid4()),
        ),
    )
    analyzed = invoke("analyze_photo", {"snapshotId": saved["snapshotId"]})
    assert (
        not analyzed["people"]
        and not analyzed["faces"]
        and analyzed["dismissed"][0]["targetId"] == target
    )
    restored = invoke(
        "correct_photo_observation",
        dict(
            common,
            targetId=target,
            revision=analyzed["dismissed"][0]["revision"],
            action="undo",
            requestId=str(uuid4()),
        ),
    )
    assert len(restored["people"]) == len(restored["faces"]) == 1
    assert (
        restored["people"][0]["ownerLabel"] == "Fixture"
        and restored["people"][0]["personObservationId"] == target
    )


@pytest.mark.parametrize("analysis_status", ["pending", "failed"])
@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_review_queue_keeps_unfinished_photo_with_confirmed_region(
    flow, monkeypatch, analysis_status
):
    invoke, _, _, path = flow
    policy = RemotePolicy.load(path)
    saved = invoke("submit_photo", upload("manual") | {"recognize": False})
    sid = saved["snapshotId"]
    if analysis_status == "failed":

        def unavailable(*args, **options):
            raise RuntimeError("Fixture detector unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(Vision, "inspect", unavailable)
            assert invoke("analyze_photo", {"snapshotId": sid})["status"] == "failed"
    labeled = invoke(
        "label_person",
        dict(
            snapshotId=sid,
            imageRevision=saved["imageRevision"],
            revision=0,
            box=[10, 10, 40, 70],
            ownerLabel="Fixture Alice",
            ownerApproved=True,
        ),
    )
    assert labeled["status"] == analysis_status
    assert [p["result"] for p in labeled["people"]] == ["confirmed"]
    auth = {
        "Authorization": "Bearer "
        + invoke.token(
            "knownfaces.photo.view", azp=str(policy.photo_review.browser_client_id)
        )
    }

    def queued():
        return [
            p["snapshotId"]
            for p in invoke.http.get(
                "/v1/photo-review/pages/needs-review", headers=auth
            ).json()["items"]
        ]

    assert queued() == [sid]
    assert invoke("analyze_photo", {"snapshotId": sid})["status"] == "confirmed"
    assert queued() == []


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_group_candidate_rejection_preserves_owner_label_and_other_faces(
    flow, monkeypatch
):
    from uuid import uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    seed = invoke("submit_photo", upload("two"))
    for item, name in zip(
        seed["people"], ["Fixture Bob", "Fixture Alice"], strict=True
    ):
        selection = dict(
            snapshotId=seed["snapshotId"],
            imageRevision=seed["imageRevision"],
            personObservationId=item["personObservationId"],
            ownerApproved=True,
        )
        invoke("label_person", dict(selection, revision=0, ownerLabel=name))
        assert "error" not in invoke(
            "enroll_face", dict(selection, revision=1, subjectOptedIn=True)
        )
    with store.connection() as db:
        ids = dict(db.execute("SELECT full_name,id FROM people"))
    bob, alice = ids["Fixture Bob"], ids["Fixture Alice"]
    monkeypatch.setattr(
        photo_store.PhotoStore,
        "matches",
        lambda self, db, faces: {i: (bob, 0.97) for i in range(len(faces))},
    )
    group = invoke("submit_photo", upload("two") | {"eventId": "group"})
    sid = group["snapshotId"]
    first, other = group["people"]
    labeled = invoke(
        "label_person",
        dict(
            snapshotId=sid,
            imageRevision=group["imageRevision"],
            personObservationId=first["personObservationId"],
            revision=first["revision"],
            ownerApproved=True,
            ownerLabel="Fixture Alice",
        ),
    )
    target = labeled["people"][0]
    assert (
        target["identity"] == {"name": "Fixture Alice", "personId": alice}
        and target["modelMatch"]["personId"] == bob
    )
    edit = dict(
        targetId=first["personObservationId"],
        revision=target["revision"],
        imageRevision=group["imageRevision"],
        action="reject",
        candidateId=bob,
        requestId=str(uuid4()),
    )
    auth = {
        "Authorization": "Bearer "
        + invoke.token(
            "knownfaces.photo.view knownfaces.label",
            azp=str(policy.photo_review.browser_client_id),
        )
    }
    response = invoke.http.post(
        "/v1/photo-review/" + sid + "/correct", headers=auth, json=edit
    )
    assert response.status_code == 200
    replay = invoke(
        "correct_photo_observation", dict(edit, snapshotId=sid, ownerApproved=True)
    )
    for record in [
        response.json(),
        replay,
        invoke("analyze_photo", {"snapshotId": sid}),
    ]:
        kept, sibling = record["people"]
        assert (
            kept["ownerLabel"] == "Fixture Alice"
            and kept["identity"] == target["identity"]
        )
        assert kept["result"] == "confirmed" and kept["modelMatch"] is None
        assert sibling == other
        faces = {f["faceId"]: f for f in record["faces"]}
        assert faces[kept["faceId"]]["identity"] == target["identity"]
        assert faces[other["faceId"]] == next(
            f for f in group["faces"] if f["faceId"] == other["faceId"]
        )
    with store.connection() as db:
        assert {
            r[0]
            for r in db.execute(
                "SELECT person FROM ring_sightings WHERE snapshot=?", (sid,)
            )
        } == {bob, alice}


def test_first_analysis_reconciles_shifted_dismissal_only_with_its_face(flow):
    from uuid import uuid4

    invoke, _, store, _ = flow
    seed = invoke("submit_photo", upload("two"))
    names = ["Fixture A", "Fixture B"]
    for item, name in zip(seed["people"], names):
        common = dict(
            snapshotId=seed["snapshotId"],
            imageRevision=seed["imageRevision"],
            personObservationId=item["personObservationId"],
            ownerApproved=True,
        )
        invoke("label_person", dict(common, revision=0, ownerLabel=name))
        assert "error" not in invoke(
            "enroll_face", dict(common, revision=1, subjectOptedIn=True)
        )

    saved = invoke(
        "submit_photo", upload("two") | dict(eventId="shifted-group", recognize=False)
    )
    sid = saved["snapshotId"]
    common = dict(
        snapshotId=sid, imageRevision=saved["imageRevision"], ownerApproved=True
    )
    first = invoke(
        "label_person",
        dict(common, box=[18, 24, 24, 32], revision=0, ownerLabel=names[0]),
    )["people"][0]
    target = first["personObservationId"]
    neighbor = invoke(
        "label_person",
        dict(common, box=[170, 25, 24, 32], revision=0, ownerLabel=names[1]),
    )["people"][1]
    correction = dict(
        common,
        targetId=target,
        action="dismiss",
        revision=first["revision"],
        requestId=str(uuid4()),
    )
    before = invoke("correct_photo_observation", correction)
    with store.connection() as db:
        ids = dict(db.execute("SELECT full_name,id FROM people"))

    def sightings():
        with store.connection() as db:
            return {
                r[0]
                for r in db.execute(
                    "SELECT person FROM ring_sightings WHERE snapshot=?", (sid,)
                )
            }

    assert before["people"] == [neighbor] and sightings() == {ids[names[1]]}
    analyzed = invoke("analyze_photo", {"snapshotId": sid})
    (hidden,) = analyzed["dismissed"]
    (other,) = analyzed["people"]
    (face,) = analyzed["faces"]
    assert hidden["targetId"] == target and hidden["revision"] > first["revision"]
    assert (
        other["personObservationId"]
        == face["personObservationId"]
        == neighbor["personObservationId"]
    )
    assert other["identity"] == neighbor["identity"] and sightings() == {ids[names[1]]}
    assert (
        invoke("correct_photo_observation", correction) == analyzed
    )  # retry after analysis
    restored = invoke(
        "correct_photo_observation",
        dict(
            common,
            targetId=target,
            action="undo",
            revision=hidden["revision"],
            requestId=str(uuid4()),
        ),
    )
    people = {p["personObservationId"]: p for p in restored["people"]}
    faces = {f["personObservationId"]: f for f in restored["faces"]}
    assert not restored["dismissed"] and set(people) == set(faces) == {
        target,
        neighbor["personObservationId"],
    }
    assert (
        people[neighbor["personObservationId"]] == other
        and faces[neighbor["personObservationId"]] == face
    )
    assert people[target]["ownerLabel"] == names[0] and faces[target]["box"] == [
        20,
        25,
        24,
        32,
    ]
    assert people[target]["canUndo"] and sightings() == set(ids.values())
    unlabeled = invoke(
        "correct_photo_observation",
        dict(
            common,
            targetId=target,
            action="undo",
            revision=people[target]["revision"],
            requestId=str(uuid4()),
        ),
    )
    assert (
        next(p for p in unlabeled["people"] if p["personObservationId"] == target)[
            "ownerLabel"
        ]
        is None
    )


@pytest.mark.parametrize(
    "manual,detected",
    [
        ([[20, 20, 50, 100]], [[21, 20, 50, 100], [34, 20, 50, 100]]),
        ([[20, 20, 50, 100], [34, 20, 50, 100]], [[21, 20, 50, 100]]),
    ],
)
def test_first_analysis_keeps_ambiguous_detections_reviewable(
    flow, monkeypatch, manual, detected
):
    from uuid import uuid4

    invoke, _, _, _ = flow
    monkeypatch.setattr(photo_store, "body_boxes", lambda _: detected)
    saved = invoke("submit_photo", upload("back") | {"recognize": False})
    common = dict(
        snapshotId=saved["snapshotId"],
        imageRevision=saved["imageRevision"],
        ownerApproved=True,
    )
    for box in manual:
        review = invoke(
            "label_person", dict(common, box=box, revision=0, ownerLabel="Fixture")
        )
    item = review["people"][0]
    invoke(
        "correct_photo_observation",
        dict(
            common,
            targetId=item["personObservationId"],
            action="dismiss",
            revision=item["revision"],
            requestId=str(uuid4()),
        ),
    )
    analyzed = invoke("analyze_photo", {"snapshotId": saved["snapshotId"]})
    assert [h["targetId"] for h in analyzed["dismissed"]] == [
        item["personObservationId"]
    ]
    new = [p for p in analyzed["people"] if p["source"] == "body"]
    assert [p["box"] for p in new] == detected and analyzed["needsReview"]
    assert all(p["ownerLabel"] is None and not p["canUndo"] for p in new)


@pytest.mark.parametrize("section", ["recent", "needs-review"])
@pytest.mark.parametrize("removed", ["expired", "revoked"])
@pytest.mark.parametrize("uuid_paths", [False, True], ids=["signed-path", "uuid-path"])
@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_review_cursor_survives_withdrawn_anchor(flow, section, removed, uuid_paths):
    from uuid import UUID, uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    actor = photo_store.owner_id(policy)
    photos = photo_store.PhotoStore(store.path, store.vision, policy)
    data = photo("white")
    now = datetime.now(UTC) - timedelta(minutes=2)
    # Timestamp ties span the page boundary. The final group is strictly older.
    positions = []
    for i in range(32):
        at = (now - timedelta(minutes=i // 20)).isoformat(timespec="microseconds")
        receipt = photos.save(actor, "fixture", str(i), data, at)
        positions.append((at, receipt["snapshotId"]))
    ordered = [sid for at, sid in sorted(positions, reverse=True)]
    anchor, expired, revoked, foreign, finished = ordered[11:16]
    headers = {
        "Authorization": "Bearer "
        + invoke.token(
            "knownfaces.photo.view", azp=str(policy.photo_review.browser_client_id)
        )
    }
    url = "/v1/photo-review/pages/" + section
    if not uuid_paths:
        headers["x-knownfaces-cursor-format"] = "v1"
    first = invoke.http.get(url, headers=headers).json()
    assert [i["snapshotId"] for i in first["items"]] == ordered[:12]
    cursor = first["next"]
    assert cursor != anchor
    if uuid_paths:
        assert str(UUID(cursor)) == cursor
    else:
        assert cursor.startswith("v1_")
    photos.save(
        actor, "fixture", "later", data, (now + timedelta(minutes=1)).isoformat()
    )
    with store.connection(write=True) as db:
        db.execute("UPDATE ring_photos SET expires='2000' WHERE id=?", (expired,))
        if removed == "expired":
            db.execute("UPDATE ring_photos SET expires='2000' WHERE id=?", (anchor,))
        db.execute("UPDATE ring_photos SET owner='other' WHERE id=?", (foreign,))
        db.execute(
            "UPDATE ring_photos SET status='no_person_detected' WHERE id=?", (finished,)
        )
    excluded = {expired, revoked, foreign}
    if section == "needs-review":
        excluded.add(finished)
    revoked_ids = {UUID(revoked)}
    if removed == "revoked":
        revoked_ids.add(UUID(anchor))
    policy = policy.model_copy(
        update={
            "photo_review": policy.photo_review.model_copy(
                update={"revoked_snapshots": revoked_ids}
            )
        }
    )
    with TestClient(
        build_remote(policy, store, invoke.verifier), base_url=policy.resource[:-4]
    ) as http:
        other = "recent" if section == "needs-review" else "needs-review"
        assert (
            http.get(
                "/v1/photo-review/pages/" + other + "/" + cursor, headers=headers
            ).status_code
            == 422
        )
        tampered = cursor[:-1] + ("a" if cursor[-1] != "a" else "b")
        assert http.get(url + "/" + tampered, headers=headers).status_code == 422
        assert http.get(url + "/bogus", headers=headers).status_code == 404
        assert http.get(url + "/" + cursor).status_code == 401
        seen = [i["snapshotId"] for i in first["items"]]
        for _ in range(2):
            page = http.get(url + "/" + cursor, headers=headers).json()
            seen.extend(i["snapshotId"] for i in page["items"])
            cursor = page["next"]
        assert cursor is None and seen == [
            sid for sid in ordered if sid not in excluded
        ]
        assert len(seen) == len(set(seen))
    other_policy = policy.model_copy(update={"authorized_user_oid": uuid4()})
    other_store = photo_store.PhotoStore(store.path, store.vision, other_policy)
    with pytest.raises(ValueError, match="Invalid review cursor"):
        other_store.recent(photo_store.owner_id(other_policy), section, first["next"])

    if uuid_paths:
        # A client can carry its old handle across a gateway upgrade, but not
        # past expiry, and a raw snapshot UUID never substitutes for a handle.
        headers["x-knownfaces-cursor-format"] = "v1"
        resumed = invoke.http.get(url + "/" + first["next"], headers=headers)
        assert resumed.status_code == 200 and resumed.json()["next"].startswith("v1_")
        with store.connection(write=True) as db:
            db.execute(
                "UPDATE photo_page_handles SET expires='2000' WHERE handle=?",
                (first["next"],),
            )
        for invalid in [first["next"], ordered[0]]:
            assert (
                invoke.http.get(url + "/" + invalid, headers=headers).status_code == 422
            )


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_saved_reference_lifecycle_across_browser_and_mcp(flow):
    """A distinct green-only image probes the selected second face in a two-person photo."""
    from uuid import uuid4
    from concurrent.futures import ThreadPoolExecutor

    invoke, _, store, path = flow
    source = invoke("submit_photo", upload("two"))
    probe = invoke(
        "submit_photo",
        upload("other-event")
        | {"imageBase64": base64.b64encode(photo((15, 245, 26))).decode()},
    )
    sid = source["snapshotId"]
    selected = source["people"][1]
    face = selected["faceId"]
    other = source["people"][0]
    policy = RemotePolicy.load(path)
    root = "/v1/photo-review/" + sid
    view, enroll, tag = "knownfaces.photo.view", "knownfaces.enroll", "knownfaces.label"

    def post(payload, scopes):
        return invoke.http.post(
            root + "/reference",
            json=payload,
            headers={
                "Authorization": "Bearer "
                + invoke.token(scopes, azp=str(policy.photo_review.browser_client_id))
            },
        )

    def compare():
        return invoke("analyze_photo", {"snapshotId": probe["snapshotId"]})["faces"][0]

    def counts():
        with store.connection() as db:
            return tuple(
                db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for table in ("ring_refs", "samples", "photo_reference_consent")
            )

    def originals():
        with store.connection() as db:
            return {
                r[0]: bytes(r[1])
                for r in db.execute("SELECT id,original FROM ring_photos")
            }

    saved_bytes = originals()
    assert len(set(saved_bytes.values())) == 2
    base = dict(
        imageRevision=source["imageRevision"],
        faceId=face,
        revision=0,
        ownerApproved=True,
        subjectOptedIn=True,
        referenceAction="add",
        requestId=str(uuid4()),
    )
    assert post(base, view + " " + enroll).status_code == 422  # no confirmed tag
    assert (
        post(
            base | {"faceId": selected["personObservationId"]}, view + " " + enroll
        ).status_code
        == 404
    )
    label_args = dict(
        snapshotId=sid,
        imageRevision=source["imageRevision"],
        revision=0,
        ownerLabel="Fixture Pat",
        ownerApproved=True,
        personObservationId=selected["personObservationId"],
    )
    tagged = invoke("label_person", label_args)
    assert (
        tagged["people"][1]["reference"] is None
        and compare()["modelResult"] == "no_match"
    )
    assert counts() == (0, 0, 0)
    add = base | dict(revision=tagged["people"][1]["revision"])
    for scopes, changes, denied in [
        (view, {}, 403),
        (view + " " + tag, {}, 403),
        (view + " " + enroll, {"ownerLabel": "Another name"}, 403),
        (view + " " + enroll, {"subjectOptedIn": False}, 422),
        (view + " " + enroll, {"ownerApproved": False}, 422),
        (view + " " + enroll, {"revision": 0}, 409),
    ]:
        assert post(add | changes, scopes).status_code == denied
    assert counts() == (0, 0, 0)
    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(lambda _: post(add, view + " " + enroll), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    record = results[0].json()
    reference = record["people"][1]["reference"]
    assert reference["name"] == "Fixture Pat"
    profile = next(
        p
        for p in invoke("review_photo", {"snapshotId": sid})["identityChoices"]
        if p["personId"] == reference["personId"]
    )
    assert (
        profile["partialConsent"]
        and not profile["matchingConsent"]
        and profile["consentRevision"] == 0
    )
    assert record["people"][0] == other and counts() == (1, 1, 1)
    assert compare()["modelMatch"]["personId"] == reference["personId"]
    # Correcting a tag cannot silently transfer an enrolled sample.
    assert (
        post(
            add
            | dict(
                ownerLabel="Fixture Sam",
                requestId=str(uuid4()),
                revision=record["people"][1]["revision"],
            ),
            " ".join([view, enroll, tag]),
        ).status_code
        == 409
    )
    assert counts() == (1, 1, 1)
    # A genuine model match on the other photo is still not a confirmed tag.
    model_face = compare()
    assert "error" in invoke(
        "enroll_face",
        dict(
            snapshotId=probe["snapshotId"],
            imageRevision=probe["imageRevision"],
            faceId=model_face["faceId"],
            revision=model_face["revision"],
            subjectOptedIn=True,
            ownerApproved=True,
        ),
    )
    remove = dict(
        snapshotId=sid,
        imageRevision=add["imageRevision"],
        faceId=face,
        revision=record["people"][1]["revision"],
        requestId=str(uuid4()),
        ownerApproved=True,
    )
    assert "error" in invoke("remove_face_reference", remove, tag)
    removed = invoke("remove_face_reference", remove, enroll)
    assert (
        removed["people"][1]["reference"] is None
        and removed["people"][1]["ownerLabel"] == "Fixture Pat"
    )
    assert removed["people"][0] == other and compare()["modelResult"] == "no_match"
    assert invoke("remove_face_reference", remove, enroll) == removed
    assert (
        post(add, view + " " + enroll).json()["people"] == removed["people"]
    )  # late retry cannot resurrect
    assert counts() == (0, 0, 0) and originals() == saved_bytes
    with store.connection() as db:
        audit = db.execute(
            "SELECT operation,owner_approved,subject_opted_in FROM ring_changes WHERE snapshot=? ORDER BY rowid",
            (sid,),
        )
        assert [tuple(r) for r in audit] == [
            ("label", 1, 0),
            ("enroll", 1, 1),
            ("remove_reference", 1, 0),
        ]

    # An explicit new approval after removal reuses the same library identity.
    fresh = add | dict(
        revision=removed["people"][1]["revision"], requestId=str(uuid4())
    )
    assert (
        post(fresh, view + " " + enroll).json()["people"][1]["reference"] == reference
    )


def test_combined_saved_reference_requires_both_grants_and_exact_face(
    flow, monkeypatch
):
    from uuid import uuid4

    invoke, _, store, _ = flow
    # Both overlapping bodies contain the face. Only selecting the face itself can enroll it.
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda im: [[0, 0, 95, 120], [5, 5, 100, 140]]
    )
    source = invoke("submit_photo", upload("face"))
    sid = source["snapshotId"]
    f = source["faces"][0]
    assert not f["personObservationId"] and all(
        not p["faceId"] for p in source["people"]
    )
    args = dict(
        snapshotId=sid,
        imageRevision=source["imageRevision"],
        faceId=f["faceId"],
        revision=0,
        ownerLabel="Fixture Riley",
        ownerApproved=True,
        subjectOptedIn=True,
        requestId=str(uuid4()),
    )
    for scope in ("knownfaces.enroll", "knownfaces.label"):
        assert "error" in invoke("enroll_face", args, scope)
    for p in source["people"]:
        body = args.copy()
        del body["faceId"]
        assert "error" in invoke(
            "enroll_face", body | {"personObservationId": p["personObservationId"]}
        )
    record = invoke("enroll_face", args)
    assert (
        record["people"] == source["people"]
        and record["faces"][0]["ownerLabel"] == "Fixture Riley"
    )
    ref = record["faces"][0]["reference"]
    assert invoke("enroll_face", args) == record
    assert "error" in invoke("enroll_face", args | {"ownerLabel": "Someone else"})
    second = invoke("submit_photo", upload("two"))
    other = second["faces"][0]
    assert other["modelMatch"]["personId"] == ref["personId"]
    again = invoke(
        "enroll_face",
        args
        | dict(
            snapshotId=second["snapshotId"],
            imageRevision=second["imageRevision"],
            faceId=other["faceId"],
            revision=other["revision"],
            requestId=str(uuid4()),
        ),
    )
    assert again["faces"][0]["reference"] == ref
    invoke(
        "remove_face_reference",
        dict(
            snapshotId=sid,
            imageRevision=source["imageRevision"],
            faceId=f["faceId"],
            revision=record["faces"][0]["revision"],
            requestId=str(uuid4()),
            ownerApproved=True,
        ),
    )
    with store.connection() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM ring_refs WHERE person=?", (ref["personId"],)
            ).fetchone()[0]
            == 1
        )


def test_reference_ambiguity_and_failed_combined_save_are_atomic(flow):
    from uuid import uuid4

    invoke, _, store, policy_file = flow
    owner = photo_store.owner_id(RemotePolicy.load(policy_file))
    saved = invoke("submit_photo", upload("face"))
    selected = saved["faces"][0]
    args = dict(
        snapshotId=saved["snapshotId"],
        imageRevision=saved["imageRevision"],
        faceId=selected["faceId"],
        revision=selected["revision"],
        ownerLabel="Fixture duplicate",
        ownerApproved=True,
        subjectOptedIn=True,
        requestId=str(uuid4()),
    )
    with store.connection(write=True) as db:
        for _ in range(2):
            pid = str(uuid4())
            db.execute("INSERT INTO people VALUES(?,?)", (pid, args["ownerLabel"]))
            db.execute("INSERT INTO photo_reference_people VALUES(?,?)", (pid, owner))
    assert "error" in invoke("enroll_face", args)
    with store.connection(write=True) as db:
        db.execute(
            "CREATE TRIGGER fail_tag BEFORE INSERT ON photo_edits BEGIN SELECT RAISE(ABORT,'synthetic failure'); END"
        )
    assert "error" in invoke("enroll_face", args | dict(ownerLabel="Fixture unique"))
    unchanged = invoke("review_photo", {"snapshotId": saved["snapshotId"]})
    assert (
        unchanged["people"] == saved["people"] and unchanged["faces"] == saved["faces"]
    )
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM people").fetchone()[0] == 2
        for table in (
            "ring_refs",
            "samples",
            "photo_reference_consent",
            "photo_reference_requests",
            "ring_changes",
        ):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_browser_reference_grant_policy_owner_and_snapshot(flow):
    from uuid import UUID, uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    saved = invoke("submit_photo", upload("face"))
    sid = saved["snapshotId"]
    url = "/v1/photo-review/" + sid + "/reference"
    edit = dict(
        imageRevision=saved["imageRevision"],
        faceId=saved["faces"][0]["faceId"],
        revision=0,
        referenceAction="add",
        ownerLabel="Fixture",
        ownerApproved=True,
        subjectOptedIn=True,
        requestId=str(uuid4()),
    )

    def auth(**claims):
        return {
            "Authorization": "Bearer "
            + invoke.token(
                "knownfaces.photo.view knownfaces.label knownfaces.enroll",
                **({"azp": str(policy.photo_review.browser_client_id)} | claims),
            )
        }

    for headers, status in [
        ({}, 401),
        (auth(oid=str(uuid4())), 401),
        (auth(azp=str(policy.connector_id)), 401),
        (auth() | {"Origin": "https://foreign.invalid"}, 403),
    ]:
        assert invoke.http.post(url, headers=headers, json=edit).status_code == status
    for change, expected in [
        ({"permissions": {"label"}}, 403),
        ({"revoked_snapshots": {UUID(sid)}}, 404),
    ]:
        altered = policy.model_copy(
            update={"photo_review": policy.photo_review.model_copy(update=change)}
        )
        with TestClient(
            build_remote(altered, store, invoke.verifier), base_url=policy.resource[:-4]
        ) as client:
            assert client.post(url, headers=auth(), json=edit).status_code == expected
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM ring_refs").fetchone()[0] == 0


def test_single_tag_matches_body_only_on_an_independent_event(flow, monkeypatch):
    from uuid import uuid4
    from knownfaces import body_matching, manage
    import sys

    invoke, _, store, path = flow
    monkeypatch.setenv("KF_REMOTE_POLICY", str(path))
    monkeypatch.setenv("KF_DATA", str(store.path.parent))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "manage",
            "matching-consent",
            "--name",
            "Example participant",
            "--enable",
            "face",
            "body",
            "--subject-opted-in",
            "--owner-approved",
        ],
    )
    manage.main()
    vec = np.zeros(4096, np.float32)
    vec[0] = 1
    monkeypatch.setattr(
        body_matching, "extract", lambda image, box, others: (vec, None)
    )
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda img: [[0, 0, 90, 190], [140, 0, 90, 190]]
    )
    photo1 = invoke("submit_photo", upload("two"))
    args = dict(
        snapshotId=photo1["snapshotId"],
        imageRevision=photo1["imageRevision"],
        revision=0,
        ownerApproved=True,
        personObservationId=photo1["people"][1]["personObservationId"],
        ownerLabel="Example participant",
        requestId=str(uuid4()),
    )
    answer = invoke("label_person", args)
    selected = answer["people"][1]
    assert selected["tagOutcome"]["samples"] == "Face and body"
    assert answer["people"][0] == photo1["people"][0]
    assert invoke("label_person", args)["people"] == answer["people"]
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM person_body_samples").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM ring_refs").fetchone()[0] == 1
    monkeypatch.setattr(photo_store, "body_boxes", lambda img: [[5, 5, 90, 190]])
    probe = invoke("submit_photo", upload("back"))
    assert probe["status"] == "possible_body"
    obs = probe["people"][0]
    assert obs["faceId"] is None and obs["identity"]["name"] == "Example participant"
    with store.connection() as db:
        assert not db.execute(
            "SELECT 1 FROM ring_sightings WHERE snapshot=?", (probe["snapshotId"],)
        ).fetchone()
    rejected = invoke(
        "correct_photo_observation",
        dict(
            snapshotId=probe["snapshotId"],
            imageRevision=probe["imageRevision"],
            targetId=obs["personObservationId"],
            revision=obs["revision"],
            candidateId=obs["identity"]["personId"],
            action="reject",
            ownerApproved=True,
            requestId=str(uuid4()),
        ),
    )
    assert rejected["people"][0]["identity"] is None
    changed = invoke(
        "label_person",
        args
        | dict(
            ownerLabel="Other fixture",
            revision=selected["revision"],
            requestId=str(uuid4()),
        ),
    )
    assert changed["people"][1]["tagOutcome"]["samples"] == "Tag only"
    assert changed["people"][0] == photo1["people"][0]
    assert (
        invoke("analyze_photo", {"snapshotId": probe["snapshotId"]})["people"][0][
            "modelMatch"
        ]
        is None
    )
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM person_body_samples").fetchone()
        assert not db.execute("SELECT 1 FROM ring_refs").fetchone()


def test_independent_reference_history_and_full_withdrawal(flow, monkeypatch):
    from uuid import uuid4

    invoke, _, store, _ = flow
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda im: [[0, 0, 100, 160], [5, 5, 110, 170]]
    )
    record = invoke("submit_photo", upload("face"))
    face = record["faces"][0]
    assert face["personObservationId"] is None
    args = dict(
        snapshotId=record["snapshotId"],
        imageRevision=record["imageRevision"],
        faceId=face["faceId"],
        revision=0,
        ownerApproved=True,
    )
    tagged = invoke("label_person", args | dict(ownerLabel="Example name"))
    added = invoke(
        "enroll_face",
        args | dict(revision=tagged["faces"][0]["revision"], subjectOptedIn=True),
    )
    enrolled = added["faces"][0]
    pid = enrolled["reference"]["personId"]
    assert maintain(store.path, forget=pid)["ring_snapshots"] == 1
    removed = invoke(
        "remove_face_reference",
        args | dict(revision=enrolled["revision"], requestId=str(uuid4())),
    )
    assert removed["faces"][0]["ownerLabel"] == "Example name"
    lo = datetime.now(UTC) - timedelta(days=1)
    hi = datetime.now(UTC) + timedelta(hours=1)
    assert store.history(pid, lo.isoformat(), hi.isoformat(), 10)
    with store.connection() as db:
        assert (
            db.execute(
                "SELECT person FROM ring_sightings WHERE snapshot=?",
                (record["snapshotId"],),
            ).fetchone()[0]
            == pid
        )
        assert not db.execute("SELECT 1 FROM ring_refs").fetchone()
    assert maintain(store.path, forget=pid, apply=True)["ring_snapshots"] == 1
    assert "error" in invoke("review_photo", {"snapshotId": record["snapshotId"]})


def test_weak_and_ambiguous_body_evidence():
    from knownfaces.body_matching import candidate

    vec = np.array([1.0, 0.0], np.float32)

    def gallery(person, score):
        return (
            person,
            person,
            np.array([score, (1 - score**2) ** 0.5], np.float32).tobytes(),
            "snapshot",
            person,
        )

    assert candidate(vec, [gallery("a", 0.7)]) is None
    assert candidate(vec, [gallery("a", 0.97), gallery("b", 0.95)]) is None
    assert candidate(vec, [gallery("a", 0.97), gallery("b", 0.8)])[0]["personId"] == "a"


def test_body_only_save_resize_and_label_only_without_consent(flow, monkeypatch):
    from uuid import uuid4
    from knownfaces import body_matching, manage
    import sys

    invoke, _, store, path = flow
    monkeypatch.setenv("KF_REMOTE_POLICY", str(path))
    monkeypatch.setenv("KF_DATA", str(store.path.parent))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "manage",
            "matching-consent",
            "--name",
            "Example body",
            "--enable",
            "body",
            "--subject-opted-in",
            "--owner-approved",
        ],
    )
    manage.main()
    vec = np.zeros(4096, np.float32)
    vec[1] = 1
    monkeypatch.setattr(
        body_matching, "extract", lambda image, box, others: (vec, None)
    )
    record = invoke("submit_photo", upload("back"))
    p = record["people"][0]
    args = dict(
        snapshotId=record["snapshotId"],
        imageRevision=record["imageRevision"],
        revision=p["revision"],
        personObservationId=p["personObservationId"],
        ownerLabel="Example body",
        ownerApproved=True,
        requestId=str(uuid4()),
        box=[2, 6, 95, 180],
    )
    result = invoke("label_person", args)
    assert result["people"][0]["tagOutcome"]["samples"] == "Body only"
    assert result["people"][0]["box"] == args["box"]
    assert result["people"][0]["faceId"] is None
    assert len(invoke("label_person", args)["people"]) == 1
    monkeypatch.setattr(
        body_matching,
        "extract",
        lambda image, box, others: (None, "Insufficient light or contrast"),
    )
    changed = invoke(
        "label_person",
        args | dict(revision=result["people"][0]["revision"], requestId=str(uuid4())),
    )
    outcome = changed["people"][0]["tagOutcome"]
    assert (
        outcome["samples"] == "Tag only"
        and "Insufficient light or contrast" in outcome["reasons"]
    )


def test_single_save_regions_consent_and_retry(flow, monkeypatch):
    from uuid import uuid4

    invoke, _, store, _ = flow
    saved = invoke("submit_photo", upload("face") | {"recognize": False})
    edit = dict(
        snapshotId=saved["snapshotId"],
        imageRevision=saved["imageRevision"],
        revision=0,
        ownerApproved=True,
        ownerLabel="Synthetic participant",
        requestId=str(uuid4()),
        box=[0, 0, 118, 190],
        faceBox=[8, 10, 66, 82],
        matchingConsent=True,
        consentRevision=0,
    )
    assert "error" in invoke("label_person", edit | {"faceBox": [200, 10, 66, 82]})
    record = invoke("label_person", edit)
    item = record["people"][0]
    assert item["faceBox"] == edit["faceBox"] and item["faceId"]
    assert record["faces"][0]["box"] == [28, 35, 24, 32]
    assert item["tagOutcome"]["samples"] in ("Face only", "Face and body")
    assert invoke("label_person", edit)["people"] == record["people"]
    # Correct both regions together, even when the earlier face lies outside the new body.
    later = edit | dict(
        personObservationId=item["personObservationId"],
        box=[140, 0, 118, 190],
        faceBox=[146, 8, 66, 82],
        revision=item["revision"],
        requestId=str(uuid4()),
    )
    del later["matchingConsent"], later["consentRevision"]
    updated = invoke("label_person", later)
    assert len(updated["faces"]) == 1 and updated["faces"][0]["box"] == [
        166,
        33,
        24,
        32,
    ]
    assert updated["people"][0]["personObservationId"] == item["personObservationId"]
    # An unusable crop can still be accurately marked and named.
    tiny = later | dict(
        faceBox=[146, 8, 5, 6],
        revision=updated["people"][0]["revision"],
        requestId=str(uuid4()),
    )
    poor = invoke("label_person", tiny)["people"][0]
    assert (
        poor["faceBox"] == tiny["faceBox"]
        and poor["faceId"] is None
        and poor["ownerLabel"] == edit["ownerLabel"]
    )

    def failed_crop(self, data, **options):
        raise ValueError("Unusable synthetic crop")

    monkeypatch.setattr(Vision, "inspect", failed_crop)
    failed = invoke(
        "label_person",
        later | {"revision": poor["revision"], "requestId": str(uuid4())},
    )["people"][0]
    assert failed["ownerLabel"] == edit["ownerLabel"] and failed["faceId"] is None
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM ring_refs").fetchone()[0] == 0
        assert (
            db.execute("SELECT count(*) FROM matching_consent_events").fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_queue_disposition_auth_revision_and_replay(flow):
    from uuid import uuid4

    invoke, _, _, path = flow
    policy = RemotePolicy.load(path)
    photo = invoke("submit_photo", upload("empty") | {"recognize": False})
    url = "/v1/photo-review/" + photo["snapshotId"] + "/correct"
    payload = dict(
        disposition="bad",
        revision=0,
        imageRevision=photo["imageRevision"],
        requestId=str(uuid4()),
    )

    def post(write, data):
        scopes = "knownfaces.photo.view" + (" knownfaces.label" if write else "")
        token = invoke.token(scopes, azp=str(policy.photo_review.browser_client_id))
        return invoke.http.post(
            url, json=data, headers={"Authorization": "Bearer " + token}
        )

    assert post(False, payload).status_code == 403
    assert post(True, payload).json()["needsReview"] is False
    assert post(True, payload).json()["queueRevision"] == 1
    assert post(True, payload | {"disposition": "restore"}).status_code == 409
    assert post(True, payload | {"requestId": str(uuid4())}).status_code == 409
    restored = post(
        True,
        payload | {"requestId": str(uuid4()), "revision": 1, "disposition": "restore"},
    )
    assert restored.json()["needsReview"] and restored.json()["queueRevision"] == 2


def test_mcp_queue_write_requires_owner_grant_and_current_revisions(flow):
    from uuid import uuid4

    invoke, _, _, _ = flow
    photo = invoke("submit_photo", upload("empty") | {"recognize": False})
    target = {"snapshotId": photo["snapshotId"]}
    before = invoke("review_photo", target)
    edit = dict(
        **target,
        disposition="bad",
        imageRevision=before["imageRevision"],
        queueRevision=before["queueRevision"],
        requestId=str(uuid4()),
    )
    tool = "set_photo_review_disposition"
    assert "error" in invoke(tool, edit, "knownfaces.read")
    other = invoke.token("knownfaces.label", oid=str(uuid4()))
    assert call(invoke.http, other, tool, edit).status_code == 401
    assert "error" in invoke(tool, edit | {"disposition": "empty"})
    assert "Photo changed" in invoke(tool, edit | {"imageRevision": "0" * 64})["error"]
    assert invoke("review_photo", target) == before
    saved = invoke(tool, edit)
    assert saved["disposition"] == "bad"
    assert (
        "Request ID already used"
        in invoke(tool, edit | {"disposition": "restore"})["error"]
    )
    stale = edit | {"disposition": "restore", "requestId": str(uuid4())}
    assert "Refresh" in invoke(tool, stale)["error"]
    current = invoke("review_photo", target)
    assert (
        current["queueRevision"] == saved["queueRevision"]
        and not current["needsReview"]
    )
    restored = invoke(tool, stale | {"queueRevision": current["queueRevision"]})
    assert restored["needsReview"]
    assert invoke(tool, edit) == restored  # A delayed retry must not hide it again.


def test_owner_resolves_independent_face_with_exact_region(flow, monkeypatch):
    from uuid import uuid4

    invoke, _, _, _ = flow
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda image: [[0, 0, 120, 200], [10, 0, 120, 200]]
    )
    saved = invoke("submit_photo", upload("face"))
    face = saved["faces"][0]
    assert not face["personObservationId"]
    left, right = saved["people"]
    edit = dict(
        snapshotId=saved["snapshotId"],
        imageRevision=saved["imageRevision"],
        personObservationId=left["personObservationId"],
        revision=left["revision"],
        ownerLabel="Fixture left",
        ownerApproved=True,
        requestId=str(uuid4()),
        faceBox=face["box"],
    )
    assert "error" in invoke("label_person", edit | {"faceBox": [1, 1, 100, 110]})
    linked = invoke("label_person", edit)
    assert linked["people"][0]["faceId"] == face["faceId"]
    assert linked["faces"][0]["personObservationId"] == left["personObservationId"]
    assert linked["faces"][0]["ownerLabel"] == "Fixture left"
    assert linked["people"][1] == right


def test_renewed_consent_refreshes_a_running_gallery_cache(flow):
    from uuid import uuid4
    from knownfaces.store import Store

    _, _, remote, path = flow
    actor = photo_store.owner_id(RemotePolicy.load(path))
    gallery = Store(remote.path, Vision())
    pid = str(uuid4())
    face = Vision().inspect(photo((255, 0, 0)))[1][0]
    with gallery.connection(write=True) as db:
        db.execute("INSERT INTO people VALUES(?,?)", (pid, "Fixture cache"))
        gallery.add_sample(db, pid, None, face, 2)

    def lookup():
        with gallery.connection() as db:
            return gallery.matches(db, [face])

    assert lookup()[0][0] == pid
    for allowed in (False, True):
        with gallery.connection(write=True) as db:
            photo_store.set_matching_consent(db, actor, pid, allowed, allowed)
        if allowed:
            assert lookup()[0][0] == pid
        else:
            assert not lookup()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
@pytest.mark.parametrize("stale_client", ["browser", "mcp"])
def test_withdrawal_blocks_stale_consent_across_photos(flow, stale_client):
    from uuid import uuid4

    invoke, _, store, path = flow
    policy = RemotePolicy.load(path)
    token = invoke.token(
        "knownfaces.photo.view knownfaces.label knownfaces.enroll",
        azp=str(policy.photo_review.browser_client_id),
    )

    def label(client, snap, edit):
        if client == "browser":
            response = invoke.http.post(
                "/v1/photo-review/" + snap["snapshotId"] + "/label",
                json=edit,
                headers={"Authorization": "Bearer " + token},
            )
            return response.status_code, response.json() if response.content else {}
        result = invoke(
            "label_person",
            dict(edit, ownerApproved=True, snapshotId=snap["snapshotId"]),
        )
        return (409 if "error" in result else 200), result

    def decision(snap, consent, generation):
        p = snap["people"][0]
        return dict(
            ownerLabel="Test participant",
            imageRevision=snap["imageRevision"],
            personObservationId=p["personObservationId"],
            revision=p["revision"],
            matchingConsent=consent,
            consentRevision=generation,
            requestId=str(uuid4()),
        )

    a, b = [
        invoke("submit_photo", upload("face") | {"eventId": key}) for key in ("a", "b")
    ]
    initial = decision(a, True, 0)
    assert (
        label(
            stale_client,
            a,
            {k: v for k, v in initial.items() if k != "consentRevision"},
        )[0]
        != 200
    )
    ok, a = label("mcp", a, initial)
    assert ok == 200 and a["people"][0]["reference"]

    def profile():
        return invoke("review_photo", {"snapshotId": a["snapshotId"]})[
            "identityChoices"
        ][0]

    rev = profile()["consentRevision"]
    stale = decision(a, True, rev)
    withdrawal = decision(b, False, rev)
    other = "mcp" if stale_client == "browser" else "browser"
    assert label(other, b, withdrawal)[0] == 200
    assert label(other, b, withdrawal)[0] == 200
    status, response = label(stale_client, a, stale)
    assert status == 409 and "Consent changed" in str(response)
    assert (
        label("mcp", a, initial)[0] == 200
    )  # replay of the original success is read-only
    assert profile()["consentRevision"] == rev + 1 and not profile()["matchingConsent"]
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM ring_refs").fetchone()
        assert not db.execute("SELECT 1 FROM person_body_samples").fetchone()
        assert not db.execute(
            "SELECT 1 FROM photo_edits WHERE request_id=?", (stale["requestId"],)
        ).fetchone()


def test_geometry_undo_after_consent_withdrawal(flow):
    from uuid import uuid4

    invoke, _, store, _ = flow
    a, b = [
        invoke("submit_photo", upload("face") | {"eventId": key, "recognize": False})
        for key in ("before", "withdraw")
    ]

    def save(snapshot, name, revision, **edit):
        return invoke(
            "label_person",
            dict(
                snapshotId=snapshot["snapshotId"],
                imageRevision=snapshot["imageRevision"],
                ownerApproved=True,
                ownerLabel=name,
                revision=revision,
                requestId=str(uuid4()),
                **edit,
            ),
        )

    name = "Fixture geometry"
    before = save(
        a,
        name,
        0,
        box=[0, 0, 118, 190],
        faceBox=[8, 10, 66, 82],
        matchingConsent=True,
        consentRevision=0,
    )
    p = before["people"][0]
    key = p["personObservationId"]
    face = before["faces"][0]
    assert p["reference"]
    moved = save(
        a,
        name,
        p["revision"],
        personObservationId=key,
        box=[140, 0, 118, 190],
        faceBox=[146, 8, 66, 82],
    )
    assert moved["faces"][0]["box"] != face["box"] and moved["people"][0]["reference"]
    withdrawn = save(
        b, name, 0, box=[0, 0, 118, 190], matchingConsent=False, consentRevision=1
    )
    assert withdrawn["people"][0]["ownerLabel"] == name
    undo = dict(
        snapshotId=a["snapshotId"],
        imageRevision=a["imageRevision"],
        targetId=key,
        revision=moved["people"][0]["revision"],
        action="undo",
        ownerApproved=True,
        requestId=str(uuid4()),
    )
    restored = invoke("correct_photo_observation", undo)
    assert invoke("correct_photo_observation", undo) == restored
    current = invoke("review_photo", {"snapshotId": a["snapshotId"]})
    assert (
        current["people"][0]["box"] == p["box"]
        and current["people"][0]["faceBox"] == p["faceBox"]
    )
    assert (
        current["people"][0]["ownerLabel"] == name
        and current["people"][0]["reference"] is None
    )
    assert [(f["faceId"], f["box"]) for f in current["faces"]] == [
        (face["faceId"], face["box"])
    ]
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM ring_refs").fetchone()
        assert not db.execute("SELECT 1 FROM person_body_samples").fetchone()


@pytest.mark.parametrize("expired", [True, False])
def test_alert_timeout_releases_photo_and_job_finishes_once(flow, monkeypatch, expired):
    from threading import Event
    from time import monotonic, sleep

    invoke, _, db, _ = flow
    started, release = Event(), Event()
    original = Vision.inspect
    calls = []

    def slow(self, data, **options):
        calls.append(1)
        started.set()
        assert release.wait(8)
        return original(self, data, **options)

    monkeypatch.setattr(Vision, "inspect", slow)
    receipt = invoke("submit_photo", upload("face") | {"recognize": False})
    sid = receipt["snapshotId"]
    assert receipt["analysis"]["state"] == "not_run"
    now = datetime.now(UTC)
    args = dict(
        snapshotId=sid,
        personVisible=True,
        eventReceivedAt=now.isoformat(),
        photoAvailableAt=(now - timedelta(seconds=30 if expired else 9.4)).isoformat(),
    )
    try:
        before = monotonic()
        alert = invoke("prepare_photo_alert", args)
        assert monotonic() - before < 3
        assert alert["action"] == "send_once" and alert["status"] == "pending"
        assert alert["useOriginalPhoto"] and alert["reviewUrl"] == receipt["reviewUrl"]
        assert started.wait(2)
        assert (
            invoke("review_photo", {"snapshotId": sid})["analysis"]["state"]
            == "analyzing"
        )
        assert invoke("prepare_photo_alert", args) == {"action": "already_handled"}
    finally:
        release.set()
    until = monotonic() + 4
    while monotonic() < until:
        record = invoke("review_photo", {"snapshotId": sid})
        if record["analysis"]["state"] == "complete":
            break
        sleep(0.15)
    assert record["status"] == "no_match" and record["reviewUrl"] == alert["reviewUrl"]
    assert (
        invoke(
            "photo_alert_delivery",
            dict(cameraId="cam", eventId="face", delivered=False),
        )
        == alert
    )
    assert calls == [1]
    with db.connection() as sql:
        assert sql.execute("SELECT count(*) FROM ring_alerts").fetchone()[0] == 1


@pytest.mark.parametrize("flow", ["analyze"], indirect=True)
def test_authorized_upload_is_analyzed_before_a_late_alert(flow):
    from time import monotonic, sleep

    invoke, _, db, _ = flow
    unauthorized = invoke(
        "submit_photo",
        upload("back") | {"recognize": False},
        scope="knownfaces.intake",
    )
    assert unauthorized["analysis"]["state"] == "not_run"
    receipt = invoke("submit_photo", upload("face") | {"recognize": False})
    sid = receipt["snapshotId"]
    assert receipt["status"] == "saved" and "people" not in receipt
    assert receipt["analysis"]["state"] in ("waiting", "analyzing", "complete")
    until = monotonic() + 6
    while monotonic() < until:
        if invoke("review_photo", {"snapshotId": sid})["analysis"]["state"] == (
            "complete"
        ):
            break
        sleep(0.1)
    # The agent reaches the alert long after both deadlines. No time is left to
    # analyze, and the saved result is already there.
    late = (datetime.now(UTC) - timedelta(seconds=90)).isoformat()
    alert = invoke(
        "prepare_photo_alert",
        dict(
            snapshotId=sid,
            personVisible=True,
            eventReceivedAt=late,
            photoAvailableAt=late,
        ),
    )
    assert alert["action"] == "send_once" and alert["status"] == "no_match"
    assert len(alert["people"]) == 1 and alert["reviewUrl"] == receipt["reviewUrl"]
    with db.connection() as sql:
        assert [
            tuple(r)
            for r in sql.execute("SELECT state FROM photo_analysis_jobs ORDER BY rowid")
        ] == [("complete",)]


def test_only_clear_faces_are_compared_or_enrolled(flow, monkeypatch):
    import json
    from uuid import uuid4

    _, _, service, _ = flow
    store = photo_store.PhotoStore(service.path, service.vision, service.policy)
    actor = photo_store.owner_id(store.policy)
    saved = store.save(actor, "fixture", "clarity", photo((0, 0, 0)), CAPTURE)
    sid = saved["snapshotId"]
    small = Face([20, 20, 23, 30], 0.95, np.eye(128, dtype=np.float32)[0], b"small")
    weak = Face([120, 20, 30, 30], 0.69, np.eye(128, dtype=np.float32)[1], b"weak")
    clear = Face([220, 20, 24, 30], 0.7, np.eye(128, dtype=np.float32)[2], b"clear")
    # The two low-scoring faces each sit inside a detected person.
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda _: [[100, 10, 70, 200], [200, 10, 70, 200]]
    )
    monkeypatch.setattr(
        store.vision,
        "inspect",
        # The enlarged search of the unclear person finds nothing better.
        lambda data, **options: (
            "image/jpeg",
            [] if options.get("region") else [small, weak, clear],
        ),
    )
    person = str(uuid4())
    with store.connection(write=True) as db:
        db.execute("INSERT INTO people VALUES(?,?)", (person, "Fixture clear"))
    compared = []

    def matches(db, faces):
        compared.append([face.box for face in faces])
        return {0: (person, 0.9)}

    monkeypatch.setattr(store, "matches", matches)
    record = store.analyze(actor, sid)
    assert compared == [[clear.box]]
    results = {tuple(f["box"]): f for f in record["faces"]}
    assert set(results) == {tuple(f.box) for f in (small, weak, clear)}
    assert results[tuple(clear.box)]["modelMatch"]["personId"] == person
    assert all(
        results[tuple(f.box)]["modelResult"] == "no_match" for f in (small, weak)
    )

    def enroll(face):
        item = results[tuple(face.box)]
        return store.reference(
            actor,
            {"knownfaces.enroll", "knownfaces.label"},
            sid,
            saved["imageRevision"],
            item["faceId"],
            item["revision"],
            "add",
            True,
            consent=True,
            name="Fixture clear",
        )

    for face in (small, weak):
        with pytest.raises(ValueError, match="too small or unclear"):
            enroll(face)
    # A consented tag is saved, yet the unclear face adds no reference.
    tagged = results[tuple(weak.box)]
    target = tagged["personObservationId"]
    store.change(
        actor,
        sid,
        saved["imageRevision"],
        target,
        None,
        tagged["revision"],
        "Fixture weak",
        True,
        request_id=str(uuid4()),
        consent=True,
        consent_revision=0,
        scopes={"knownfaces.enroll"},
    )
    with store.connection() as db:
        outcome = json.loads(
            db.execute(
                "SELECT outcome FROM person_tag_outcomes WHERE snapshot=? AND target=?",
                (sid, target),
            ).fetchone()[0]
        )
    assert outcome["samples"] in ("Tag only", "Body only")
    assert "Face too small or unclear for a reference" in outcome["reasons"]
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM ring_refs").fetchone()
    assert any(f["reference"] for f in enroll(clear)["faces"])


def test_interrupted_worker_recovers_only_requested_jobs(flow, tmp_path, monkeypatch):
    from knownfaces.photo_jobs import AnalysisWorker
    from knownfaces.photo_store import PhotoStore, owner_id

    _, _, _, path = flow
    policy = RemotePolicy.load(path)
    owner = owner_id(policy)
    isolated = tmp_path / "isolated.db"

    def open_store():
        return PhotoStore(isolated, Vision(), policy)

    first = open_store()
    idle = first.save(owner, "cam", "save-only", photo("black"), CAPTURE)
    job = first.save(owner, "cam", "requested", photo("black"), CAPTURE, recognize=True)

    def crash(*args, **kwargs):
        raise SystemExit()

    monkeypatch.setattr(first, "analyze", crash)
    with pytest.raises(SystemExit):
        AnalysisWorker(first).step()
    second = open_store()
    assert second.read(owner, job["snapshotId"])["analysis"]["state"] == "analyzing"
    worker = AnalysisWorker(second)
    assert worker.step() and not worker.step()
    record = second.read(owner, job["snapshotId"])
    assert (
        record["status"] == "no_person_detected"
        and record["analysis"]["state"] == "complete"
    )
    assert second.read(owner, idle["snapshotId"])["analysis"]["state"] == "not_run"


def test_alert_without_recognition_grant_never_queues(flow):
    invoke, _, db, _ = flow
    saved = invoke("submit_photo", upload("back") | {"recognize": False})
    args = dict(
        snapshotId=saved["snapshotId"],
        personVisible=True,
        eventReceivedAt=CAPTURE,
        photoAvailableAt=CAPTURE,
    )
    result = invoke("prepare_photo_alert", args, "knownfaces.intake")
    assert result["status"] == "not_run" and result["people"] == []
    record = invoke("review_photo", {"snapshotId": saved["snapshotId"]})
    assert record["analysis"] == {"state": "not_run", "reason": "unauthorized"}
    with db.connection() as sql:
        assert (
            sql.execute("SELECT attempts FROM photo_analysis_jobs").fetchone()[0] == 0
        )


def test_prior_search_areas_are_scoped_and_follow_owner_corrections(flow):
    from uuid import UUID
    from knownfaces.photo_store import owner_id

    _, _, service, _ = flow
    store = photo_store.PhotoStore(service.path, service.vision, service.policy)
    owner = owner_id(store.policy)
    start = datetime.now(UTC) - timedelta(minutes=5)

    def save(key, camera="camera", offset=0):
        return store.save(
            owner,
            camera,
            key,
            photo((0, 0, 0)),
            (start + timedelta(seconds=offset)).isoformat(),
        )

    def mark(saved):
        record = store.change(
            owner,
            saved["snapshotId"],
            saved["imageRevision"],
            None,
            [30, 20, 90, 170],
            0,
            "Example",
            True,
        )
        return record["people"][0]

    prior = save("earlier")
    person = mark(prior)
    # The marked box is still recent, even on a camera with a dozen newer stills.
    for second in range(1, 13):
        save(f"unmarked-{second}", offset=second)
    current = save("current", offset=14)
    mark(save("other camera", camera="another"))
    mark(save("future", offset=20))

    def areas():
        with store.connection() as db:
            row = db.execute(
                "SELECT * FROM ring_photos WHERE id=?", (current["snapshotId"],)
            ).fetchone()
            return list(store.prior_person_regions(db, row))

    assert areas() == [person["box"]]
    base_policy = store.policy
    store.policy = base_policy.model_copy(
        update={
            "photo_review": base_policy.photo_review.model_copy(
                update={"revoked_snapshots": {UUID(prior["snapshotId"])}}
            )
        }
    )
    assert areas() == []
    store.policy = base_policy
    with store.connection(write=True) as db:
        db.execute(
            "INSERT INTO photo_queue_edits VALUES(?,?,?,?,?)",
            (prior["snapshotId"], "fixture", 1, "bad", 1),
        )
    assert areas() == []


def test_initial_analysis_links_one_recovered_face_to_the_detected_person(
    flow, monkeypatch
):
    _, _, service, _ = flow
    store = photo_store.PhotoStore(service.path, service.vision, service.policy)
    actor = photo_store.owner_id(store.policy)
    data = BytesIO()
    Image.new("RGB", (1200, 800)).save(data, "JPEG")
    saved = store.save(actor, "fixture", "tiny-face", data.getvalue(), CAPTURE)
    monkeypatch.setattr(photo_store, "body_boxes", lambda _: [[400, 80, 120, 240]])
    sizes = []

    def inspect(data, **options):
        with Image.open(BytesIO(data)) as image:
            sizes.append(image.size)
        box = [416, 100, 15, 15] if sizes[-1] == (1200, 800) else [26, 44, 28, 28]
        return "image/jpeg", [Face(box, 0.9, np.ones(128, np.float32), b"fixture")]

    monkeypatch.setattr(store.vision, "inspect", inspect)
    record = store.analyze(actor, saved["snapshotId"])
    assert sizes == [(1200, 800), (150, 300)]
    (person,) = record["people"]
    (face,) = record["faces"]
    assert face["box"] == [411, 94, 28, 28]
    assert person["faceId"] == face["faceId"]
    assert face["personObservationId"] == person["personObservationId"]


@pytest.mark.parametrize(
    "first,enlarged,linked",
    [
        # A detection too small to use is retried enlarged.
        (([10, 10, 15, 15], 0.9), [([12, 12, 28, 28], 0.9)], [112, 32, 28, 28]),
        # A usable detection that is unclear gives way to a clear one.
        (([10, 10, 30, 30], 0.65), [([12, 12, 28, 28], 0.9)], [112, 32, 28, 28]),
        # It stays when the enlarged search finds nothing better.
        (([10, 10, 30, 30], 0.65), [([12, 12, 28, 28], 0.66)], [110, 30, 30, 30]),
        (([10, 10, 30, 30], 0.65), [], [110, 30, 30, 30]),
        # A clear detection needs no second search.
        (([10, 10, 30, 30], 0.9), None, [110, 30, 30, 30]),
    ],
)
def test_marked_person_face_is_searched_enlarged_until_clear(
    flow, monkeypatch, first, enlarged, linked
):
    from uuid import uuid4

    _, _, service, _ = flow
    store = photo_store.PhotoStore(service.path, service.vision, service.policy)
    actor = photo_store.owner_id(store.policy)
    saved = store.save(actor, "fixture", "marked-face", photo((0, 0, 0)), CAPTURE)
    calls = []

    def inspect(data, *, lenient=False, region=False):
        calls.append(region)
        found = enlarged if region else [first]
        return "image/jpeg", [
            Face(box, score, np.ones(128, np.float32), b"fixture")
            for box, score in found
        ]

    monkeypatch.setattr(store.vision, "inspect", inspect)
    record = store.change(
        actor,
        saved["snapshotId"],
        saved["imageRevision"],
        None,
        [100, 20, 80, 150],
        0,
        "Example",
        True,
        request_id=str(uuid4()),
        consent=True,
        consent_revision=0,
        scopes={"knownfaces.enroll"},
    )
    assert calls == ([False] if enlarged is None else [False, True])
    (face,) = record["faces"]
    assert face["box"] == linked


def test_prior_search_limits_distinct_effective_boxes_and_capture_age(flow):
    _, _, service, _ = flow
    store = photo_store.PhotoStore(service.path, service.vision, service.policy)
    actor = photo_store.owner_id(store.policy)
    now = datetime.now(UTC)
    still = photo((0, 0, 0))

    def mark(event, at, x):
        prior = store.save(actor, "fixed", event, still, at.isoformat())
        store.change(
            actor,
            prior["snapshotId"],
            prior["imageRevision"],
            None,
            [x, 20, 40, 100],
            0,
            "Example",
            True,
        )

    current = store.save(actor, "fixed", "current", still, now.isoformat())

    def positions():
        with store.connection() as db:
            row = db.execute(
                "SELECT * FROM ring_photos WHERE id=?", (current["snapshotId"],)
            ).fetchone()
            return [box[0] for box in store.prior_person_regions(db, row)]

    mark("old-mark", now - timedelta(days=2), 120)
    assert positions() == [120]
    # Shortening the configured retention bounds the search even for stored
    # rows whose original expiration date has not yet passed.
    store.policy = store.policy.model_copy(
        update={
            "photo_review": store.policy.photo_review.model_copy(
                update={"retention_days": 1}
            )
        }
    )
    assert positions() == []
    for age in range(1, 15):
        mark(f"marked-{age}", now - timedelta(minutes=age), age)
    mark("repeat-position", now - timedelta(seconds=5), 2)
    assert positions() == [2, 1, *range(3, 13)]
