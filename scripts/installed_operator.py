"""Read-only trusted-workstation preflight for one owner-dispatched activation."""

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from scripts import production_operator as op
from scripts import resume_operator as resume
from scripts.installed_activation import WORKFLOW, context, installed_records
from scripts.release_identity_gate import github_api


def require_current_grants(diff):
    api = diff["api"]
    if (
        api["registration"] != "existing"
        or api["principal"] != "existing"
        or api["tokenVersion"] != [2, 2]
        or api["addIdentifierCount"]
        or any(api["scopes"].values())
    ):
        raise SystemExit("KnownFaces API registration drift")
    for role in ("chatgpt", "photo-review"):
        client = diff[role]
        if (
            client["registration"] != "existing"
            or client["principal"] != "existing"
            or client["redirect"] != "keep"
            or any(client["permissions"].values())
            or any(client["singleUserGrant"].values())
        ):
            raise SystemExit(f"KnownFaces {role} registration or owner consent drift")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", type=Path, required=True)
    cli.add_argument("--connection", type=Path, required=True)
    cli.add_argument(
        "--run", type=int, help="Attach to an existing activation dispatch"
    )
    args = cli.parse_args()
    if os.getenv("GITHUB_ACTIONS") or op.cmd(["git", "status", "--porcelain"]).strip():
        cli.error("Use a clean trusted workstation checkout")
    cfg = op.config(args.config)
    repo = cfg["repository"]
    owner = str(github_api("users/" + cfg["reviewer"])["id"])
    if str(github_api("user")["id"]) != owner:
        cli.error("Use the configured release owner")
    if not args.run:
        result = op.cmd(
            [
                "gh",
                "api",
                "--method",
                "POST",
                "-H",
                "X-GitHub-Api-Version: 2026-03-10",
                f"repos/{repo}/actions/workflows/routine.yml/dispatches",
                "--input",
                "-",
            ],
            data=json.dumps(
                {"ref": "main", "inputs": {"operation": "activate-installed"}}
            ).encode(),
        )
        dispatch = json.loads(result)
        args.run = int(dispatch["workflow_run_id"])
        print("Dispatched", dispatch["html_url"], flush=True)
    run = github_api(f"repos/{repo}/actions/runs/{args.run}")
    sha = op.cmd(["git", "rev-parse", "HEAD"]).decode().strip()
    branch = github_api(f"repos/{repo}/branches/main")
    if (
        str(github_api("user")["id"]) != owner
        or str(run["actor"]["id"]) != owner
        or run["event"] != "workflow_dispatch"
        or run["path"] != WORKFLOW
        or run["head_branch"] != "main"
        or run["run_attempt"] != 1
        or run["head_sha"] != sha
        or not branch["protected"]
        or branch["commit"]["sha"] != sha
        or run["status"] not in {"queued", "in_progress"}
        or run.get("inputs", {}).get("operation", "activate-installed")
        != "activate-installed"
    ):
        cli.error("Expected the current protected-main owner dispatch")
    result = {
        "state": "failure",
        "description": "Live installed release, policy or Entra preflight failed",
    }
    try:
        with tempfile.TemporaryDirectory(dir=args.config.resolve().parent) as tmp:
            p = Path(tmp)
            prior, closed = installed_records(repo, owner, p)
            local = args.config.resolve().parent / ("release-" + prior["run"])
            if op.read(local / "release.json") != prior:
                raise SystemExit(
                    "Historical release differs from private recovery record"
                )
            site = f"/subscriptions/{cfg['subscription']}/resourceGroups/{cfg['resourceGroup']}/providers/Microsoft.Web/sites/{cfg['siteName']}"
            if prior["target"] != site.lower():
                raise SystemExit("Unexpected installed target")
            os.environ.update(
                KF_GROUP=cfg["resourceGroup"],
                KF_SITE=cfg["siteName"],
                AZURE_SUBSCRIPTION_ID=cfg["subscription"],
                KF_LOCATION=cfg["location"],
                KF_PUBLISH_TARGETS=json.dumps(
                    cfg.get("publishTargets", {"production": site})
                ),
            )
            record = resume.verify_home(
                cfg, args.connection, p, local, prior["blocked"]["commit"], closed
            )
            if record["settings_sha"] != closed["settings_sha"]:
                raise SystemExit(
                    "Installed Azure settings differ from the verified gateway"
                )
            print(
                "Verified Azure settings, home containers, gallery volume and mounted policy",
                prior["blocked"]["commit"],
                flush=True,
            )
            require_current_grants(
                op.graph_preview(
                    [*op.graph_args(args.config, p), "--require-browser-signin"]
                )["diff"]
            )
            result = {
                "state": "success",
                "description": "{binding} {settings_sha} {checked}".format(**record),
            }
    finally:
        subprocess.run(
            [
                "gh",
                "api",
                "--method",
                "POST",
                f"repos/{repo}/statuses/{sha}",
                "--input",
                "-",
                "--silent",
            ],
            check=True,
            input=json.dumps(dict(result, context=context(str(args.run)))).encode(),
        )


if __name__ == "__main__":
    main()
