"""Rendered app over the actual ASGI routes, with synthetic photos and an isolated sign-in fixture."""

import base64
import json
import os
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image, ImageDraw

from knownfaces import photo_store
from knownfaces.remote_policy import RemotePolicy
from test_ring import flow, resource, signing_key, upload  # noqa: F401


def courtyard():
    """Original geometric fixture. Coordinates are in the 800 × 500 source image."""
    image = Image.new("RGB", (800, 500), "#c6d3c2")
    art = ImageDraw.Draw(image)
    art.polygon([(0, 0), (270, 0), (235, 300), (0, 390)], fill="#96aba2")
    art.rectangle((238, 0, 707, 351), fill="#d6bb9b")
    art.rectangle((361, 38, 534, 351), fill="#365851")
    art.rectangle((374, 51, 521, 338), outline="#779185", width=5)
    art.ellipse((500, 199, 510, 209), fill="cornsilk")
    art.rectangle((562, 78, 662, 175), fill="#475950")
    art.rectangle((569, 85, 655, 168), fill="#d6dfc7")
    art.polygon(
        [(569, 157), (609, 111), (655, 147), (655, 168), (569, 168)], fill="#789485"
    )
    art.polygon(
        [(0, 374), (239, 321), (800, 355), (800, 500), (0, 500)], fill="#b8b6a1"
    )
    art.polygon([(0, 487), (399, 342), (495, 343), (254, 500)], fill="#dddaca")
    for x, y, coat in [(184, 160, "#a35b3f"), (459, 181, "#344d65")]:
        art.ellipse((x - 22, y - 23, x + 21, y + 22), fill="#bc8d68")
        art.pieslice((x - 24, y - 29, x + 23, y + 19), 169, 348, fill="#433c34")
        art.polygon(
            [(x - 21, y + 22), (x + 18, y + 22), (x + 35, y + 117), (x - 35, y + 117)],
            fill=coat,
        )
        for dx in (-21, 6):
            art.rectangle((x + dx, y + 118, x + dx + 15, y + 189), fill="#4f524a")
            art.rounded_rectangle(
                (x + dx - 5, y + 184, x + dx + 20, y + 195), 4, fill="#373c35"
            )
    out = BytesIO()
    image.save(out, "JPEG")
    return out.getvalue()


