"""Prepare one ordinary notification. The invoking agent owns push delivery."""

import asyncio
import time


async def prepare(
    *, urgent, submit, analyze, preview, claim, wait, deadline, visible, photo_age=None
):
    if urgent:
        return {"action": "send_urgent_immediately"}, None
    stop = time.monotonic() + deadline
    photo_stop = (
        time.monotonic() + max(0, wait - photo_age) if photo_age is not None else None
    )
    if photo_stop is not None:
        stop = min(stop, photo_stop)
    saved = {}
    image = None
    result = {"status": "pending"}
    try:
        async with asyncio.timeout_at(
            asyncio.get_running_loop().time() + max(0, stop - time.monotonic())
        ):
            while True:
                saved = await submit()
                if saved.get("snapshotId") or saved.get("status") == "failed":
                    break
                await asyncio.sleep(min(10, max(0, stop - time.monotonic())))
            if saved.get("snapshotId"):
                async with asyncio.timeout(min(wait, max(0, stop - time.monotonic()))):
                    # Obtain the photo first so a slow recognizer cannot discard it.
                    image = await preview(saved["snapshotId"])
                    result = await analyze(saved["snapshotId"])
            else:
                result = {"status": "failed"}
    except TimeoutError:
        pass
    except Exception:
        result = {"status": "failed"}
    status = result["status"]
    if visible and status == "no_person_detected":
        status = "no_usable_face"
    decision = {
        "action": "send_once",
        "status": status,
        **{
            k: saved[k]
            for k in (
                "snapshotId",
                "reviewUrl",
                "appUrl",
                "networkRequirement",
                "cameraId",
                "eventId",
            )
            if k in saved
        },
        "people": result.get("people", []),
    }
    key = await claim(decision)
    if not key:
        return {"action": "already_handled"}, None
    return dict(decision, deliveryKey=key), image
