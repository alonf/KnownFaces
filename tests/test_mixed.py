"""Send a synthetic photo review through a real gateway to the selected home implementation."""

import http.client
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
from test_ring import flow, resource, signing_key, upload  # noqa: F401

NODE = """
const http=require('node:http');
const {gateway}=require(process.argv[1]);
const edge=gateway('agent.example.invalid',true,(options,cb)=>http.request(
  {...options,hostname:'127.0.0.1',port:Number(process.argv[2])},cb),true);
edge.listen(0,'127.0.0.1',()=>console.log(edge.address().port));
"""


@pytest.mark.parametrize("flow", ["internet"], indirect=True)
def test_mixed_review(flow):  # noqa: F811
    invoke, _, _, policy = flow
    saved = invoke("submit_photo", upload("face"))
    sid = saved["snapshotId"]
    import json

    client = json.loads(policy.read_bytes())["photo_review"]["browser_client_id"]
    scope = "knownfaces.photo.view"
    owner = invoke.token(scope, azp=client)
    other = invoke.token(scope, azp=client, oid=str(uuid4()))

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
            for suffix in ("", "/preview"):
                for token, status in ((None, 401), (other, 401), (owner, 200)):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
                    try:
                        headers = {"Host": "agent.example.invalid"}
                        if token:
                            headers["Authorization"] = "Bearer " + token
                        conn.request(
                            "GET", "/v1/photo-review/" + sid + suffix, headers=headers
                        )
                        result = conn.getresponse()
                        assert result.status == status
                        if status == 200 and not suffix:
                            assert (
                                json.loads(result.read())["people"] == saved["people"]
                            )
                    finally:
                        conn.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            backend.shutdown()
            thread.join()
