"""Trusted workstation checks for activation of an already installed release."""

import argparse
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from scripts import production_operator as op, production_release as release
from scripts.azure_release import digest
from scripts.resume_activation import (
    INTERRUPTED_SIGN_IN,
    RECEIPT_WINDOW_SECONDS,
    WORKFLOW,
    check_plan,
    download,
    reclosure_record,
    recovery_args,
)
from scripts.resume_browser import SignInWindowClosed


def access_deadline(jobs):
    for job in jobs:
        if job["name"] != "activate" or job["status"] != "in_progress":
            continue
        steps = {step["name"]: step for step in job["steps"]}
        smoke = steps.get("Verify running fingerprint and anonymous denial", {})
        wait = steps.get("Wait for authenticated and unauthorized access checks", {})
        if smoke.get("conclusion") == "success" and wait.get("status") in {
            "queued",
            "pending",
            "in_progress",
        }:
            start = wait.get("started_at") if wait["status"] == "in_progress" else None
            return datetime.fromisoformat(start or smoke["completed_at"]) + timedelta(
                seconds=RECEIPT_WINDOW_SECONDS
            )
    raise SystemExit(
        "The run is not accepting browser checks. Check its activation status."
    )


def verify_home(cfg, connection, directory, prior, installed, closed=None):
    op.blocked_site(cfg, web_default="Allow" if closed else "Deny")
    op.workstation_ssh(connection, directory)
    home = op.snapshot(directory)
    if (
        home["commit"] != installed
        or home["volume_sha"] != op.read(prior / "home-before.json")["volume_sha"]
        or op.read(directory / "policy.json")
        != op.read(prior / "production-policy.json")
    ):
        raise SystemExit("Installed release, original volume or policy differs")
    op.check_policy_mounts(directory / "policy.json")
    op.check_production_policy(directory / "policy.json", cfg)
    op.check_browser_ready()
    return json.loads(
        op.module(
            "azure_release",
            "operator-check",
            "--target",
            "production",
            "--installed-release",
            installed,
        )
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("operation", choices=["preview", "home", "access"])
    cli.add_argument("--config", required=True, type=Path)
    cli.add_argument("--connection", type=Path)
    cli.add_argument("--prior-run", required=True, type=int)
    cli.add_argument(
        "--reclosed-run",
        type=int,
        help="Latest activation that reclosed ingress after a failed smoke, unanswered access check or verified sign-in interruption",
    )
    cli.add_argument("--run", type=int)
    cli.add_argument("--digest")
    cli.add_argument("--snapshot", type=UUID)
    args = cli.parse_args()
    if os.getenv("GITHUB_ACTIONS") or op.cmd(["git", "status", "--porcelain"]).strip():
        cli.error("Use a clean trusted workstation checkout")
    if args.operation != "access" and not args.connection:
        cli.error("Home verification requires the pinned guest connection")
    cfg = op.config(args.config)
    prior = args.config.resolve().parent / ("release-" + str(args.prior_run))
    previous = op.read(prior / "release.json")
    repo = cfg["repository"]
    site = f"/subscriptions/{cfg['subscription']}/resourceGroups/{cfg['resourceGroup']}/providers/Microsoft.Web/sites/{cfg['siteName']}"
    os.environ.update(
        KF_GROUP=cfg["resourceGroup"],
        KF_SITE=cfg["siteName"],
        AZURE_SUBSCRIPTION_ID=cfg["subscription"],
        KF_LOCATION=cfg["location"],
        KF_PUBLISH_TARGETS=json.dumps(cfg.get("publishTargets", {"production": site})),
    )
    if previous["target"] != site.lower() or previous["run"] != str(args.prior_run):
        cli.error("Wrong production target or recovery record")
    installed = previous["blocked"]["commit"]
    with tempfile.TemporaryDirectory(dir=prior.parent) as tmp:
        directory = Path(tmp)
        owner = str(op.github_api("users/" + cfg["reviewer"])["id"])
        if args.operation == "preview":
            closed = reclosure_record(
                repo,
                str(args.reclosed_run) if args.reclosed_run else None,
                previous,
                owner,
            )
            evidence = verify_home(
                cfg, args.connection, directory, prior, installed, closed
            )
            os.environ["KF_OPERATOR_CHECK"] = json.dumps(evidence)
            op.module(
                "azure_release",
                "preview",
                "--target",
                "production",
                "--installed-release",
                installed,
                "--record",
                directory / "active.json",
                *recovery_args(closed),
            )
            active = op.read(directory / "active.json")
            release.check_activation(
                previous,
                active,
                reopen_settings_sha=closed["settings_sha"] if closed else None,
            )
            print(
                json.dumps(
                    {
                        "plan": digest(active),
                        "evidence": json.dumps(evidence, separators=(",", ":")),
                        "prior_run": previous["run"],
                        **({"reclosed_run": closed["run"]} if closed else {}),
                    }
                )
            )
            return
        if (
            not args.run
            or not args.digest
            or (args.operation == "access" and not args.snapshot)
        ):
            cli.error(
                "Specify the reviewed run and digest and a synthetic snapshot for access"
            )
        download(repo, str(args.run), "reviewed-activation", directory)
        plan = op.read(directory / "resume.json")
        sha = op.cmd(["git", "rev-parse", "HEAD"]).decode().strip()
        env = dict(
            os.environ,
            GITHUB_REPOSITORY=repo,
            GITHUB_SHA=sha,
            GITHUB_RUN_ID=str(args.run),
            GITHUB_RUN_ATTEMPT="1",
            KF_OWNER_ID=owner,
            RESUME_DIGEST=args.digest,
        )
        check_plan(plan, env)
        run = op.github_api(f"repos/{repo}/actions/runs/{args.run}")
        if (
            run["path"] != WORKFLOW
            or run["event"] != "workflow_dispatch"
            or run["head_sha"] != sha
            or run["run_attempt"] != 1
            or run["head_branch"] != "main"
            or run["status"] != "in_progress"
            or plan["prior_digest"] != digest(previous)
            or str(op.github_api("user")["id"]) != owner
        ):
            cli.error("Expected the active reviewed run and owner workstation")
        release.check_owner_review(args.digest, env, op.github_api)
        closed = plan.get("reclosure")
        release.check_activation(
            previous,
            plan["active"],
            reopen_settings_sha=closed["settings_sha"] if closed else None,
        )
        if args.operation == "access":
            jobs = op.github_api(f"repos/{repo}/actions/runs/{args.run}/jobs")["jobs"]
            deadline = access_deadline(jobs)
            if datetime.now(UTC) >= deadline:
                raise SystemExit(
                    "The access window has expired. Check ingress reclosure."
                )
            print(
                f"Complete both sign-ins by {deadline.astimezone():%H:%M:%S %Z}.",
                flush=True,
            )
        try:
            if args.operation == "home":
                evidence = verify_home(
                    cfg, args.connection, directory, prior, installed, closed
                )
                if (
                    evidence["binding"] != plan["active"]["site_revision_binding"]
                    or evidence["settings_sha"]
                    != plan["active"]["previous_settings_sha"]
                ):
                    raise SystemExit("Site changed since the activation preview")
            else:
                from scripts.resume_browser import verify_access

                verify_access(cfg, str(args.snapshot), plan["active"]["gateway_sha"])
                evidence = {
                    "binding": plan["active"]["site_revision_binding"],
                    "settings_sha": plan["active"]["active_settings_sha"],
                }
            op.post_receipt(
                repo,
                plan,
                args.operation,
                "success",
                evidence["binding"] + " " + evidence["settings_sha"],
            )
        except SignInWindowClosed:
            op.post_receipt(repo, plan, "access", "failure", INTERRUPTED_SIGN_IN)
            raise SystemExit(
                "Edge closed twice before the sign-in check completed. Check ingress reclosure."
            ) from None
        except (Exception, SystemExit, KeyboardInterrupt):
            op.post_receipt(
                repo,
                plan,
                args.operation,
                "failure",
                "Trusted workstation verification failed",
            )
            raise
        print(
            "Verified " + args.operation + " and sent the receipt for this activation"
        )


if __name__ == "__main__":
    main()
