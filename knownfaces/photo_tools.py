"""Optional photo review workflow on the existing remote MCP transport."""

import base64
import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from mcp import types
from mcp.server.mcpserver import Context
from pydantic import StrictInt
from starlette.concurrency import run_in_threadpool

from .photo_alert import prepare
from .photo_store import PhotoStore, MAX_BASE64

AGENT_INSTRUCTIONS = """Retrieve the exact original using your source connector. Submit its bytes with a stable event ID and capture time. Never reconstruct an image or pass a media link.
After submitting the photo, for ordinary alerts call prepare_photo_alert with the event receipt time and photo availability time if known.
You own delivery. On send_once send one message with the available photo and reviewUrl using deliveryKey, then
acknowledge via photo_alert_delivery. On already_handled do not push. After a failed send, recover the saved decision
with photo_alert_delivery. Retry an uncertain send only with an idempotent notification provider using the same key.
Use your durable delivery key for the source event, including on a network error or timeout. Send urgent alarms through
your normal urgent path immediately, even if KnownFaces is offline. Never use recognition to operate a gate or an alarm.
Report model matches as suggestions, lookup failures as unavailable, and timeouts as pending. If the submitted photo shows
a person but the detector found none, say no usable face. Late results are available on request in the review app.
Labels are owner assertions. Before a label or correction, resolve the exact snapshot and selection. If ambiguous,
display preview_photo and ask which numbered person. For a missed detection use a box in the original oriented
pixel coordinates, scaling from the displayed image. Never infer consent to enroll from a request to label a person."""

SCOPES = {
    "knownfaces_app": "knownfaces.read",
    "submit_photo": "knownfaces.intake",
    "analyze_photo": "knownfaces.recognize",
    "review_photo": "knownfaces.read",
    "preview_photo": "knownfaces.read",
    "label_person": "knownfaces.label",
    "enroll_face": "knownfaces.enroll",
    "prepare_photo_alert": "knownfaces.intake",
    "photo_alert_delivery": "knownfaces.intake",
}


def register(tool, base, policy):
    settings = policy.photo_review
    store = PhotoStore(base.path, base.vision, policy)

    def actor(ctx):
        return ctx.request_context.request.state.principal.actor

    @tool("knownfaces_app")
    def app_link() -> dict[str, Any]:
        """Return the owner's KnownFaces app link and required network."""
        return {"appUrl": settings.app_origin, "networkRequirement": settings.network}

    @tool("submit_photo")
    async def submit(
        ctx: Context,
        imageBase64: str,
        eventId: str,
        capturedAt: str,
        cameraId: str = "",
        recognize: bool = True,
    ) -> dict[str, Any]:
        """Upload one JPEG or PNG as standard base64, up to 4 MiB decoded. Use the same caller-selected event ID, capture timestamp, optional source camera and original bytes for every retry. Requires intake. Comparison additionally requires recognize."""
        owner = actor(ctx)
        if not 0 < len(imageBase64) <= MAX_BASE64:
            raise ValueError("Image exceeds upload limit")
        try:
            data = base64.b64decode(imageBase64, validate=True)
        except ValueError:
            raise ValueError("Expected base64 image bytes") from None
        existing = await run_in_threadpool(
            store.save, owner, cameraId, eventId, data, capturedAt
        )
        principal = ctx.request_context.request.state.principal
        if (
            recognize
            and "knownfaces.recognize" in principal.scopes
            and policy.recognize_enabled
        ):
            if existing["status"] == "pending":
                return await run_in_threadpool(
                    store.analyze, owner, existing["snapshotId"]
                )
            return existing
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
        return dict(status="saved", **{key: existing[key] for key in keys})

    @tool("analyze_photo")
    def analyze(ctx: Context, snapshotId: UUID) -> dict[str, Any]:
        """Compare the saved photo to current consented references. Preserves observations and manual labels."""
        return store.analyze(actor(ctx), str(snapshotId))

    @tool("prepare_photo_alert")
    async def alert(
        ctx: Context,
        eventId: str,
        personVisible: bool,
        cameraId: str = "",
        urgent: bool = False,
        photoAvailableAt: str | None = None,
        eventReceivedAt: str | None = None,
    ) -> types.CallToolResult:
        """For an ordinary event call once immediately, then send the returned message/photo/review link only for send_once. Never call or wait on this tool before dispatching an urgent alert. Do not push a late result."""
        if len(cameraId) > 200 or not eventId.strip() or len(eventId) > 256:
            raise ValueError("Event or camera unavailable")
        owner = actor(ctx)
        grants = ctx.request_context.request.state.principal.scopes
        if not urgent and await asyncio.to_thread(
            store.alerted, owner, cameraId, eventId
        ):
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="Already handled")],
                structured_content={"action": "already_handled"},
            )

        def age(value):
            then = datetime.fromisoformat(value)
            if then.tzinfo is None:
                raise ValueError("Supply a timezone")
            return max(0, (datetime.now(UTC) - then).total_seconds())

        async def compare(sid):
            if not policy.recognize_enabled or "knownfaces.recognize" not in grants:
                return {"status": "failed"}
            return await asyncio.to_thread(store.analyze, owner, sid)

        async def picture(sid):
            if "knownfaces.read" in grants:
                return await asyncio.to_thread(store.read, owner, sid, True)

        async def lookup():
            return await asyncio.to_thread(
                store.previous, owner, cameraId, eventId
            ) or {"status": "pending"}

        result, image = await prepare(
            urgent=urgent,
            submit=lookup,
            analyze=compare,
            preview=picture,
            claim=lambda decision: asyncio.to_thread(
                store.claim_alert, owner, cameraId, eventId, decision
            ),
            wait=settings.recognition_wait_seconds,
            deadline=max(
                0,
                settings.alert_deadline_seconds
                - (age(eventReceivedAt) if eventReceivedAt else 0),
            ),
            visible=personVisible,
            photo_age=age(photoAvailableAt) if photoAvailableAt else None,
        )
        content = [
            types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))
        ]
        if image:
            content.append(
                types.ImageContent(
                    type="image",
                    mime_type="image/jpeg",
                    data=base64.b64encode(image).decode(),
                )
            )
        return types.CallToolResult(structured_content=result, content=content)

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
                result.update(people=[], status="failed")
        return result

    @tool("review_photo")
    def review(ctx: Context, snapshotId: UUID) -> dict[str, Any]:
        """Read authorized saved results and stable observation IDs. Boxes use EXIF-corrected source pixels [left,top,width,height]."""
        return store.read(actor(ctx), snapshotId)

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
    ) -> dict[str, Any]:
        """Save only an explicit owner label, or null to remove it. Select exactly one observation ID or pixel box. Use revision 0 for a new box. If ambiguous show preview and ask before calling."""
        return store.change(
            actor(ctx),
            str(snapshotId),
            imageRevision,
            str(personObservationId) if personObservationId else None,
            box,
            revision,
            ownerLabel,
            ownerApproved,
        )

    @tool("enroll_face")
    def enroll(
        ctx: Context,
        snapshotId: UUID,
        imageRevision: str,
        personObservationId: UUID,
        revision: int,
        ownerApproved: bool,
        subjectOptedIn: bool,
    ) -> dict[str, Any]:
        """Enroll only the selected labeled usable face after separate explicit owner approval and the person's opt-in. A label alone never supplies consent."""
        return store.change(
            actor(ctx),
            str(snapshotId),
            imageRevision,
            str(personObservationId),
            None,
            revision,
            None,
            ownerApproved,
            enroll=True,
            consent=subjectOptedIn,
        )

    return store
