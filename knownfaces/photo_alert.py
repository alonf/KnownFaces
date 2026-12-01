"""Prepare one notification using the receipt for an already saved photo."""

import asyncio


def recognition_fields(result, visible):
    status = result["status"]
    if visible and status == "no_person_detected" and not result.get("dismissed"):
        status = "no_usable_face"
    return {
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
        "people": result.get("people", []),
        "unlinkedFaces": [
            f for f in result.get("faces", []) if not f["personObservationId"]
        ],
    }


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
    return await claim(
        {
            "action": "send_once",
            "useOriginalPhoto": True,
            **recognition_fields(result, visible),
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
        }
    )
