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
    if visible and status == "no_person_detected" and not result.get("dismissed"):
        status = "no_usable_face"
    decision = {
        "action": "send_once",
        "useOriginalPhoto": True,
        "status": status,
        "description": {
            "match": "Matched",
            "possible_body": "Possible body match · confirm in private review",
            "confirmed": "Confirmed by you",
            "no_match": "Unknown",
            "no_usable_face": "No usable face",
            "no_person_detected": "No person detected",
            "pending": "Recognition unavailable",
            "failed": "Recognition unavailable",
        }[status],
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
        "unlinkedFaces": [
            f for f in result.get("faces", []) if not f["personObservationId"]
        ],
    }
    key = await claim(decision)
    return dict(decision, deliveryKey=key) if key else {"action": "already_handled"}
