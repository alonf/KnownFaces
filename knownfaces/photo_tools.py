"""Optional photo review workflow on the existing remote MCP transport."""

import base64
import asyncio
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from mcp import types
from mcp.server.mcpserver.exceptions import ToolError
from .store import Conflict
from mcp.server.mcpserver import Context
from pydantic import StrictBool, StrictInt
from starlette.concurrency import run_in_threadpool

from . import photo_jobs
from .photo_alert import prepare
from .photo_store import PhotoStore, MAX_BASE64

AGENT_INSTRUCTIONS = """Retrieve the exact original using your source connector. Submit its bytes with a stable event ID and capture time. Never reconstruct an image or pass a media link.
For ordinary alerts first call submit_photo with recognize=false. Keep the original image and returned receipt. Then call prepare_photo_alert with its snapshotId, the original event receipt time and photo availability time. On timeout use the saved reviewUrl and original image for the single notification.
You own delivery. On send_once send one message with the available photo and reviewUrl using deliveryKey, then
acknowledge via photo_alert_delivery. On already_handled do not push. After a failed send, recover the saved decision
with photo_alert_delivery. Retry an uncertain send only with an idempotent notification provider using the same key.
Use your durable delivery key for the source event, including on a network error or timeout. Send urgent alarms through
your normal urgent path immediately, even if KnownFaces is offline. Never use recognition to operate a gate or an alarm.
Report model matches as suggestions, lookup failures as unavailable, and timeouts as pending. If the submitted photo shows
a person but the detector found none, say the detector missed the person. Late results are available on request in the review app.
For an explicit request to skip a whole photo as bad or restore it, use set_photo_review_disposition on the exact snapshot. If the photo or the meaning of "skip" is ambiguous, clarify before changing anything.
For identification, send only the exact event JPEG if useful. Report each effective identity by its name, no_match as Unknown, no_usable_face as No usable face, pending as Waiting for analysis, not_run as Recognition not run, and failed as Analysis failed. Include unlinked faces once. Use correct_photo_observation for a wrong candidate, a non-person detection, or undo. Name a replacement only when the owner supplied it. Labels are owner assertions. Before a label or correction, resolve the exact snapshot and selection. If ambiguous,
display preview_photo and ask which numbered person. For a missed detection use a box in the original oriented
pixel coordinates, scaling from the displayed image. On label_person relay the owner-supplied name. Only pass matchingConsent when the owner explicitly records or withdraws agreement to both face and body matching. Omit it otherwise. Never infer consent. Report possible_body only as Possible match: [name] · body in the owner’s private review; it is not a confirmed sighting."""

SCOPES = {
    "knownfaces_app": "knownfaces.read",
    "submit_photo": "knownfaces.intake",
    "analyze_photo": "knownfaces.recognize",
    "review_photo": "knownfaces.read",
    "preview_photo": "knownfaces.read",
    "set_photo_review_disposition": "knownfaces.label",
    "label_person": "knownfaces.label",
    "correct_photo_observation": "knownfaces.label",
    "enroll_face": "knownfaces.enroll",
    "remove_face_reference": "knownfaces.enroll",
    "prepare_photo_alert": "knownfaces.intake",
    "photo_alert_delivery": "knownfaces.intake",
}


