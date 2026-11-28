"""Receive one authenticated Ring event photo. No network target comes from a tool argument."""

import asyncio
import http.client
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

MAX_PHOTO = 4 * 1024 * 1024
TOKEN_PATH = Path("/run/secrets/ring-receiver-token")


async def request_share(origin, headers, arguments):
    async with httpx2.AsyncClient(
        headers=headers, trust_env=False, follow_redirects=False
    ) as http:
        # The bridge can include a 1 MiB photo as base64 alongside the item grant.
        transport = streamable_http_client(
            origin + "/mcp/media", http_client=http, max_sse_event_size=2 * 1024 * 1024
        )
        async with Client(transport) as client:
            reply = await client.call_tool("share_event_media", arguments)
    if reply.is_error:
        raise ValueError("Ring handoff denied")
    return reply.structured_content["data"]


def download(url, headers):
    # http.client performs no redirect handling and does not log the request URI.
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=5)
    try:
        conn.request("GET", url.path + "?" + url.query, headers=headers)
        reply = conn.getresponse()
        length = int(reply.getheader("content-length", "0"))
        if (
            reply.status != 200
            or reply.getheader("content-type") != "image/jpeg"
            or not 0 < length <= MAX_PHOTO
            or reply.getheader("content-encoding", "identity") != "identity"
        ):
            raise ValueError("Invalid Ring response")
        data = reply.read(length + 1)
        if len(data) != length:
            raise ValueError("Incomplete Ring response")
        return data
    finally:
        conn.close()


async def receive(policy, camera, event):
    location = policy.cameras.get(camera)
    if not location or not 0 < len(event) <= 256:
        raise ValueError("Event or camera unavailable")
    arguments = dict(
        location_id=location,
        device_id=camera,
        event_id=event,
        receiver_id=policy.receiver_id,
        kind="photo",
    )
    try:
        async with asyncio.timeout(16):
            token = TOKEN_PATH.read_text().strip()
            if not token or len(token) > 16384:
                raise ValueError()
            headers = {"Authorization": "Bearer " + token}
            item = await request_share(policy.bridge_origin, headers, arguments)
            if any(
                item[k] != arguments[k]
                for k in ("location_id", "device_id", "event_id")
            ):
                raise ValueError()
            if item["status"] == "pending":
                return None
            if (
                item["status"] != "ready"
                or item["source"] != "event"
                or item["mime_type"] != "image/jpeg"
                or datetime.fromisoformat(item["expires_at"]) <= datetime.now(UTC)
            ):
                raise ValueError()
            url = urlsplit(item["uri"])
            if (
                url.scheme + "://" + url.netloc != policy.bridge_origin
                or url.path != "/media/items/" + str(UUID(item["item_id"]))
                or url.fragment
                or not re.fullmatch(r"grant=[A-Za-z0-9_-]{43}", url.query)
            ):
                raise ValueError()
            # Redeem the grant even when the bridge supplies inline content: a withdrawn
            # receiver or grant must fail before we commit any original to disk.
            data = await asyncio.to_thread(download, url, headers)
            if datetime.fromisoformat(item["expires_at"]) <= datetime.now(UTC):
                raise ValueError()
            return data, item["captured_at"]
    except TimeoutError:
        return None
    except Exception:
        # Upstream exceptions can contain the grant URL. Do not propagate or log them.
        raise ValueError("Ring photo unavailable") from None
