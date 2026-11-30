"""Authenticated photo review through the outbound relay."""

import re
from pathlib import Path
from uuid import UUID

import jwt
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .photo_store import owner_id
from .store import Conflict, Missing

STATIC = Path(__file__).parent / "static"
UUID_PATH = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
ROUTE = re.compile(
    rf"/photos(?:/(?:auth|config|{UUID_PATH}))?|/static/(?:app\.js|review-auth\.js|msal-browser\.min\.js|style\.css)|/v1/photo-review/{UUID_PATH}(?:/preview)?"
)
SCOPE = "knownfaces.photo.view"
LABEL_SCOPE = "knownfaces.label"
LABEL_ROUTE = re.compile(rf"/v1/photo-review/{UUID_PATH}/label")


class LabelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    imageRevision: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: StrictInt = Field(ge=0)
    ownerLabel: str = Field(min_length=1, max_length=200)
    personObservationId: UUID | None = None
    box: list[StrictInt] | None = Field(default=None, min_length=4, max_length=4)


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
            "labelScope": policy.scope_uri(LABEL_SCOPE)
            if "label" in review.permissions
            else None,
        }

    @app.get("/static/{name}")
    def asset(name: str):
        if name not in {"style.css", "app.js", "review-auth.js", "msal-browser.min.js"}:
            return Response(status_code=404)
        return FileResponse(STATIC / name)

    async def authorized(request):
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
        return principal

    def can_label(principal):
        return "label" in review.permissions and LABEL_SCOPE in principal.scopes

    @app.get("/v1/photo-review/{sid:uuid}")
    @app.get("/v1/photo-review/{sid:uuid}/preview")
    async def snapshot(sid: UUID, request: Request):
        principal = await authorized(request)
        if isinstance(principal, Response):
            return principal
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
            else JSONResponse(dict(result, canLabel=can_label(principal)))
        )

    @app.post("/v1/photo-review/{sid:uuid}/label")
    async def save_label(sid: UUID, request: Request):
        principal = await authorized(request)
        if isinstance(principal, Response):
            return principal
        if not can_label(principal):
            await run_in_threadpool(audit, principal.actor, "browser_label", "denied")
            return Response(status_code=403)
        if request.headers.get("origin") not in (None, review.app_origin):
            return Response(status_code=403)
        if (
            request.headers.get("content-type", "").split(";")[0].lower()
            != "application/json"
        ):
            return Response(status_code=415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 8192:
                return Response(status_code=413)
            body.extend(chunk)
        try:
            edit = LabelSelection.model_validate_json(body)
            result = await run_in_threadpool(
                store.change,
                owner_id(policy),
                str(sid),
                edit.imageRevision,
                str(edit.personObservationId) if edit.personObservationId else None,
                edit.box,
                edit.revision,
                edit.ownerLabel,
                True,
            )
        except Missing:
            return Response(status_code=404)
        except Conflict:
            return Response(status_code=409)
        except ValueError:
            return Response(status_code=422)
        await run_in_threadpool(audit, principal.actor, "browser_label", "ok")
        return JSONResponse(dict(result, canLabel=True))
