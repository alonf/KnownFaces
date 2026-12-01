"""Authenticated photo review through the outbound relay."""

import re
import json
from pathlib import Path
from uuid import UUID
from typing import Literal

import jwt
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictBool
from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .photo_store import CURSOR_PATH, owner_id
from .store import Conflict, Missing

STATIC = Path(__file__).parent / "static"
UUID_PATH = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
ROUTE = re.compile(
    rf"/photos(?:/(?:auth|config|{UUID_PATH}))?|/static/(?:app\.js|review-auth\.js|msal-browser\.min\.js|style\.css)|/v1/photo-review/(?:{UUID_PATH}(?:/preview)?|pages/(?:recent|needs-review)(?:/(?:{UUID_PATH}|{CURSOR_PATH}))?)"
)
SCOPE = "knownfaces.photo.view"
LABEL_SCOPE = "knownfaces.label"
WRITE_ROUTE = re.compile(rf"/v1/photo-review/{UUID_PATH}/(?:label|correct|reference)")


class LabelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    imageRevision: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: StrictInt = Field(ge=0)
    identityId: UUID | None = None
    ownerLabel: str = Field(min_length=1, max_length=200)
    faceId: UUID | None = None
    requestId: UUID | None = None
    personObservationId: UUID | None = None
    matchingConsent: StrictBool | None = None
    consentRevision: StrictInt | None = Field(default=None, ge=0)
    faceBox: list[StrictInt] | None = Field(default=None, min_length=4, max_length=4)
    box: list[StrictInt] | None = Field(default=None, min_length=4, max_length=4)


class ReferenceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    imageRevision: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: StrictInt = Field(ge=0)
    faceId: UUID
    referenceAction: Literal["add", "remove"]
    ownerApproved: StrictBool
    subjectOptedIn: StrictBool = False
    ownerLabel: str | None = Field(default=None, min_length=1, max_length=200)
    requestId: UUID


class QueueSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    imageRevision: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: StrictInt = Field(ge=0)
    disposition: Literal["bad", "empty", "reviewed", "restore"]
    requestId: UUID


class Correction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    imageRevision: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: StrictInt = Field(ge=0)
    action: Literal["reject", "dismiss", "undo"]
    targetId: UUID
    requestId: UUID
    candidateId: UUID | None = None
    replacementName: str | None = Field(default=None, max_length=200)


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
            "enrollScope": policy.scope_uri("knownfaces.enroll")
            if "enroll" in review.permissions
            else None,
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

    @app.get("/v1/photo-review/pages/{section}")
    @app.get("/v1/photo-review/pages/{section}/{cursor}")
    async def photos(section: str, request: Request, cursor: str | None = None):
        principal = await authorized(request)
        if isinstance(principal, Response):
            return principal
        try:
            result = await run_in_threadpool(
                store.recent,
                owner_id(policy),
                section,
                cursor,
                uuid_paths=request.headers.get("x-knownfaces-cursor-format") != "v1",
            )
        except Missing:
            return Response(status_code=404)
        except ValueError:
            return Response(status_code=422)
        await run_in_threadpool(audit, principal.actor, "browser_photos", "ok")
        return result

    @app.get("/v1/photo-review/{sid:uuid}")
    @app.get("/v1/photo-review/{sid:uuid}/preview")
    async def snapshot(sid: UUID, request: Request):
        principal = await authorized(request)
        if isinstance(principal, Response):
            return principal
        preview = request.url.path.endswith("/preview")
        try:
            result = await run_in_threadpool(
                store.read, owner_id(policy), sid, preview, clean=True
            )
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
            else JSONResponse(
                dict(result, **review_capabilities(store, principal.scopes))
            )
        )

    @app.post("/v1/photo-review/{sid:uuid}/reference")
    @app.post("/v1/photo-review/{sid:uuid}/correct")
    @app.post("/v1/photo-review/{sid:uuid}/label")
    async def save_label(sid: UUID, request: Request):
        principal = await authorized(request)
        if isinstance(principal, Response):
            return principal
        reference = request.url.path.endswith("/reference")
        required = "knownfaces.enroll" if reference else LABEL_SCOPE
        if required not in (policy.enabled_scopes & set(principal.scopes)):
            await run_in_threadpool(
                audit,
                principal.actor,
                "browser_reference" if reference else "browser_label",
                "denied",
            )
            return Response(status_code=403)
        if request.headers.get("origin") not in (None, review.app_origin):
            return Response(status_code=403)
        response = await write_review(
            store, owner_id(policy), sid, request, principal.scopes
        )
        operation = (
            "browser_reference"
            if reference
            else "browser_correct"
            if request.url.path.endswith("/correct")
            else "browser_label"
        )
        await run_in_threadpool(
            audit,
            principal.actor,
            operation,
            "ok" if response.status_code == 200 else "error",
        )
        return response


def review_capabilities(store, scopes):
    allowed = store.policy.enabled_scopes & set(scopes)
    return dict(
        identityChoices=store.participant_choices(owner_id(store.policy))
        if LABEL_SCOPE in allowed
        else [],
        canLabel=LABEL_SCOPE in allowed,
        canEnroll="knownfaces.enroll" in allowed,
    )


async def write_review(store, actor, sid, request, scopes):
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
        if request.url.path.endswith("/reference"):
            selection = ReferenceSelection.model_validate_json(body)
            result = await run_in_threadpool(
                store.reference,
                actor,
                scopes,
                str(sid),
                selection.imageRevision,
                str(selection.faceId),
                selection.revision,
                selection.referenceAction,
                selection.ownerApproved,
                selection.subjectOptedIn,
                selection.ownerLabel,
                str(selection.requestId),
            )
            return JSONResponse(dict(result, **review_capabilities(store, scopes)))
        if request.url.path.endswith("/correct"):
            payload = json.loads(body)
            if isinstance(payload, dict) and "disposition" in payload:
                queue = QueueSelection.model_validate(payload)
                result = await run_in_threadpool(
                    store.set_queue,
                    actor,
                    str(sid),
                    queue.imageRevision,
                    queue.revision,
                    queue.disposition,
                    str(queue.requestId),
                )
                return JSONResponse(dict(result, **review_capabilities(store, scopes)))
            change = Correction.model_validate(payload)
            result = await run_in_threadpool(
                store.edit,
                actor,
                str(sid),
                change.imageRevision,
                str(change.targetId),
                change.revision,
                change.action,
                True,
                name=change.replacementName,
                candidate=str(change.candidateId) if change.candidateId else None,
                request_id=str(change.requestId),
            )
            return JSONResponse(dict(result, **review_capabilities(store, scopes)))
        edit = LabelSelection.model_validate_json(body)
        if edit.faceId and edit.personObservationId:
            raise ValueError("Select one target")
        target = edit.personObservationId or edit.faceId
        result = await run_in_threadpool(
            store.change,
            actor,
            str(sid),
            edit.imageRevision,
            str(target) if target else None,
            edit.box,
            edit.revision,
            edit.ownerLabel,
            True,
            consent=edit.matchingConsent,
            consent_revision=edit.consentRevision,
            scopes=scopes,
            face_box=edit.faceBox,
            identity_id=str(edit.identityId) if edit.identityId else None,
            request_id=str(edit.requestId) if edit.requestId else None,
        )
    except Missing:
        return Response(status_code=404)
    except PermissionError:
        return Response(status_code=403)
    except Conflict as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    except ValueError:
        return Response(status_code=422)
    return JSONResponse(dict(result, **review_capabilities(store, scopes)))
