"""Start the production Node loader on stdin and exercise the live handler switch."""

import http.client
import json
import os
import subprocess
import time
from pathlib import Path

from scripts.package_gateway import SOURCE, package


def test_loaded_gateway_trial_and_rollback(tmp_path):
    seed = package("1" * 40)
    candidate = package("2" * 40, SOURCE.read_bytes().replace(b"60000,", b"30000,"))

    def ref(pkg):
        return {"zip": pkg[1], "code": pkg[2]}

    for pkg in (seed, candidate):
        (tmp_path / (pkg[1] + ".zip")).write_bytes(pkg[0])
    shim = tmp_path / "azure-fixture.cjs"
    shim.write_text("""
const fs=require('node:fs'), http=require('node:http'), path=require('node:path');
const realListen=http.Server.prototype.listen;
http.Server.prototype.listen=function(...args){
  this.once('listening',()=>console.log(this.address().port));
  return realListen.call(this,0,'127.0.0.1');
};
const req=http.request;
http.request=(options,cb)=>req({...options,hostname:'127.0.0.1',port:1},cb);
const timer=global.setTimeout;
global.setTimeout=(fn,ms,...args)=>timer(fn,ms===10000 ? 50 : ms,...args);
global.fetch=async input=>{
  const url=new URL(input);
  if(url.hostname==='identity.invalid') return Response.json({access_token:'fixture'});
  const file=path.join(__dirname,path.basename(url.pathname));
  return fs.existsSync(file) ? new Response(fs.readFileSync(file)) : new Response(null,{status:404});
};
""")
    host = "site.azurewebsites.net"
    env = dict(
        os.environ,
        WEBSITE_HOSTNAME=host,
        KF_EDGE_STATE="production",
        KF_PACKAGE_SHA=seed[1],
        KF_GATEWAY_SHA=seed[2],
        KF_PACKAGE_URL="https://kf1234567890123.blob.core.windows.net/gateway/"
        + seed[1]
        + ".zip",
        IDENTITY_ENDPOINT="http://identity.invalid/token",
        IDENTITY_HEADER="synthetic",
    )
    proc = subprocess.Popen(
        ["node", "--require", str(shim), "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
    )
    try:
        proc.stdin.write(Path("gateway/start-private-package.cjs").read_bytes())
        proc.stdin.close()
        port = int(proc.stdout.readline())

        def observe(expected):
            for _ in range(50):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request("POST", "/mcp", headers={"Host": host})
                    if (
                        conn.getresponse().getheader("x-knownfaces-gateway-sha256")
                        == expected
                    ):
                        return
                finally:
                    conn.close()
                time.sleep(0.1)
            raise AssertionError("Live handler did not report expected verified build")

        observe(seed[2])
        record = tmp_path / (seed[1] + ".json")
        trial = dict(
            site=host,
            root=seed[1],
            good=ref(seed),
            candidate=ref(candidate),
            expires=int(time.time() * 1000) + 1600,
        )
        record.write_text(json.dumps(trial))
        observe(candidate[2])
        # No second write or healthy runner is required for expiration.
        observe(seed[2])
    finally:
        proc.terminate()
        proc.wait(timeout=10)
