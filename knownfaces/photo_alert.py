"""Prepare one notification using the receipt for an already saved photo."""

import asyncio


async def prepare(*, saved, analyze, claim, budget, visible):
    result = {"status": "pending"}
    if budget > 0:
        try:
            async with asyncio.timeout(budget):
                result = await analyze()
        except TimeoutError:
            pass
        except Exception:
            result = {"status": "failed"}
    status = result["status"]
    if visible and status == "no_person_detected":
        status = "no_usable_face"
    decision = {
        "action": "send_once",
        "useOriginalPhoto": True,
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
        },
        "people": result.get("people", []),
    }
    key = await claim(decision)
    return dict(decision, deliveryKey=key) if key else {"action": "already_handled"}
