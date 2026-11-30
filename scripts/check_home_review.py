"""Exercise the browser shell as the image user, or through the running guest's loopback."""

import os
import sys

ASSETS = {
    "/static/style.css": "text/css",
    "/static/app.js": "javascript",
    "/static/review-auth.js": "javascript",
    "/static/msal-browser.min.js": "javascript",
}


def check(client):
    page = client.get("/photos/auth")
    if page.status_code != 200 or 'class="remote-review"' not in page.text:
        raise SystemExit(f"Browser shell failed (HTTP {page.status_code})")
    for path, mime in ASSETS.items():
        if f'"{path}"' not in page.text:
            raise SystemExit(f"Browser shell omitted {path}")
        asset = client.get(path)
        if (
            asset.status_code != 200
            or not asset.content
            or mime not in asset.headers.get("content-type", "")
        ):
            raise SystemExit(f"Browser asset {path} failed (HTTP {asset.status_code})")
    for suffix in ("", "/preview"):
        if (
            client.get(
                "/v1/photo-review/00000000-0000-4000-8000-000000000001" + suffix
            ).status_code
            != 401
        ):
            raise SystemExit("Expected anonymous photo access to be denied")


if __name__ == "__main__":
    if os.geteuid() != 10001:
        raise SystemExit("Run the check as the KnownFaces image user")
    if sys.argv[1:] == ["--image"]:
        from types import SimpleNamespace
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from knownfaces.browser import register

        app = FastAPI()
        register(app, SimpleNamespace(photo_review=None), None, None, None)
        with TestClient(app, follow_redirects=False) as client:
            check(client)
    else:
        import json
        from urllib.parse import urlsplit
        import httpx

        with open("/policy.json", encoding="utf8") as policy:
            host = urlsplit(json.load(policy)["resource"]).netloc
        with httpx.Client(
            base_url="http://127.0.0.1:8094",
            headers={"Host": host},
            follow_redirects=False,
            trust_env=False,
            timeout=5,
        ) as client:
            check(client)
    print("Verified browser shell, four static assets and both anonymous denials")
