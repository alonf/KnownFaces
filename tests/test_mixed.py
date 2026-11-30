"""Send a synthetic photo review through a real gateway to the selected home implementation."""

import http.client
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from test_ring import flow, resource, signing_key, upload  # noqa: F401

NODE = """
const http=require('node:http');
const {gateway}=require(process.argv[1]);
const edge=gateway('agent.example.invalid',true,(options,cb)=>http.request(
  {...options,hostname:'127.0.0.1',port:Number(process.argv[2])},cb),true);
edge.listen(0,'127.0.0.1',()=>console.log(edge.address().port));
"""


@pytest.fixture
def edge_get(flow):  # noqa: F811 (shared pytest fixture)
    invoke, _, _, _ = flow
    expected_home = os.environ.get("KF_TEST_HOME")
    if expected_home:
        from knownfaces import photo_store

        assert (
            Path(photo_store.__file__).resolve().parent.parent
            == Path(expected_home).resolve()
        )

    class Backend(BaseHTTPRequestHandler):
        def do_GET(self):
            reply = invoke.http.get(self.path, headers=dict(self.headers))
            self.send_response(reply.status_code)
            self.send_header(
                "Content-Type",
                reply.headers.get("content-type", "application/octet-stream"),
            )
            self.end_headers()
            self.wfile.write(reply.content)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Backend) as backend:
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        proc = subprocess.Popen(
            [
                "node",
                "-e",
                NODE,
                os.environ.get(
                    "KF_TEST_GATEWAY", str(Path("gateway/gateway.cjs").resolve())
                ),
                str(backend.server_port),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            port = int(proc.stdout.readline())

            def get(path, token=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
                try:
                    headers = {"Host": "agent.example.invalid"}
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    conn.request("GET", path, headers=headers)
                    result = conn.getresponse()
                    return result.status, result.read()
                finally:
                    conn.close()

            yield get
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            backend.shutdown()
            thread.join()


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_mixed_review(flow, edge_get):  # noqa: F811
    invoke, _, _, policy = flow
    saved = invoke("submit_photo", upload("face"))
    client = json.loads(policy.read_bytes())["photo_review"]["browser_client_id"]
    owner = invoke.token("knownfaces.photo.view", azp=client)
    other = invoke.token("knownfaces.photo.view", azp=client, oid=str(uuid4()))
    for suffix in ("", "/preview"):
        path = "/v1/photo-review/" + saved["snapshotId"] + suffix
        for token, expected in ((None, 401), (other, 401), (owner, 200)):
            status, body = edge_get(path, token)
            assert status == expected
            if status == 200 and not suffix:
                assert json.loads(body)["people"] == saved["people"]


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_mixed_pagination(flow, edge_get):  # noqa: F811
    invoke, _, store, policy = flow
    client = json.loads(policy.read_bytes())["photo_review"]["browser_client_id"]
    owner = invoke.token("knownfaces.photo.view", azp=client)
    other = invoke.token("knownfaces.photo.view", azp=client, oid=str(uuid4()))
    ids = [
        invoke("submit_photo", upload(str(i)) | {"recognize": False})["snapshotId"]
        for i in range(17)
    ]
    # All captures tie, so the last sort key is decisive. Keep one analyzed
    # photo in Recent only and expire a different photo between the two reads.
    ids.sort(reverse=True)
    with store.connection(write=True) as db:
        db.execute(
            "UPDATE ring_photos SET status='no_person_detected' WHERE id=?", (ids[0],)
        )
    wire = os.environ.get("KF_TEST_CURSOR_WIRE", "signed")
    for section in ("recent", "needs-review"):
        path = "/v1/photo-review/pages/" + section
        expected = ids if section == "recent" else ids[1:]
        status, body = edge_get(path, owner)
        assert status == 200
        page = json.loads(body)
        cursor = page["next"]
        assert [item["snapshotId"] for item in page["items"]] == expected[:12]
        if wire == "signed":
            assert cursor.startswith("v1_")
        elif wire == "legacy-anchor":
            assert cursor == expected[11]
        else:
            assert (
                wire == "signed-handle"
                and str(UUID(cursor)) == cursor
                and cursor not in ids
            )
        continuation = path + "/" + cursor
        assert edge_get(continuation)[0] == 401
        assert edge_get(continuation, other)[0] == 401
        with store.connection(write=True) as db:
            expiry = db.execute(
                "SELECT expires FROM ring_photos WHERE id=?", (ids[-1],)
            ).fetchone()[0]
            db.execute("UPDATE ring_photos SET expires='2000' WHERE id=?", (ids[-1],))
        status, body = edge_get(continuation, owner)
        assert status == 200
        second = json.loads(body)
        assert second["next"] is None
        assert [p["snapshotId"] for p in page["items"] + second["items"]] == expected[
            :-1
        ]
        with store.connection(write=True) as db:
            db.execute("UPDATE ring_photos SET expires=? WHERE id=?", (expiry, ids[-1]))
