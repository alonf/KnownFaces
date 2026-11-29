"""Read-only projection of the existing snapshot screen through the outbound relay."""

import re
from pathlib import Path
from uuid import UUID

import jwt
from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .photo_store import owner_id
from .store import Missing

STATIC = Path(__file__).parent / "static"
UUID_PATH = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
ROUTE = re.compile(
    rf"/photos(?:/(?:auth|config|{UUID_PATH}))?|/static/(?:app\.js|review-auth\.js|msal-browser\.min\.js|style\.css)|/v1/photo-review/{UUID_PATH}(?:/preview)?"
)
SCOPE = "knownfaces.photo.view"


def register(app, policy, store, verifier, audit):
    review = policy.photo_review

    @app.get("/photos")
    @app.get("/photos/auth")
    @app.get("/photos/{sid:uuid}")
    def page():
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html.replace("<body>", '<body class="remote-review">').replace(
                '<script src="/static/app.js"',
                '<script src="/static/msal-browser.min.js" defer></script><script src="/static/review-auth.js" defer></script><script src="/static/app.js"',
            )
        )

    @app.get("/photos/config")
    def config():
        return {
            "clientId": str(review.browser_client_id),
            "authority": policy.issuer.removesuffix("/v2.0"),
            "scope": policy.scope_uri(SCOPE),
        }

    @app.get("/static/{name}")
    def asset(name: str):
        if name not in {"style.css", "app.js", "review-auth.js", "msal-browser.min.js"}:
            return Response(status_code=404)
        return FileResponse(STATIC / name)

    @app.get("/v1/photo-review/{sid:uuid}")
    @app.get("/v1/photo-review/{sid:uuid}/preview")
    async def snapshot(sid: UUID, request: Request):
        headers = request.headers.getlist("authorization")
        scheme, _, token = (headers[0] if len(headers) == 1 else "").partition(" ")
        try:
            if scheme.lower() != "bearer" or not 0 < len(token) <= 16384:
                raise jwt.InvalidTokenError()
            principal = await run_in_threadpool(
                verifier.verify, token, client_id=review.browser_client_id
            )
        except jwt.PyJWKClientConnectionError:
            return Response(status_code=503)
        except (jwt.PyJWTError, TypeError, ValueError):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        if SCOPE not in principal.scopes:
            return Response(status_code=403)
        preview = request.url.path.endswith("/preview")
        try:
            result = await run_in_threadpool(store.read, owner_id(policy), sid, preview)
        except Missing:
            return Response(status_code=404)
        await run_in_threadpool(
            audit,
            principal.actor,
            "browser_preview" if preview else "browser_review",
            "ok",
        )
        return (
            Response(result, media_type="image/jpeg")
            if preview
            else JSONResponse(result)
        )