def route_browser(page, invoke, policy, recent_requests=None):
    origin = policy.resource.removesuffix("/mcp")

    def dispatch(route):
        req = route.request
        parsed = urlsplit(req.url)
        assert req.url.startswith(origin + "/")
        if parsed.path == "/static/msal-browser.min.js":
            # Replace only the external identity client. API traffic uses verified,
            # ephemeral RSA-signed fixture tokens and the actual browser endpoints.
            token = invoke.token(
                "knownfaces.photo.view knownfaces.label knownfaces.enroll",
                azp=str(policy.photo_review.browser_client_id),
            )
            js = """window.msal={PublicClientApplication:class {
              async initialize(){} async handleRedirectPromise(){
                if(location.pathname==='/photos/auth')return {account:{},state:sessionStorage.dest};}
              setActiveAccount(){sessionStorage.owner='1'} getActiveAccount(){return sessionStorage.owner?{}:null}
              async loginRedirect(r){sessionStorage.dest=r.state;location.replace('/photos/auth')}
              async acquireTokenSilent(){return {accessToken:TOKEN}}
            }}""".replace("TOKEN", json.dumps(token))
            route.fulfill(body=js, content_type="application/javascript")
            return
        headers = {
            k: v
            for k, v in req.headers.items()
            if k in ("authorization", "origin", "content-type")
        }
        res = invoke.http.request(
            req.method,
            parsed.path,
            headers=headers,
            content=req.post_data_buffer,
        )
        body = res.content
        if recent_requests is not None and parsed.path.startswith(
            "/v1/photo-review/pages/recent"
        ):
            recent_requests.append(parsed.path)
            if len(recent_requests) == 1:
                # Simulate a stale cursor from an earlier page response.
                body = json.dumps(res.json() | {"next": "v1_" + "A" * 107}).encode()
        route.fulfill(
            status=res.status_code,
            headers={
                k: v
                for k, v in res.headers.items()
                if k not in ("content-length", "content-encoding")
            },
            body=body,
        )

    page.route("**/*", dispatch)


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_signed_in_home_and_mobile_photo(flow, monkeypatch, tmp_path):  # noqa: F811
    playwright = pytest.importorskip("playwright.sync_api")
    invoke, _, store, policy_file = flow
    policy = RemotePolicy.load(policy_file)
    monkeypatch.setattr(
        photo_store, "body_boxes", lambda im: [[148, 130, 75, 227], [425, 149, 70, 232]]
    )
    import numpy as np
    from uuid import uuid4
    from knownfaces.vision import Face
    from test_ring import Vision

    candidate = str(uuid4())
    with store.connection(write=True) as db:
        db.execute("INSERT INTO people VALUES(?,?)", (candidate, "Fixture Bob"))
    monkeypatch.setattr(
        photo_store.PhotoStore,
        "matches",
        lambda self, db, faces: {0: (candidate, 0.97)},
    )

    monkeypatch.setattr(
        Vision,
        "inspect",
        lambda self, data: (
            "image/jpeg",
            [
                Face(
                    [165, 137, 38, 45],
                    0.98,
                    np.eye(128, dtype=np.float32)[1],
                    b"fixture",
                ),
                Face(
                    [441, 158, 38, 45],
                    0.98,
                    np.eye(128, dtype=np.float32)[0],
                    b"fixture",
                ),
            ],
        ),
    )
    args = upload("courtyard", "Courtyard")
    args["imageBase64"] = base64.b64encode(courtyard()).decode()
    saved = invoke("submit_photo", args)
    sid = saved["snapshotId"]
    record = invoke(
        "label_person",
        dict(
            snapshotId=sid,
            imageRevision=saved["imageRevision"],
            ownerApproved=True,
            personObservationId=saved["people"][0]["personObservationId"],
            revision=0,
            ownerLabel="דמות בדיקה",
        ),
    )
    assert record["people"][0]["result"] == "confirmed"
    assert record["people"][0]["modelMatch"]["personId"] == candidate
    output = Path(os.getenv("KF_REVIEW_SCREENSHOTS", tmp_path))
    output.mkdir(exist_ok=True, parents=True)
    version = "2026-07-28"
    result = invoke.http.post(
        "/mcp",
        headers={
            "Authorization": "Bearer " + invoke.bearer,
            "Accept": "application/json, text/event-stream",
            "Mcp-Method": "tools/list",
            "Mcp-Protocol-Version": version,
        },
        json={
            "id": 1,
            "jsonrpc": "2.0",
            "method": "tools/list",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": version,
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "fixture",
                        "version": "1",
                    },
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        },
    )
    schemas = {t["name"]: t["inputSchema"] for t in result.json()["result"]["tools"]}
    assert {
        "remove_face_reference",
        "correct_photo_observation",
        "set_photo_review_disposition",
        "label_person",
        "review_photo",
    } <= schemas.keys()
    (output / "mcp-schemas.json").write_text(json.dumps(schemas, indent=2))
    published = json.loads(
        (Path(__file__).resolve().parents[1] / "docs/photo-review-mcp.json").read_text()
    )
    assert published == {name: schemas[name] for name in published}
    with playwright.sync_playwright() as w:
        browser = w.chromium.launch(
            channel=os.getenv(
                "KF_TEST_BROWSER", "msedge" if os.name == "nt" else "chrome"
            )
        )
        for mobile in (False, True):
            ctx = browser.new_context(
                viewport={
                    "width": 390 if mobile else 1340,
                    "height": 844 if mobile else 850,
                },
                has_touch=mobile,
                locale="en-US",
                timezone_id="UTC",
            )
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            recent_requests = []

            route_browser(page, invoke, policy, recent_requests)
            home = invoke("knownfaces_app", {})["appUrl"]
            page.goto(saved["reviewUrl"] if mobile else home)
            if not mobile:
                page.get_by_role("link", name="Courtyard").first.wait_for()
                page.get_by_role("button", name="Review people").first.click()
                playwright.expect(page.locator("#review-home")).to_be_hidden()
                playwright.expect(page.locator("#photo-people li")).to_have_count(2)
                page.locator("#photo-people button").first.click()
                page.get_by_role("button", name="Save tag", exact=True).click()
                playwright.expect(page.locator("#status")).to_contain_text("Tag only")
                page.get_by_role("link", name="Back to photo list").click()
                page.get_by_role("button", name="All photos", exact=True).click()
                page.get_by_role("button", name="Load more photos").click()
                playwright.expect(
                    page.get_by_role("status").filter(has_text="Reload the photo list")
                ).to_be_visible()
                page.get_by_role("button", name="Reload photos").click()
                playwright.expect(
                    page.get_by_role("button", name="Reload photos")
                ).to_have_count(0)
                assert recent_requests == [
                    "/v1/photo-review/pages/recent",
                    "/v1/photo-review/pages/recent/v1_" + "A" * 107,
                    "/v1/photo-review/pages/recent",
                ]
                page.locator(".review-card img[src^=blob]").first.evaluate(
                    "img=>img.decode()"
                )
                page.screenshot(path=output / "review-home.png")
                page.locator(".review-card").first.click()
            page.wait_for_url(saved["reviewUrl"])
            page.locator("#photo-preview[src^=blob]").evaluate("img=>img.decode()")
            playwright.expect(
                page.locator("#photo-people button").first
            ).to_have_attribute("aria-pressed", "true")
            playwright.expect(page.locator("[name=ownerLabel]")).to_have_value(
                "דמות בדיקה"
            )
            playwright.expect(page.locator("#wrong-match")).to_be_hidden()
            page.locator("#photo-people button").nth(1).click()
            assert page.locator("#photo-actions").is_visible()
            page.get_by_role("button", name="Zoom to selection").click()
            viewport = page.locator("#photo-viewport")
            assert viewport.evaluate("v => v.scrollWidth > v.clientWidth && v.scrollLeft > 0")
            page.get_by_role("button", name="Hide boxes").click()
            playwright.expect(page.locator("#photo-selection")).to_be_hidden()
            playwright.expect(page.locator("[name=ownerLabel]")).to_be_enabled()
            page.get_by_role("button", name="Show boxes").click()
            page.get_by_role("button", name="Fit photo").click()
            playwright.expect(page.locator("#zoom-level")).to_have_text("100%")
            assert page.evaluate(
                "document.documentElement.scrollWidth<=window.innerWidth"
            )
            page.evaluate("window.scrollTo(0,0)")
            page.screenshot(
                path=output / ("photo-mobile.png" if mobile else "photo-desktop.png"),
                full_page=True,
            )
            page.get_by_role("button", name="Not a person", exact=True).click()
            playwright.expect(page.locator("#photo-people li")).to_have_count(1)
            playwright.expect(page.locator("#photo-event")).to_contain_text("Reviewed")
            page.get_by_text("Dismissed observations", exact=False).click()
            page.get_by_role("button", name="Restore box", exact=False).click()
            playwright.expect(page.locator("#photo-people li")).to_have_count(2)
            playwright.expect(page.locator("#photo-event")).to_contain_text("Needs review")
            if mobile:
                page.locator("#photo-people button").nth(1).click()
                page.locator("#photo-label input[name=ownerLabel]").fill(
                    "Fixture mobile"
                )
                page.get_by_role("button", name="Save tag", exact=True).click()
                playwright.expect(page.locator("#status")).to_contain_text("Tag only")
                current = invoke("review_photo", {"snapshotId": sid})
                assert current["people"][1]["ownerLabel"] == "Fixture mobile"
                assert current["people"][1]["reference"] is None
                assert current["people"][0]["reference"] is None
                assert current["disposition"] == "reviewed" and not current["needsReview"]
                playwright.expect(page.locator("#photo-event")).to_contain_text("Reviewed")
                assert page.url == saved["reviewUrl"]
                page.get_by_role("button", name="Zoom in", exact=True).click()
                page.get_by_role("button", name="Draw a person box").click()
                viewport.scroll_into_view_if_needed()
                frame = page.locator("#photo-overlay").bounding_box()

                def original_point(x, y):
                    return (
                        frame["x"] + x * frame["width"] / 800,
                        frame["y"] + y * frame["height"] / 500,
                    )

                page.mouse.move(*original_point(310, 175))
                page.mouse.down()
                page.mouse.move(*original_point(350, 235))
                page.mouse.up()
                page.locator("[name=ownerLabel]").fill("Additional fixture")
                page.get_by_role("button", name="Save tag", exact=True).click()
                playwright.expect(page.locator("#photo-people li")).to_have_count(3)
                additional = invoke("review_photo", {"snapshotId": sid})
                box = next(
                    p["box"] for p in additional["people"]
                    if p["ownerLabel"] == "Additional fixture"
                )
                assert box == pytest.approx([310, 175, 40, 60], abs=2)
                assert additional["disposition"] == "reviewed"
                assert page.url == saved["reviewUrl"]
            assert not errors
            ctx.close()
        browser.close()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_ten_person_shared_review_day(flow, monkeypatch):
    from uuid import uuid4
    import numpy as np
    from knownfaces import body_matching
    from test_ring import photo

    pw = pytest.importorskip("playwright.sync_api")
    invoke, _, store, policyfile = flow
    policy = RemotePolicy.load(policyfile)
    home = invoke("knownfaces_app", {})["appUrl"]
    monkeypatch.setattr(
        photo_store,
        "body_boxes",
        lambda im: (
            [[0, 0, 110, 200], [150, 0, 100, 200]]
            if im.getpixel((0, 0))[0] > 150
            else []
        ),
    )
    vector = np.eye(1, 4096, dtype=np.float32)[0]
    monkeypatch.setattr(body_matching, "extract", lambda *args: (vector, None))

    def event(i):
        return invoke(
            "submit_photo",
            upload(str(i), "Test camera")
            | {"imageBase64": base64.b64encode(photo((200 + i, 0, 0))).decode()},
        )

    def tag(record, index, name, **extra):
        item = record["people"][index]
        return dict(
            snapshotId=record["snapshotId"],
            imageRevision=record["imageRevision"],
            revision=item["revision"],
            personObservationId=item["personObservationId"],
            ownerLabel=name,
            ownerApproved=True,
            requestId=str(uuid4()),
            **extra,
        )

    def read(record):
        return invoke("review_photo", {"snapshotId": record["snapshotId"]})

    first = event(1)
    grant = tag(first, 0, "Fixture One", matchingConsent=True, consentRevision=0)
    assert "error" in invoke("label_person", grant, "knownfaces.label")
    assert read(first)["confirmedNames"] == []
    result = invoke("label_person", grant)
    assert result["people"][0]["tagOutcome"]["samples"] == "Face and body"
    assert invoke("label_person", grant)["people"] == result["people"]
    assert "error" in invoke("label_person", grant | {"matchingConsent": False})
    records = [first] + [event(i) for i in range(2, 6)]
    second = records[1]
    assert (
        invoke("label_person", tag(second, 1, "Fixture Two"))["people"][1][
            "tagOutcome"
        ]["samples"]
        == "Tag only"
    )
    assert not second["people"][1]["faceId"]
    empty = invoke(
        "submit_photo", upload("empty", "Empty camera") | {"recognize": False}
    )
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(
            channel=os.getenv(
                "KF_TEST_BROWSER", "msedge" if os.name == "nt" else "chrome"
            )
        )
        page = browser.new_page()
        route_browser(page, invoke, policy)
        for record, idx, name in [
            (first, 1, "Fixture Three"),
            (records[2], 0, "Fixture Four"),
            (records[3], 1, "Fixture Five"),
        ]:
            page.goto(record["reviewUrl"])
            page.locator("#photo-people button").nth(idx).click()
            if name == "Fixture Four":
                pw.expect(page.locator("#wrong-match")).to_be_visible()
                page.locator("#wrong-match").click()
                pw.expect(page.locator("#photo-hint")).to_have_text("Correction saved.")
                page.locator("#photo-people button").nth(idx).click()
            page.locator("[name=ownerLabel]").fill(name)
            pw.expect(page.locator("#matching-consent")).not_to_be_checked()
            page.get_by_role("button", name="Save tag", exact=True).click()
            pw.expect(page.locator("#status")).to_contain_text("Tag saved")
        expected = {
            "Fixture One",
            "Fixture Two",
            "Fixture Three",
            "Fixture Four",
            "Fixture Five",
        }
        assert (
            set().union(*(set(read(r)["confirmedNames"]) for r in records)) == expected
        )
        page.goto(home)
        pw.expect(page.locator(".review-card")).to_have_count(5)
        page.get_by_role("button", name="Tagged", exact=True).click()
        pw.expect(page.locator(".review-card")).to_have_count(4)
        for name in expected:
            pw.expect(page.locator("#review-grid")).to_contain_text(name)
        # Continue within the selected collection, including a partially tagged group.
        cards = page.locator(".review-card")
        next_sid = cards.nth(1).get_attribute("href").split("/")[-1]
        page.get_by_role("button", name="Review people", exact=True).first.click()
        page.get_by_role("button", name="Next photo", exact=True).click()
        pw.expect(page.locator("#photo-people")).to_contain_text(
            read({"snapshotId": next_sid})["confirmedNames"][0]
        )
        page.goto(home)
        page.get_by_role("button", name="Tagged", exact=True).click()
        page.locator("#review-filters [name=camera]").fill("absent camera")
        page.get_by_role("button", name="Filter", exact=True).click()
        pw.expect(page.locator("#review-empty")).to_contain_text("No photos match")
        page.locator("#review-filters [name=camera]").fill("Test camera")
        page.locator("#review-filters [name=day]").fill("2001-01-01")
        page.get_by_role("button", name="Filter", exact=True).click()
        pw.expect(page.locator(".review-card")).to_have_count(0)
        page.locator("#review-filters [name=day]").fill("")
        page.locator("#review-filters [name=person]").fill("Five")
        page.get_by_role("button", name="Filter", exact=True).click()
        pw.expect(page.locator(".review-card")).to_have_count(1)
        assert read(records[3])["needsReview"] and not read(first)["needsReview"]
        page.goto(empty["reviewUrl"])
        page.get_by_role("button", name="No one in this photo").click()
        pw.expect(page.locator("#status")).to_contain_text("Saved in All photos")
        assert not read(empty)["needsReview"]
        page.goto(home)
        pw.expect(page.locator(".review-card")).to_have_count(4)
        page.get_by_role("button", name="All photos", exact=True).click()
        page.get_by_role("link", name="Empty camera").click()
        page.get_by_role("button", name="Return to Needs review").click()
        pw.expect(page.locator("#status")).to_contain_text("Returned")
        assert read(empty)["needsReview"]

        page.goto(first["reviewUrl"])
        page.locator("#photo-people button").first.click()
        pw.expect(page.locator("#matching-consent")).to_be_checked()
        page.locator("#matching-consent").uncheck()
        page.get_by_role("button", name="Save tag", exact=True).click()
        pw.expect(page.locator("#status")).to_contain_text("Tag only")
        updated = read(first)
        assert set(updated["confirmedNames"]) == {"Fixture One", "Fixture Three"}
        assert not next(
            p for p in updated["identityChoices"] if p["name"] == "Fixture One"
        )["matchingConsent"]
        with store.connection() as db:
            assert db.execute("SELECT count(*) FROM ring_refs").fetchone()[0] == 0
            assert (
                db.execute("SELECT count(*) FROM person_body_samples").fetchone()[0]
                == 0
            )
            assert (
                db.execute("SELECT count(*) FROM matching_consent_events").fetchone()[0]
                == 2
            )
        assert (
            invoke("analyze_photo", {"snapshotId": second["snapshotId"]})["people"][0][
                "modelMatch"
            ]
            is None
        )
        browser.close()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_mcp_bad_photo_and_restore_in_browser(flow):
    from uuid import uuid4

    pw = pytest.importorskip("playwright.sync_api")
    invoke, _, _, policy_file = flow
    photo = invoke("submit_photo", upload("two"))
    target = {"snapshotId": photo["snapshotId"]}
    first, _ = photo["people"]
    invoke(
        "label_person",
        dict(
            **target,
            imageRevision=photo["imageRevision"],
            personObservationId=first["personObservationId"],
            revision=first["revision"],
            ownerLabel="Fixture person",
            ownerApproved=True,
            matchingConsent=True,
            consentRevision=0,
            requestId=str(uuid4()),
        ),
    )
    before = invoke("review_photo", target)
    assert before["needsReview"] and before["confirmedNames"] == ["Fixture person"]
    assert (
        before["people"][0]["reference"]
        and before["identityChoices"][0]["matchingConsent"]
    )

    def set_state(state, review):
        edit = dict(
            **target,
            imageRevision=review["imageRevision"],
            queueRevision=review["queueRevision"],
            requestId=str(uuid4()),
            disposition=state,
        )
        receipt = invoke("set_photo_review_disposition", edit, "knownfaces.label")
        assert receipt == {
            **target,
            "disposition": state,
            "needsReview": state == "restore",
            "reviewUrl": before["reviewUrl"],
            "queueRevision": review["queueRevision"] + 1,
        }
        assert (
            invoke("set_photo_review_disposition", edit, "knownfaces.label") == receipt
        )
        current = invoke("review_photo", target)
        for key in (
            "imageRevision",
            "people",
            "faces",
            "confirmedNames",
            "identityChoices",
        ):
            assert current[key] == before[key]
        return current

    with pw.sync_playwright() as w:
        browser = w.chromium.launch(
            channel=os.getenv(
                "KF_TEST_BROWSER", "msedge" if os.name == "nt" else "chrome"
            )
        )
        page = browser.new_page()
        route_browser(page, invoke, RemotePolicy.load(policy_file))
        page.goto(before["appUrl"])
        card = page.locator(".review-card")
        pw.expect(card).to_have_count(1)
        bad = set_state("bad", before)
        page.reload()
        pw.expect(page.locator("#review-empty")).to_be_visible()
        pw.expect(card).to_have_count(0)
        page.get_by_role("button", name="All photos", exact=True).click()
        pw.expect(card).to_contain_text("Marked bad")
        card.click()
        pw.expect(page).to_have_url(before["reviewUrl"])
        pw.expect(page.locator("#photo-people")).to_contain_text("Fixture person")
        set_state("restore", bad)
        page.goto(before["appUrl"])
        pw.expect(card).to_have_count(1)
        pw.expect(card).to_contain_text("Fixture person")
        browser.close()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_sparse_gallery_filter_limits_each_scan(flow):
    pw = pytest.importorskip("playwright.sync_api")
    invoke, _, _, policyfile = flow
    policy = RemotePolicy.load(policyfile)
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(
            channel=os.getenv(
                "KF_TEST_BROWSER", "msedge" if os.name == "nt" else "chrome"
            )
        )
        page = browser.new_page()
        route_browser(page, invoke, policy)
        calls = []

        def collection(route):
            cursor = route.request.url.split("needs-review")[-1].strip("/")
            position = int(cursor or "0")
            calls.append(position)
            route.fulfill(
                json={
                    "items": [
                        {
                            "confirmedNames": ["Other fixture"],
                            "cameraId": "fixture",
                            "capturedAt": "2026-01-01T00:00:00Z",
                            "snapshotId": "fixture",
                            "needsReview": True,
                        }
                    ],
                    "next": str(position + 1) if position < 4 else None,
                }
            )

        page.route("**/pages/needs-review**", collection)
        page.goto(invoke("knownfaces_app", {})["appUrl"])
        pw.expect(page.locator(".review-card")).to_have_count(1)
        page.locator("#review-filters [name=person]").fill("Rare fixture")
        page.get_by_role("button", name="Filter", exact=True).click()
        pw.expect(page.locator("#review-empty")).to_have_text(
            "No matches on these pages. Load more photos to continue."
        )
        assert calls == [0, 0, 1, 2]
        page.get_by_role("button", name="Load more photos").click()
        pw.expect(page.locator("#review-empty")).to_have_text(
            "No photos match this view."
        )
        assert calls == [0, 0, 1, 2, 3, 4]
        browser.close()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