def register(tool, base, policy):
    settings = policy.photo_review
    store = PhotoStore(base.path, base.vision, policy)

    store.worker = photo_jobs.AnalysisWorker(store)

    def denied_reason(ctx):
        if not policy.recognize_enabled:
            return "disabled"
        if (
            "knownfaces.recognize"
            not in ctx.request_context.request.state.principal.scopes
        ):
            return "unauthorized"

    def actor(ctx):
        return ctx.request_context.request.state.principal.actor

    @tool("knownfaces_app")
    def app_link() -> dict[str, Any]:
        """Return the owner's KnownFaces app link and required network."""
        return {
            "appUrl": settings.app_origin + "/photos",
            "networkRequirement": settings.network,
        }

    @tool("submit_photo")
    async def submit(
        ctx: Context,
        imageBase64: str,
        eventId: str,
        capturedAt: str,
        cameraId: str = "",
        recognize: bool = True,
    ) -> dict[str, Any]:
        """For an ordinary notification set recognize=false first and retain the original and receipt. Upload one JPEG or PNG as standard base64, up to 4 MiB decoded. Use the same caller-selected event ID, capture timestamp, optional source camera and original bytes for every retry. Requires intake. Comparison additionally requires recognize."""
        owner = actor(ctx)
        if not 0 < len(imageBase64) <= MAX_BASE64:
            raise ValueError("Image exceeds upload limit")
        try:
            data = base64.b64decode(imageBase64, validate=True)
        except ValueError:
            raise ValueError("Expected base64 image bytes") from None
        reason = denied_reason(ctx)
        # An authorized upload starts analysis now. The agent usually prepares
        # its alert after the event deadline, so waiting until then is too late.
        queued = not reason and (recognize or settings.analyze_on_save)
        existing = await run_in_threadpool(
            store.save,
            owner,
            cameraId,
            eventId,
            data,
            capturedAt,
            recognize=recognize or queued,
            reason=reason,
        )
        sid = existing["snapshotId"]
        photo_jobs.trace(
            "submitted",
            sid,
            eventId,
            requested=recognize,
            reason=reason
            if recognize
            else "analyze_on_save"
            if queued
            else "save_only",
        )
        if queued:
            store.worker.wake.set()
        if recognize and not reason:
            return await store.worker.result(owner, sid)
        keys = (
            "snapshotId",
            "cameraId",
            "eventId",
            "capturedAt",
            "imageRevision",
            "width",
            "height",
            "appUrl",
            "reviewUrl",
            "networkRequirement",
        )
        return dict(
            status="saved",
            analysis=existing["analysis"],
            **{key: existing[key] for key in keys},
        )

    @tool("analyze_photo")
    async def analyze(ctx: Context, snapshotId: UUID) -> dict[str, Any]:
        """Compare the saved photo to current consented references. Preserves observations and manual labels."""
        owner, sid = actor(ctx), str(snapshotId)
        await asyncio.to_thread(store.request_analysis, owner, sid, reanalyze=True)
        return await store.worker.result(owner, sid)

    @tool("prepare_photo_alert")
    async def alert(
        ctx: Context,
        personVisible: bool,
        snapshotId: UUID | None = None,
        urgent: bool = False,
        photoAvailableAt: str | None = None,
        eventReceivedAt: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch urgent alerts immediately outside this tool. For ordinary events call only after submit_photo(recognize=false) succeeds. Pass the receipt's snapshotId and original timestamps. On send_once attach the retained source image and reviewUrl even on timeout."""
        if urgent:
            return {"action": "send_urgent_immediately"}
        if not snapshotId or not photoAvailableAt or not eventReceivedAt:
            raise ValueError(
                "First submit the photo with recognize=false, then supply its snapshotId and both alert timestamps"
            )
        owner = actor(ctx)
        saved = await asyncio.to_thread(store.read, owner, snapshotId)
        camera, event = saved["cameraId"], saved["eventId"]
        if await asyncio.to_thread(store.alerted, owner, camera, event):
            return {"action": "already_handled"}

        def age(value):
            then = datetime.fromisoformat(value)
            if then.tzinfo is None:
                raise ValueError("Supply a timezone")
            return max(0, (datetime.now(UTC) - then).total_seconds())

        # Validate both timestamps before committing a recognition request.
        photo_age, event_age = age(photoAvailableAt), age(eventReceivedAt)
        reason = denied_reason(ctx)
        saved = await asyncio.to_thread(
            store.request_analysis, owner, str(snapshotId), reason
        )
        if not reason:
            store.worker.wake.set()
        budget = min(
            settings.recognition_wait_seconds - age(photoAvailableAt),
            settings.alert_deadline_seconds - age(eventReceivedAt),
        )
        photo_jobs.trace(
            "prepare_alert",
            str(snapshotId),
            event,
            photoAgeSeconds=round(photo_age, 3),
            eventAgeSeconds=round(event_age, 3),
            remainingSeconds=round(budget, 3),
            reason=reason,
            recognizeEnabled=policy.recognize_enabled,
        )
        return await prepare(
            saved=saved,
            analyze=lambda: store.worker.result(owner, str(snapshotId)),
            reason=reason,
            claim=lambda decision: asyncio.to_thread(
                store.claim_alert, owner, camera, event, decision, visible=personVisible
            ),
            budget=budget,
            visible=personVisible,
        )

    @tool("photo_alert_delivery")
    def delivery(
        ctx: Context, eventId: str, delivered: bool, cameraId: str = ""
    ) -> dict[str, Any]:
        """Acknowledge a successful push or recover its original decision after a delivery failure. Reuse the identical delivery key. Never push a late recognition update."""
        result = store.delivery(actor(ctx), cameraId, eventId, delivered)
        if (
            "knownfaces.recognize"
            not in ctx.request_context.request.state.principal.scopes
            or not policy.recognize_enabled
        ):
            if "people" in result:
                result.update(
                    people=[],
                    unlinkedFaces=[],
                    status="failed",
                    description="Recognition unavailable",
                )
        return result

    @tool("review_photo")
    def review(ctx: Context, snapshotId: UUID) -> dict[str, Any]:
        """Read authorized saved results and stable observation IDs. Boxes use EXIF-corrected source pixels [left,top,width,height]."""
        result = store.read(actor(ctx), snapshotId)
        if "knownfaces.label" in (
            set(ctx.request_context.request.state.principal.scopes)
            & policy.enabled_scopes
        ):
            result["identityChoices"] = store.participant_choices(actor(ctx))
        return result

    @tool("set_photo_review_disposition")
    def set_photo_review_disposition(
        ctx: Context,
        snapshotId: UUID,
        disposition: Literal["bad", "restore"],
        imageRevision: str,
        queueRevision: StrictInt,
        requestId: UUID,
    ) -> dict[str, Any]:
        """Only on the owner's explicit instruction for this exact photo, use bad to skip the whole photo in Needs review, or restore to return it. If 'skip' could refer to one person, ask which they mean first. Use imageRevision and queueRevision from review_photo and one requestId per decision. Retry with identical arguments. On a revision conflict, refresh the photo before making a new decision. Returns the current queue state and review link."""
        try:
            record = store.set_queue(
                actor(ctx),
                str(snapshotId),
                imageRevision,
                queueRevision,
                disposition,
                str(requestId),
            )
        except Conflict as exc:
            raise ToolError(str(exc)) from exc
        return {
            key: record[key]
            for key in (
                "snapshotId",
                "disposition",
                "queueRevision",
                "needsReview",
                "reviewUrl",
            )
        }

    @tool("preview_photo")
    def preview(
        ctx: Context,
        snapshotId: UUID,
        candidateBoxes: list[list[StrictInt]] | None = None,
        imageRevision: str | None = None,
    ) -> types.ImageContent:
        """Show numbered observations. For missed detections supply candidate boxes in original pixels and the current imageRevision; A-H are temporary choices. Ask the owner which target they mean before saving."""
        data = store.read(
            actor(ctx),
            snapshotId,
            preview=True,
            candidates=candidateBoxes or (),
            image_revision=imageRevision,
        )
        return types.ImageContent(
            type="image", mime_type="image/jpeg", data=base64.b64encode(data).decode()
        )

    @tool("label_person")
    def change(
        ctx: Context,
        snapshotId: UUID,
        imageRevision: str,
        revision: int,
        ownerApproved: bool,
        ownerLabel: str | None,
        personObservationId: UUID | None = None,
        box: list[StrictInt] | None = None,
        faceId: UUID | None = None,
        requestId: UUID | None = None,
        identityId: UUID | None = None,
        faceBox: list[StrictInt] | None = None,
        matchingConsent: StrictBool | None = None,
        consentRevision: StrictInt | None = None,
    ) -> dict[str, Any]:
        """Save tag for one selected person. Optionally adjust their box or select an existing identityId. Use faceBox for a selected face and box for a body, in original oriented pixels. Relay only the supplied name. Use matchingConsent true for explicit agreement to both matching types or false for explicit withdrawal. Omit to preserve consent. For a consent change use consentRevision from review_photo identityChoices (0 for a new person), enrollment access, and a stable requestId. If consent changed, refresh and ask the owner before making a new decision. Use revision 0 for a new box. Ask if ambiguous."""
        if faceId and personObservationId:
            raise ValueError("Select one person or unlinked face")
        target = personObservationId or faceId
        try:
            return store.change(
                actor(ctx),
                str(snapshotId),
                imageRevision,
                str(target) if target else None,
                box,
                revision,
                ownerLabel,
                ownerApproved,
                request_id=str(requestId) if requestId else None,
                scopes=ctx.request_context.request.state.principal.scopes,
                consent=matchingConsent,
                consent_revision=consentRevision,
                face_box=faceBox,
                identity_id=str(identityId) if identityId else None,
            )
        except Conflict as exc:
            raise ToolError(str(exc)) from exc

    @tool("correct_photo_observation")
    def correct(
        ctx: Context,
        snapshotId: UUID,
        imageRevision: str,
        targetId: UUID,
        revision: StrictInt,
        action: Literal["reject", "dismiss", "undo"],
        ownerApproved: bool,
        requestId: UUID,
        candidateId: UUID | None = None,
        replacementName: str | None = None,
    ) -> dict[str, Any]:
        """Reject the displayed model candidate (pass its candidateId and optional owner-provided replacementName), dismiss a non-person detection, or undo the latest edit. Undo restores a journaled region without re-enrolling removed references or changing current consent. Use a personObservationId or an unlinked faceId as targetId. Read the exact snapshot first and ask only when ambiguous. Repeat an identical request with the same requestId."""
        return store.edit(
            actor(ctx),
            str(snapshotId),
            imageRevision,
            str(targetId),
            revision,
            action,
            ownerApproved,
            name=replacementName,
            candidate=str(candidateId) if candidateId else None,
            request_id=str(requestId),
        )

    @tool("enroll_face")
    def enroll(
        ctx: Context,
        snapshotId: UUID,
        imageRevision: str,
        revision: StrictInt,
        ownerApproved: StrictBool,
        subjectOptedIn: StrictBool,
        personObservationId: UUID | None = None,
        faceId: UUID | None = None,
        ownerLabel: str | None = None,
        requestId: UUID | None = None,
    ) -> dict[str, Any]:
        """Use the exact saved face as a reference after subject opt-in and explicit owner approval. Select one person or face. An optional ownerLabel saves a tag atomically and also requires the label grant. Reuse requestId on retry."""
        if bool(personObservationId) == bool(faceId):
            raise ValueError("Select exactly one person or face")
        return store.reference(
            actor(ctx),
            ctx.request_context.request.state.principal.scopes,
            str(snapshotId),
            imageRevision,
            str(personObservationId or faceId),
            revision,
            "add",
            ownerApproved,
            subjectOptedIn,
            ownerLabel,
            str(requestId) if requestId else None,
            by_face=faceId is not None,
        )

    @tool("remove_face_reference")
    def remove_reference(
        ctx: Context,
        snapshotId: UUID,
        imageRevision: str,
        faceId: UUID,
        revision: StrictInt,
        ownerApproved: StrictBool,
        requestId: UUID,
    ) -> dict[str, Any]:
        """Remove only this saved face's reference from future matching. The photo and tag remain. Reuse requestId on retry."""
        return store.reference(
            actor(ctx),
            ctx.request_context.request.state.principal.scopes,
            str(snapshotId),
            imageRevision,
            str(faceId),
            revision,
            "remove",
            ownerApproved,
            request_id=str(requestId),
        )

    return store
