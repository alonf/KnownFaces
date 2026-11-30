"""Resume only an owner-reviewed activation that stopped before opening the site."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts import production_release as release
from scripts.azure_release import digest
from scripts.release_identity_gate import github_api

WORKFLOW = ".github/workflows/resume-activation.yml"
INTERRUPTED_SIGN_IN = "Sign-in window closed before access probe"
RECEIPT_WINDOW_SECONDS = 1200


# This original verifier emitted only a generic failure. Its operator traceback
# stopped in the owner sign-in wait. Bind that incident to its immutable status.
def reviewed_legacy_interruption(repo, row):
    return (
        repo == "alonf/KnownFaces"
        and row.get("id") == 60200129583
        and row["context"]
        == "knownfaces/46399415037/access/b878de1f12cfd7486bbafc7ab94e092a05f84e9398cfdc17e7fb248fb004ed9a"
        and row.get("description") == "Trusted workstation verification failed"
    )


def download(repo, run, name, directory):
    if not re.fullmatch(r"[1-9][0-9]*", run):
        raise SystemExit("Invalid run ID")
    subprocess.run(
        ["gh", "run", "download", run, "-R", repo, "-n", name, "-D", str(directory)],
        check=True,
    )


def check_source(run, steps, prior, env, approvals):
    expected = {
        "Verify owner approval": "success",
        "Validate apply identity": "success",
        "Validate publisher identity": "success",
        "Wait for workstation backup": "success",
        "Block ingress": "success",
        "Publish reviewed gateway": "success",
        "Wait for verified home release": "success",
        "Compare activation to the approved predicates": "failure",
        "Open reviewed ingress": "skipped",
    }
    if (
        run["path"] != ".github/workflows/production.yml"
        or run["event"] != "workflow_dispatch"
        or run["head_branch"] != "main"
        or run["run_attempt"] != 1
        or run["conclusion"] != "failure"
        or run["head_sha"] != prior["blocked"]["commit"]
        or str(run["id"]) != prior["run"]
        or prior["attempt"] != "1"
        or prior["blocked"]["state"] != "production-blocked"
        or any(steps.get(k) != v for k, v in expected.items())
    ):
        raise SystemExit(
            "Source release did not stop at activation after successful publication and home verification"
        )
    if not any(
        r["state"] == "approved"
        and str(r["user"]["id"]) == env["KF_OWNER_ID"]
        and r.get("comment") == "approve " + digest(prior)
        and any(e["name"] == "knownfaces-production" for e in r["environments"])
        for r in approvals
    ):
        raise SystemExit("Missing owner approval for the prior release")


RECLOSED_AFTER_SMOKE = {
    "Verify current home release and policy": "success",
    "Verify package and apply exact activation preview": "success",
    "Verify running fingerprint and anonymous denial": "failure",
    "Wait for authenticated and unauthorized access checks": "skipped",
    "Reclose ingress on failed or incomplete activation": "success",
}
RECLOSED_AFTER_UNANSWERED_ACCESS = {
    **RECLOSED_AFTER_SMOKE,
    "Verify running fingerprint and anonymous denial": "success",
    "Wait for authenticated and unauthorized access checks": "failure",
}


def reclosed_after_failed_check(repo, run, opened, steps, job_id, owner):
    if all(steps.get(k) == v for k, v in RECLOSED_AFTER_SMOKE.items()):
        return True
    if any(steps.get(k) != v for k, v in RECLOSED_AFTER_UNANSWERED_ACCESS.items()):
        return False
    log = subprocess.check_output(
        ["gh", "run", "view", "--repo", repo, "--job", str(job_id), "--log-failed"]
    )
    prefix = rb"(?m)^activate\tWait for authenticated and unauthorized access checks\t[0-9T:.\-]+Z "
    timed_out = re.search(
        prefix + rb"Timed out waiting for the trusted workstation\r?$", log
    )
    failed_receipt = re.search(
        prefix + rb"Workstation failed or posted conflicting receipts\r?$", log
    )
    if not (timed_out or failed_receipt):
        return False
    context = release.receipt_context(opened, "access")
    path = f"repos/{repo}/commits/{run['head_sha']}/statuses?per_page=100"
    page = 1
    receipt = None
    while True:
        statuses = github_api(f"{path}&page={page}")
        if not isinstance(statuses, list):
            raise SystemExit("Unable to verify the activation's access receipt history")
        for row in statuses:
            if row["context"] != context:
                continue
            if (
                receipt is not None
                or row.get("state") != "failure"
                or str((row.get("creator") or {}).get("id")) != owner
            ):
                return False
            receipt = row
        if len(statuses) < 100:
            if receipt is None:
                return bool(timed_out)
            return receipt.get("description") == INTERRUPTED_SIGN_IN or (
                bool(timed_out) and reviewed_legacy_interruption(repo, receipt)
            )
        page += 1


def reclosure_record(repo, rid, prior, owner, *, automated_access=False):
    if not rid:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        download(repo, rid, "reviewed-activation", tmp)
        opened = release.read(Path(tmp) / "resume.json")
    path = f"repos/{repo}/actions/runs/{rid}"
    run = github_api(path)
    (job,) = [j for j in github_api(path + "/jobs")["jobs"] if j["name"] == "activate"]
    steps = {s["name"]: s["conclusion"] for s in job["steps"]}
    if (
        run["path"] != WORKFLOW
        or run["event"] != "workflow_dispatch"
        or run["head_branch"] != "main"
        or run["run_attempt"] != 1
        or run["conclusion"] != "failure"
        or opened["attempt"] != "1"
        or opened["run"] != rid
        or opened["workflow_sha"] != run["head_sha"]
        or opened["prior_run"] != prior["run"]
        or opened["prior_digest"] != digest(prior)
        or opened["target"] != prior["target"]
        or not (
            # The owner-dispatch path replaces the entire historic browser gate.
            # It still requires the successful package check, smoke and reclosure,
            # plus an independent current policy/consent check before opening.
            automated_access
            and all(
                steps.get(k) == v for k, v in RECLOSED_AFTER_UNANSWERED_ACCESS.items()
            )
            or reclosed_after_failed_check(repo, run, opened, steps, job["id"], owner)
        )
    ):
        raise SystemExit(
            "Expected verified open, a failed smoke, interrupted sign-in or unanswered access check, and successful reclosure of this release"
        )
    seal = digest(opened)
    if not any(
        r["state"] == "approved"
        and str(r["user"]["id"]) == owner
        and r.get("comment") == "approve " + seal
        and any(e["name"] == "knownfaces-production" for e in r["environments"])
        for r in github_api(path + "/approvals")
    ):
        raise SystemExit("Missing owner approval for reclosed activation")
    release.check_activation(
        prior,
        opened["active"],
        reopen_settings_sha=(opened.get("reclosure") or {}).get("settings_sha"),
    )
    return dict(
        run=rid, digest=seal, settings_sha=opened["active"]["active_settings_sha"]
    )


def recovery_args(record):
    return ["--reopen-settings-sha", record["settings_sha"]] if record else []


def az_release(operation, installed, *args):
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.azure_release",
            operation,
            "--installed-release",
            installed,
            *map(str, args),
        ],
        check=True,
    )


def prepare(base, env):
    release.verify_gate(env, github_api)
    rid = env["PRIOR_RUN"]
    repo = env["GITHUB_REPOSITORY"]
    with tempfile.TemporaryDirectory() as tmp:
        download(repo, rid, "reviewed-release", tmp)
        prior = release.read(Path(tmp) / "release.json")
    path = f"repos/{repo}/actions/runs/{rid}"
    jobs = github_api(path + "/jobs")["jobs"]
    (job,) = [j for j in jobs if j["name"] == "Deploy approved production release"]
    check_source(
        github_api(path),
        {s["name"]: s["conclusion"] for s in job["steps"]},
        prior,
        env,
        github_api(path + "/approvals"),
    )
    group, site = release.target(env)
    target = (group + "/providers/Microsoft.Web/sites/" + site).lower()
    if prior["target"] != target:
        raise SystemExit("Installed release target differs from protected target")
    installed = prior["blocked"]["commit"]
    closed = reclosure_record(repo, env.get("RECLOSED_RUN"), prior, env["KF_OWNER_ID"])
    az_release(
        "preview",
        installed,
        "--target",
        "production",
        "--record",
        base / "active.json",
        *recovery_args(closed),
    )
    active = release.read(base / "active.json")
    release.check_activation(
        prior, active, reopen_settings_sha=closed["settings_sha"] if closed else None
    )
    if digest(active) != env["EXPECTED_PLAN"]:
        raise SystemExit("Azure preview differs from the workstation preview")
    plan = dict(
        run=env["GITHUB_RUN_ID"],
        attempt=env["GITHUB_RUN_ATTEMPT"],
        workflow_sha=env["GITHUB_SHA"],
        prior_run=rid,
        prior_digest=digest(prior),
        target=target,
        target_id_sha=digest(target),
        active=active,
    )
    if closed:
        plan["reclosure"] = closed
    (base / "resume.json").write_text(json.dumps(plan))
    seal = digest(plan)
    release.output("digest", seal)
    with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as f:
        if closed:
            print(
                f"Recovery from verified closure in run {closed['run']}. The only write is PATCH properties.publicNetworkAccess from Disabled to Enabled on the pinned site.",
                file=f,
            )
        print(
            f"## Activation of installed release `{installed}`\n\nTarget `{site}` · prior run {rid}\n\n"
            f"Workflow `{plan['workflow_sha']}` · package `{active['package_sha']}`\n\n"
            f"Reviewed activation what-if\n\n```json\n{json.dumps(active, indent=2)}\n```\n\n"
            f"Owner approval comment: `approve {seal}`",
            file=f,
        )


def check_plan(plan, env):
    group, site = release.target(env)
    target = (group + "/providers/Microsoft.Web/sites/" + site).lower()
    if (
        digest(plan) != env["RESUME_DIGEST"]
        or plan["run"] != env["GITHUB_RUN_ID"]
        or plan["attempt"] != env["GITHUB_RUN_ATTEMPT"]
        or plan["attempt"] != "1"
        or plan["workflow_sha"] != env["GITHUB_SHA"]
        or plan["target"] != target
        or plan["target_id_sha"] != digest(target)
    ):
        raise SystemExit("Activation review binding differs")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "operation",
        choices=[
            "prepare",
            "approval",
            "home",
            "open",
            "smoke",
            "access",
            "close",
            "baseline",
        ],
    )
    args = cli.parse_args()
    env = os.environ
    base = Path(env["RUNNER_TEMP"]) / "activation"
    if args.operation == "prepare":
        base.mkdir(exist_ok=True)
        prepare(base, env)
        return
    plan = release.read(base / "resume.json")
    check_plan(plan, env)
    active = plan["active"]
    if args.operation == "approval":
        release.check_owner_review(digest(plan), env, github_api)
    elif args.operation in {"home", "access"}:
        release.wait_receipt(plan, args.operation, env, timeout=RECEIPT_WINDOW_SECONDS)
    elif args.operation == "open":
        release.check_owner_review(digest(plan), env, github_api)
        path = base / "approved-active.json"
        path.write_text(json.dumps(active))
        az_release(
            "activate-production",
            active["commit"],
            "--approved",
            path,
            "--digest",
            digest(active),
            *recovery_args(plan.get("reclosure")),
        )
    elif args.operation == "smoke":
        release.verify_edge(
            env["KF_SITE"],
            active["gateway_sha"],
            readiness_seconds=release.ACTIVATION_READINESS_SECONDS,
        )
    elif args.operation == "close":
        release.close_site(plan, env)
    else:
        (base / "baseline.json").write_text(
            json.dumps(
                dict(
                    target=plan["target"],
                    commit=active["commit"],
                    prior_run=plan["prior_run"],
                    workflow_sha=plan["workflow_sha"],
                    settings_sha=active["active_settings_sha"],
                )
            )
        )


if __name__ == "__main__":
    main()