@pytest.mark.parametrize(
    "older_match", [True, False], ids=["sparse-match", "exhausted"]
)
def test_next_photo_bounds_each_search(flow, monkeypatch, older_match):
    from datetime import UTC, datetime, timedelta

    pw = pytest.importorskip("playwright.sync_api")
    invoke, _, _, policyfile = flow
    now = datetime.now(UTC)
    photos = []
    for index in range(6):
        camera = "Wanted" if index == 0 or (index == 5 and older_match) else "Other"
        photos.append(
            invoke(
                "submit_photo",
                upload(str(index), camera)
                | {
                    "capturedAt": (now - timedelta(minutes=index)).isoformat(),
                    "recognize": False,
                },
            )
        )

    # Exercise genuine cursors and filtering with a small synthetic gallery.
    recent = photo_store.PhotoStore.recent

    def small_pages(store, actor, section, cursor=None, *, uuid_paths=False):
        return recent(
            store,
            actor,
            section,
            cursor,
            limit=1 if section == "recent" else 12,
            uuid_paths=uuid_paths,
        )

    monkeypatch.setattr(photo_store.PhotoStore, "recent", small_pages)

    with pw.sync_playwright() as w:
        browser = w.chromium.launch(
            channel=os.getenv(
                "KF_TEST_BROWSER", "msedge" if os.name == "nt" else "chrome"
            )
        )
        page = browser.new_page()
        route_browser(page, invoke, RemotePolicy.load(policyfile))
        page.goto(photos[0]["appUrl"])
        page.locator("#review-filters [name=camera]").fill("Wanted")
        page.get_by_role("button", name="Filter", exact=True).click()
        cards = page.locator(".review-card")
        pw.expect(cards).to_have_count(2 if older_match else 1)
        cards.first.click()
        pw.expect(page).to_have_url(photos[0]["reviewUrl"])
        requests = []
        page.on(
            "request",
            lambda req: (
                requests.append(req.url) if "/pages/recent/" in req.url else None
            ),
        )
        page.get_by_role("button", name="Next photo", exact=True).click()
        resume = page.get_by_role("button", name="Search older photos", exact=True)
        pw.expect(resume).to_be_enabled()
        pw.expect(page).to_have_url(photos[0]["reviewUrl"])
        assert len(requests) == 3

        resume.click()
        if older_match:
            pw.expect(page).to_have_url(photos[-1]["reviewUrl"])
        else:
            pw.expect(page.locator("#status")).to_contain_text(
                "last photo in this view"
            )
            pw.expect(page).to_have_url(photos[0]["reviewUrl"])
            pw.expect(page.locator("#next-photo")).to_be_disabled()
        assert len(requests) == len(set(requests)) == 5
        browser.close()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_filtered_next_across_pages_and_untagged_membership(flow):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    pw = pytest.importorskip("playwright.sync_api")
    invoke, _, _, policyfile = flow
    day = (datetime.now(UTC) - timedelta(days=1)).replace(hour=12)

    def submit(minute, camera="Fixture entrance", image="face"):
        return invoke(
            "submit_photo",
            upload(image, camera)
            | {
                "eventId": str(minute),
                "capturedAt": (day - timedelta(minutes=minute)).isoformat(),
                "recognize": image != "empty",
            },
        )

    first = submit(0, image="two")
    tagged = submit(1)
    invoke(
        "label_person",
        dict(
            snapshotId=tagged["snapshotId"],
            imageRevision=tagged["imageRevision"],
            personObservationId=tagged["people"][0]["personObservationId"],
            revision=0,
            ownerApproved=True,
            ownerLabel="Fixture",
        ),
    )
    bad = submit(2)
    invoke(
        "set_photo_review_disposition",
        dict(
            snapshotId=bad["snapshotId"],
            imageRevision=bad["imageRevision"],
            queueRevision=0,
            disposition="bad",
            requestId=str(uuid4()),
        ),
    )
    for minute in range(3, 15):
        submit(minute, "Other camera", "empty")
    last = submit(15)
    reviewed = submit(16)
    policy = RemotePolicy.load(policyfile)
    token = invoke.token(
        "knownfaces.photo.view knownfaces.label",
        azp=str(policy.photo_review.browser_client_id),
    )
    assert (
        invoke.http.post(
            "/v1/photo-review/" + reviewed["snapshotId"] + "/correct",
            headers={"Authorization": "Bearer " + token},
            json=dict(
                disposition="reviewed",
                imageRevision=reviewed["imageRevision"],
                revision=0,
                requestId=str(uuid4()),
            ),
        ).status_code
        == 200
    )

    with pw.sync_playwright() as w:
        browser = w.chromium.launch(
            channel=os.getenv(
                "KF_TEST_BROWSER", "msedge" if os.name == "nt" else "chrome"
            )
        )
        page = browser.new_page(timezone_id="UTC")
        route_browser(page, invoke, policy)
        page.goto(first["appUrl"])
        camera = page.locator("#review-filters [name=camera]")
        camera.fill("Entrance")
        page.locator("#review-filters [name=day]").fill(day.date().isoformat())
        page.get_by_role("button", name="Filter", exact=True).click()
        cards = page.locator(".review-card")
        pw.expect(cards).to_have_count(2)
        cards.first.click()
        pw.expect(page).to_have_url(first["reviewUrl"])
        pw.expect(
            page.locator('#photo-people button[aria-pressed="true"]')
        ).to_have_count(0)
        next_photo = page.get_by_role("button", name="Next photo")
        next_photo.click()
        pw.expect(page).to_have_url(last["reviewUrl"])
        pw.expect(
            page.locator('#photo-people button[aria-pressed="true"]')
        ).to_have_count(1)
        next_photo.click()
        pw.expect(page.locator("#status")).to_contain_text("last photo in this view")

        back = page.locator(".review-back")
        for modifier in ("metaKey", "ctrlKey"):
            assert not back.evaluate(
                """(link, modifier) => {
                const click = new MouseEvent("click", {cancelable: true, [modifier]: true});
                link.onclick(click);
                return click.defaultPrevented;
            }""",
                modifier,
            )
        back.click()
        pw.expect(camera).to_have_value("Entrance")
        page.get_by_role("button", name="Untagged", exact=True).click()
        pw.expect(cards).to_have_count(3)
        assert [a.get_attribute("href").split("/")[-1] for a in cards.all()] == [
            photo["snapshotId"] for photo in (first, last, reviewed)
        ]
        page.get_by_role("button", name="Review people").first.click()
        page.wait_for_url(first["reviewUrl"])
        page.reload()
        next_photo.click()
        pw.expect(page).to_have_url(last["reviewUrl"])
        next_photo.click()
        pw.expect(page).to_have_url(reviewed["reviewUrl"])
        next_photo.click()
        pw.expect(page.locator("#status")).to_contain_text("last photo in this view")
        browser.close()
