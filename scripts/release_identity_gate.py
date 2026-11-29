"""Verify GitHub's read-only identity jobs before a protected production operation."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from scripts.azure_release import digest


def publish_target_state(subscription, group, site, targets):
    """Match the destination to a protected ARM resource ID, including its storage boundary."""

    def resource_id(value):
        if not isinstance(value, str) or not re.fullmatch(
            r"/subscriptions/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
            r"/resourcegroups/[a-z0-9_-]+/providers/microsoft\.web/sites/[a-z0-9-]+",
            value.lower(),
        ):
            raise SystemExit("Invalid publisher site resource ID")
        return value.lower()

    if not isinstance(targets, dict) or set(targets) not in (
        {"production"},
        {"production", "nonproduction"},
    ):
        raise SystemExit("Configure the protected publisher targets")
    production = resource_id(targets["production"])
    destination = resource_id(
        f"/subscriptions/{subscription}/resourceGroups/{group}/providers/Microsoft.Web/sites/{site}"
    )
    nonproduction = None
    if "nonproduction" in targets:
        nonproduction = resource_id(targets["nonproduction"])
        # The package account is selected by resource group, independently of site name.
        if nonproduction.split("/providers/")[0] == production.split("/providers/")[0]:
            raise SystemExit(
                "Nonproduction publication requires a separate resource group"
            )
    if destination == production:
        return "production-blocked"
    if destination == nonproduction:
        return "blocked"
    raise SystemExit("Publisher destination is outside the configured targets")


DEPLOY_JOB = "Deploy approved production release"
IDENTITY_STEPS = (
    "Verify owner approval",
    "Validate apply identity",
    "Validate publisher identity",
)


def steps_succeeded(jobs, names):
    """Check completed steps within the unique, still-running protected deployment job."""
    writers = [j for j in jobs if j["name"] == DEPLOY_JOB]
    if not writers or (
        len(writers) == 1
        and writers[0]["status"] in {"queued", "waiting", "pending", "requested"}
    ):
        return False
    if len(writers) != 1 or writers[0]["status"] != "in_progress":
        raise SystemExit("Expected one active protected deployment job")
    for name in names:
        steps = [step for step in writers[0]["steps"] if step["name"] == name]
        if len(steps) > 1 or any(
            s["conclusion"] not in (None, "success") for s in steps
        ):
            raise SystemExit(f"Required release step failed or was skipped: {name}")
        if (
            not steps
            or steps[0]["status"] != "completed"
            or steps[0]["conclusion"] != "success"
        ):
            return False
    return True


def check(manifest, env, api):
    sha = env["GITHUB_SHA"]
    if digest(manifest) != env["APPROVED_DIGEST"] or manifest.get("commit") != sha:
        raise SystemExit("Reviewed manifest digest or commit mismatch")

    operation = env["OPERATION"]
    if operation == "publish-gateway":
        try:
            targets = json.loads(env.get("KF_PUBLISH_TARGETS") or "null")
        except ValueError:
            raise SystemExit(
                "Invalid protected publisher target configuration"
            ) from None
        state = publish_target_state(
            env["AZURE_SUBSCRIPTION_ID"], env["KF_GROUP"], env["KF_SITE"], targets
        )
        if manifest.get("state") != state:
            raise SystemExit(
                "Reviewed manifest state does not match the configured publisher target"
            )
        if state == "blocked":
            return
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
    # A single release checks its own completed jobs before publication.
    same_run = (
        run_id == env.get("GITHUB_RUN_ID")
        and run.get("path") == ".github/workflows/production.yml"
    )
    if same_run:
        if (
            env.get("GITHUB_RUN_ATTEMPT") != "1"
            or run.get("run_attempt") != 1
            or run.get("status") != "in_progress"
        ):
            raise SystemExit("Dispatch a new production release for a new review")
        expected.update(path=".github/workflows/production.yml", conclusion=None)
    if any(run.get(key) != value for key, value in expected.items()):
        raise SystemExit(
            "Identity run must have succeeded on the exact protected main commit"
        )
    jobs = api(path + "/jobs?filter=latest&per_page=100")["jobs"]
    if same_run and not steps_succeeded(jobs, IDENTITY_STEPS):
        raise SystemExit(
            "Protected approval and identity checks must complete before publication"
        )
    for identity in ("preview",) if same_run else ("preview", "apply"):
        name = f"read-only production preflight ({identity})"
        matching = [job for job in jobs if job["name"] == name]
        if len(matching) != 1 or matching[0]["conclusion"] != "success":
            raise SystemExit(f"Required identity job did not succeed: {name}")


def github_api(path):
    return json.loads(subprocess.check_output(["gh", "api", path]))


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_bytes()), os.environ, github_api)
