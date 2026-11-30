"""Activate an already published photo-review release from an owner dispatch."""

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

from scripts import production_release as release
from scripts import resume_activation as resume
from scripts import routine
from scripts.azure_release import digest
from scripts.release_identity_gate import github_api

WORKFLOW = ".github/workflows/routine.yml"


def context(run):
    return f"knownfaces/{run}/installed-preflight"


def owner_guard(env):
    repo = env["GITHUB_REPOSITORY"]
    routine.guard(env, github_api(f"repos/{repo}/branches/main"))
    if env["GITHUB_WORKFLOW_REF"] != f"{repo}/{WORKFLOW}@refs/heads/main":
        raise SystemExit("Unexpected release dispatcher")


def installed_records(repo, owner, directory):
    # Select the latest legacy activation, even if an older one would pass.
    runs = github_api(
        f"repos/{repo}/actions/workflows/resume-activation.yml/runs"
        "?branch=main&event=workflow_dispatch&per_page=1"
    )["workflow_runs"]
    latest = str(runs[0]["id"])
    resume.download(repo, latest, "reviewed-activation", directory)
    opened = release.read(directory / "resume.json")
    rid = opened["prior_run"]
    resume.download(repo, rid, "reviewed-release", directory)
    prior = release.read(directory / "release.json")
    path = f"repos/{repo}/actions/runs/{rid}"
    (job,) = [
        j
        for j in github_api(path + "/jobs")["jobs"]
        if j["name"] == "Deploy approved production release"
    ]
    resume.check_source(
        github_api(path),
        {s["name"]: s["conclusion"] for s in job["steps"]},
        prior,
        {"KF_OWNER_ID": owner},
        github_api(path + "/approvals"),
    )
    closed = resume.reclosure_record(repo, latest, prior, owner, automated_access=True)
    return prior, closed


def parse_evidence(row, owner):
    if str(row["creator"]["id"]) != owner or row["state"] != "success":
        raise SystemExit(
            "Trusted installed-release preflight failed or has the wrong author"
        )
    match = re.fullmatch(
        r"([0-9a-f]{64}) ([0-9a-f]{64}) ([0-9]{10})", row["description"]
    )
    if not match or not 0 <= time.time() - int(match[3]) <= 900:
        raise SystemExit("Invalid or expired installed-release preflight")
    return dict(binding=match[1], settings_sha=match[2], checked=int(match[3]))


def evidence(env):
    path = f"repos/{env['GITHUB_REPOSITORY']}/commits/{env['GITHUB_SHA']}/statuses"
    end = time.monotonic() + 480
    while time.monotonic() < end:
        # Paginate so a stale or conflicting result cannot be hidden by unrelated statuses.
        raw = subprocess.check_output(
            ["gh", "api", "--paginate", "--slurp", path + "?per_page=100"]
        )
        rows = [
            row
            for page in json.loads(raw)
            for row in page
            if row["context"] == context(env["GITHUB_RUN_ID"])
        ]
        if len(rows) > 1:
            raise SystemExit("Conflicting installed-release preflights")
        if rows:
            return parse_evidence(rows[0], env["KF_OWNER_ID"])
        time.sleep(5)
    raise SystemExit("Installed-release preflight did not arrive")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("operation", choices=["preview", "open", "smoke", "close"])
    operation = cli.parse_args().operation
    env = os.environ
    base = Path(env["RUNNER_TEMP"]) / "installed"
    base.mkdir(exist_ok=True)
    path = base / "active.json"
    group, site = release.target(env)
    target = (group + "/providers/Microsoft.Web/sites/" + site).lower()
    if operation == "close":
        release.close_site({"target_id_sha": digest(target)}, env)
        return
    owner_guard(env)
    if operation == "smoke":
        release.verify_edge(
            site,
            release.read(path)["gateway_sha"],
            readiness_seconds=release.ACTIVATION_READINESS_SECONDS,
        )
        return
    repo = env["GITHUB_REPOSITORY"]
    routine.ci_run(repo, env["GITHUB_SHA"])
    prior, closed = installed_records(repo, env["KF_OWNER_ID"], base)
    if prior["target"] != target:
        raise SystemExit("Historical release differs from the pinned target")
    env["KF_OPERATOR_CHECK"] = json.dumps(evidence(env))
    installed = prior["blocked"]["commit"]
    # CI on the dispatcher must exercise the same app/auth/edge as the installed release.
    subprocess.run(
        [
            "git",
            "diff",
            "--quiet",
            installed,
            env["GITHUB_SHA"],
            "--",
            "knownfaces",
            "gateway",
            "requirements.txt",
            "browser",
            "infra/review-edge.bicep",
        ],
        check=True,
    )
    flags = [
        "--installed-manifest",
        base / "release.json",
        *resume.recovery_args(closed),
    ]
    if operation == "preview":
        resume.az_release(
            "preview", installed, "--target", "production", "--record", path, *flags
        )
    active = release.read(path)
    release.check_activation(prior, active, reopen_settings_sha=closed["settings_sha"])
    seal = digest([active, env["GITHUB_SHA"], env["GITHUB_RUN_ID"], target])
    if operation == "preview":
        release.output("seal", seal)
        print(
            "Verified installed release",
            installed,
            "package",
            active["package_sha"],
            "and activation plan",
            seal,
        )
    elif seal == env["PLAN_SEAL"]:
        resume.az_release(
            "activate-production",
            installed,
            "--approved",
            path,
            "--digest",
            digest(active),
            *flags,
        )
    else:
        raise SystemExit("Activation plan binding changed")


if __name__ == "__main__":
    main()
