"""Verify GitHub's read-only identity jobs before a protected production operation."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from scripts.azure_release import digest


def check(manifest, env, api):
    sha = env["GITHUB_SHA"]
    if digest(manifest) != env["APPROVED_DIGEST"] or manifest.get("commit") != sha:
        raise SystemExit("Reviewed manifest digest or commit mismatch")

    operation = env["OPERATION"]
    if operation == "publish-gateway":
        if manifest["state"] == "blocked":
            return
        if manifest["state"] != "production-blocked":
            raise SystemExit("Publication requires a reviewed blocked manifest")
    elif operation not in {"block-production", "activate-production"}:
        return

    run_id = env.get("IDENTITY_RUN", "")
    if not re.fullmatch(r"[0-9]+", run_id):
        raise SystemExit("Production requires an identity_run")
    path = f"repos/{env['GITHUB_REPOSITORY']}/actions/runs/{run_id}"
    run = api(path)
    expected = dict(
        event="workflow_dispatch",
        path=".github/workflows/azure.yml",
        head_branch="main",
        head_sha=sha,
        conclusion="success",
    )
    if any(run.get(key) != value for key, value in expected.items()):
        raise SystemExit(
            "Identity run must have succeeded on the exact protected main commit"
        )
    jobs = api(path + "/jobs?filter=latest&per_page=100")["jobs"]
    for identity in ("preview", "apply"):
        name = f"read-only production preflight ({identity})"
        matching = [job for job in jobs if job["name"] == name]
        if len(matching) != 1 or matching[0]["conclusion"] != "success":
            raise SystemExit(f"Required identity job did not succeed: {name}")


if __name__ == "__main__":

    def github_api(path):
        return json.loads(subprocess.check_output(["gh", "api", path]))

    check(json.loads(Path(sys.argv[1]).read_bytes()), os.environ, github_api)
