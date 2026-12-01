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
    origin = policy.resource.removesuffix("/mcp")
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
                if parsed.path.startswith("/v1/photo-review/pages/recent"):
                    recent_requests.append(parsed.path)
                    if len(recent_requests) == 1:
                        # Simulate a stale cursor from an earlier page response.
                        body = json.dumps(
                            res.json() | {"next": "v1_" + "A" * 107}
                        ).encode()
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
            home = invoke("knownfaces_app", {})["appUrl"]
            page.goto(saved["reviewUrl"] if mobile else home)
            if not mobile:
                page.get_by_role("link", name="Courtyard").first.wait_for()
                page.get_by_role("button", name="Review people").first.click()
                playwright.expect(page.locator("#review-home")).to_be_hidden()
                playwright.expect(page.locator("#photo-people li")).to_have_count(2)
                page.locator("#photo-people button").first.click()
                use = page.get_by_role("button", name="Use as reference", exact=True)
                playwright.expect(use).to_be_disabled()
                page.locator("#reference-opt-in").check()
                use.click()
                playwright.expect(page.locator("#status")).to_have_text(
                    "Face reference saved."
                )
                page.locator("#photo-people button").first.click()
                page.get_by_role("button", name="Remove reference", exact=True).click()
                playwright.expect(page.locator("#status")).to_contain_text(
                    "Face reference removed"
                )
                page.get_by_role("link", name="All photos", exact=False).click()
                page.get_by_role("button", name="Recent", exact=True).click()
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
            page.locator("#photo-people button").first.click()
            playwright.expect(page.locator("#wrong-match")).to_be_hidden()
            page.locator("#photo-people button").nth(1).click()
            assert page.locator("#photo-actions").is_visible()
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
            page.get_by_text("Dismissed observations", exact=False).click()
            page.get_by_role("button", name="Restore box", exact=False).click()
            playwright.expect(page.locator("#photo-people li")).to_have_count(2)
            if mobile:
                page.locator("#photo-people button").nth(1).click()
                page.locator("#photo-label input[name=ownerLabel]").fill(
                    "Fixture mobile"
                )
                create = page.get_by_role(
                    "button", name="Save tag and use face as reference", exact=True
                )
                playwright.expect(create).to_be_disabled()
                page.locator("#reference-opt-in").check()
                create.click()
                playwright.expect(page.locator("#status")).to_have_text(
                    "Face reference saved."
                )
                current = invoke("review_photo", {"snapshotId": sid})
                assert current["people"][1]["reference"]["name"] == "Fixture mobile"
                assert current["people"][0]["reference"] is None
            assert not errors
            ctx.close()
        browser.close()
