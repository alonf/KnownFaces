"""Bind a single protected-main production rollout to one owner-reviewed manifest."""

import argparse
from datetime import datetime
import http.client
import time
import subprocess
import tempfile
import json
import os
import re
from pathlib import Path

from scripts.azure_release import digest, release_parameters
from scripts.release_identity_gate import github_api, publish_target_state
from scripts.bootstrap_infra import azure


def read(path):
    return json.loads(Path(path).read_bytes())


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        print(f"{name}={value}", file=stream)


def target(env):
    sub, group, site = (
        env[k] for k in ("AZURE_SUBSCRIPTION_ID", "KF_GROUP", "KF_SITE")
    )
    if (
        publish_target_state(sub, group, site, json.loads(env["KF_PUBLISH_TARGETS"]))
        != "production-blocked"
    ):
        raise SystemExit("This workflow requires the pinned production site")
    return f"/subscriptions/{sub}/resourceGroups/{group}", site


MIGRATION_BASE = "42f75239d0c7db991038ac4d6b51d6967e20c228"


MIGRATION_GRAPH_SHA = "d4f9556795f96c18ce66fff5e4cab8190d559398e9e922dc68252a0172b339e4"


def migration_diff():
    # Single-user change and live preview fingerprint reviewed in PR #3.
    existing = ["knownfaces." + s for s in ("read", "intake", "recognize")]
    photo = ["knownfaces.photo.view"]

    def client(exists, scopes, prior):
        delta = {"add": sorted(set(scopes) - set(prior)), "remove": []}
        return {
            "registration": exists,
            "principal": exists,
            "redirect": "keep" if exists == "existing" else "add",
            "permissions": delta,
            "singleUserGrant": delta,
            "desiredGrant": sorted(scopes),
        }

    return {
        "api": {
            "registration": "existing",
            "principal": "existing",
            "tokenVersion": [2, 2],
            "addIdentifierCount": 0,
            "scopes": {"add": photo, "remove": []},
        },
        "chatgpt": client("existing", [*existing, "knownfaces.label"], existing),
        "photo-review": client("create", photo, []),
    }


def baseline_settings(env):
    """Read only a fingerprint, either from the last successful release or the initial operator record."""
    if env.get("KF_BASELINE_OVERRIDE"):
        return env["KF_BASELINE_OVERRIDE"]
    repo = env["GITHUB_REPOSITORY"]
    runs = []
    for workflow in ("production.yml", "resume-activation.yml"):
        rows = github_api(
            f"repos/{repo}/actions/workflows/{workflow}/runs?branch=main&event=workflow_dispatch&status=success&per_page=1"
        )["workflow_runs"]
        for row in rows:
            if (
                row["run_attempt"] != 1
                or row["path"] != ".github/workflows/" + workflow
            ):
                raise SystemExit("Unexpected baseline workflow")
            runs.append(row)
    if runs:
        prior = max(runs, key=lambda r: (r["updated_at"], r["id"]))
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run(
                [
                    "gh",
                    "run",
                    "download",
                    str(prior["id"]),
                    "-R",
                    repo,
                    "-n",
                    "effective-baseline",
                    "-D",
                    temp,
                ],
                check=True,
            )
            record = read(Path(temp) / "baseline.json")
        installed = prior["head_sha"]
        if prior["path"] == ".github/workflows/resume-activation.yml":
            if record.get("workflow_sha") != prior["head_sha"] or not re.fullmatch(
                r"[1-9][0-9]*", record.get("prior_run", "")
            ):
                raise SystemExit("Unexpected resumed baseline provenance")
            source = github_api(f"repos/{repo}/actions/runs/{record['prior_run']}")
            if (
                source["path"] != ".github/workflows/production.yml"
                or source["head_branch"] != "main"
                or source["run_attempt"] != 1
                or source["event"] != "workflow_dispatch"
                or source["conclusion"] != "failure"
            ):
                raise SystemExit("Unexpected source of installed baseline")
            installed = source["head_sha"]
        if (
            record["target"]
            != json.loads(env["KF_PUBLISH_TARGETS"])["production"].lower()
            or record["commit"] != installed
        ):
            raise SystemExit("Previous baseline target or commit mismatch")
        return record["settings_sha"]
    return json.loads(env["KF_INITIAL_BASELINE"])["settings_sha"]


def assemble(preflight, mode, env, baseline=None):
    group_id, site = target(env)
    if (
        mode not in ("migration", "routine")
        or not preflight.get("preflight_only")
        or preflight["state"] != "production-blocked"
        or preflight["commit"] != env["GITHUB_SHA"]
    ):
        raise SystemExit(
            "Expected read-only what-if on the selected production release"
        )
    blocked = preflight.copy()
    del blocked["preflight_only"]
    identity = blocked.pop("preflight_identity_sha")
    if not re.fullmatch("[a-f0-9]{64}", identity) or "previous_settings_sha" in blocked:
        raise SystemExit("Invalid preview identity or manifest")

    if not baseline or not re.fullmatch("[0-9a-f]{64}", baseline):
        raise SystemExit("Missing reviewed effective settings fingerprint")
    blocked["previous_settings_sha"] = baseline

    def target_hash(state):
        params = release_parameters(
            state,
            site,
            env["KF_LOCATION"],
            blocked["package_sha"],
            blocked["gateway_sha"],
        )
        return digest([group_id, params])

    if blocked["target_sha"] != target_hash("production-blocked"):
        raise SystemExit("Reviewed target differs from the protected destination")
    rid = group_id.lower() + "/providers/microsoft.web/sites/" + site.lower()
    return dict(
        target=rid,
        mode=mode,
        migration=migration_diff() if mode == "migration" else None,
        graph_sha=MIGRATION_GRAPH_SHA if mode == "migration" else None,
        preview_identity=identity,
        activation_resources=sorted([digest(rid), digest(rid + "/config/web")]),
        blocked=blocked,
        target_id_sha=digest(rid),
        activation_target_sha=target_hash("production"),
        run=env["GITHUB_RUN_ID"],
        attempt=env["GITHUB_RUN_ATTEMPT"],
    )


def check_bundle(bundle, seal, env):
    if (
        digest(bundle) != seal
        or bundle["run"] != env["GITHUB_RUN_ID"]
        or bundle["attempt"] != env["GITHUB_RUN_ATTEMPT"]
        or bundle["attempt"] != "1"
        or bundle["blocked"]["commit"] != env["GITHUB_SHA"]
    ):
        raise SystemExit("Approved release binding changed; dispatch a fresh release")


def check_activation(bundle, active, *, reopen_settings_sha=None):
    # azure_release.inspect_plan already compared the complete provider before/after
    # images, allowing only its production activation switches on these two resources.
    old = bundle["blocked"]
    if reopen_settings_sha is not None:
        if (
            active.get("public_access_only") is not True
            or not re.fullmatch("[0-9a-f]{64}", reopen_settings_sha)
            or active.get("previous_settings_sha") != reopen_settings_sha
            or active.get("active_settings_sha") != reopen_settings_sha
        ):
            raise SystemExit(
                "Recovery differs from the previously verified production settings"
            )
    elif "public_access_only" in active:
        raise SystemExit("Recovery requires verified reclosure provenance")
    if (
        active["state"] != "production"
        or active["target_sha"] != bundle["activation_target_sha"]
        or any(
            active[k] != old[k]
            for k in ("commit", "template_sha", "package_sha", "gateway_sha")
        )
        or "previous_settings_sha" not in active
        or "site_revision_binding" not in active
    ):
        raise SystemExit("Activation differs from the approved release")
    edits = [c["type"] for c in active["changes"] if c["effect"] == "Modify"]
    resources = sorted(
        c["resource_id_sha"] for c in active["changes"] if c["effect"] == "Modify"
    )
    site_only = (
        reopen_settings_sha is not None
        and resources == [bundle["target_id_sha"]]
        and edits == ["microsoft.web/sites"]
    )
    if not site_only and resources != bundle["activation_resources"]:
        raise SystemExit("Activation targets a different resource")
    if (
        not site_only
        and sorted(edits) != ["microsoft.web/sites", "microsoft.web/sites/config"]
    ) or any(c["effect"] not in {"NoChange", "Modify"} for c in active["changes"]):
        raise SystemExit(
            "Activation exceeds the approved site and web configuration changes"
        )


def check_approval(bundle, seal, env, api):
    check_bundle(bundle, seal, env)
    check_owner_review(seal, env, api)


def check_owner_review(seal, env, api):
    repo = "repos/" + env["GITHUB_REPOSITORY"]
    current = api(repo + "/branches/main")
    if not current["protected"] or current["commit"]["sha"] != env["GITHUB_SHA"]:
        raise SystemExit("Protected main changed; start a new release")
    owner = env.get("KF_OWNER_ID", "")
    if not re.fullmatch(r"[0-9]+", owner):
        raise SystemExit("Missing configured release owner")
    approvals = api(repo + "/actions/runs/" + env["GITHUB_RUN_ID"] + "/approvals")
    owner_approvals = [
        row
        for row in approvals
        if row["state"] == "approved"
        and str(row["user"]["id"]) == owner
        and any(e["name"] == "knownfaces-production" for e in row["environments"])
    ]
    if not any(
        row.get("comment") == "approve " + seal for row in owner_approvals
    ):
        if any(not row.get("comment") for row in owner_approvals):
            raise SystemExit(
                "Owner approval is missing the required comment. Dispatch a fresh release and "
                "paste the exact approve <digest> line from its run summary."
            )
        raise SystemExit("Expected owner approval for this exact release digest")


def verify_gate(env, api):
    repo = "repos/" + env["GITHUB_REPOSITORY"]
    url = repo + "/environments/knownfaces-production"
    config = api(url)
    reviewers = [
        r for r in config["protection_rules"] if r["type"] == "required_reviewers"
    ]
    if (
        len(reviewers) != 1
        or config.get("can_admins_bypass") is True
        or reviewers[0].get("prevent_self_review") is not False
        or [(r["type"], str(r["reviewer"]["id"])) for r in reviewers[0]["reviewers"]]
        != [("User", env["KF_OWNER_ID"])]
        or config.get("deployment_branch_policy")
        != {"protected_branches": False, "custom_branch_policies": True}
    ):
        raise SystemExit(
            "Configure the owner approval environment before running a release"
        )
    policies = api(url + "/deployment-branch-policies")
    if policies["total_count"] != 1 or [
        (r["type"], r["name"]) for r in policies["branch_policies"]
    ] != [("branch", "main")]:
        raise SystemExit("The owner gate must restrict deployment to main")


ACTIVATION_READINESS_SECONDS = 180


def verify_edge(site, gateway_sha, *, attempts=10, readiness_seconds=0):
    # Never follow redirects, retain photos, or send tokens during a public smoke test.
    if not re.fullmatch("[0-9a-f]{64}", gateway_sha):
        raise SystemExit("Invalid approved gateway fingerprint")
    host = site + ".azurewebsites.net"
    started = time.monotonic()
    discovery_path = "/.well-known/oauth-protected-resource/mcp"
    photo = "/v1/photo-review/00000000-0000-4000-8000-000000000001"
    for method, path, expected in [
        ("GET", discovery_path, 200),
        ("POST", "/mcp", 401),
        ("GET", "/photos/auth", 200),
        ("GET", photo, 401),
        ("GET", photo + "/preview", 401),
        ("GET", "/admin", 404),
        ("POST", "/v1/snapshots", 404),
        ("GET", "/v1/snapshots/00000000-0000-4000-8000-000000000001/image", 404),
        ("GET", "/media/image", 404),
    ]:
        discovery = path == discovery_path
        startup_probe = readiness_seconds > 0 and (
            discovery or (method, path) == ("POST", "/mcp")
        )
        attempt = 0
        unavailable_attempts = 0
        while True:
            remaining = readiness_seconds - (time.monotonic() - started)
            if startup_probe and remaining <= 0:
                raise SystemExit(f"Readiness deadline expired for {method} {path}")
            attempt += 1
            conn = http.client.HTTPSConnection(
                host, timeout=min(10, remaining) if startup_probe else 10
            )
            try:
                conn.request(method, path)
                response = conn.getresponse()
                fingerprint = response.getheader("X-KnownFaces-Gateway-SHA256")
                # Only record presence. App Service puts the requesting IP in this header.
                azure_denial = response.status == 403 and bool(
                    response.getheader("x-ms-forbidden-ip")
                )
                elapsed = time.monotonic() - started
                print(
                    f"{method} {path} attempt={attempt} elapsed={elapsed:.1f}s status={response.status} fingerprint={'present' if fingerprint is not None else 'absent'}"
                    + (
                        f" azure_ingress_denial={azure_denial}"
                        if response.status == 403
                        else ""
                    ),
                    flush=True,
                )
                if fingerprint is not None and fingerprint != gateway_sha:
                    raise SystemExit("Running gateway differs from the approved build")
                if response.status == expected:
                    if expected != 404 and fingerprint != gateway_sha:
                        raise SystemExit(
                            "Running gateway differs from the approved build"
                        )
                    if (
                        path.startswith("/.well-known")
                        and json.loads(response.read(65536)).get("resource")
                        != "https://" + host + "/mcp"
                    ):
                        raise SystemExit("Discovery resource target mismatch")
                    if path == "/mcp" and "Bearer" not in (
                        response.getheader("WWW-Authenticate") or ""
                    ):
                        raise SystemExit("Missing MCP bearer challenge")
                    if (
                        startup_probe
                        and time.monotonic() - started >= readiness_seconds
                    ):
                        raise SystemExit(
                            f"Readiness deadline expired for {method} {path}"
                        )
                    break
                waiting_for_gateway = (
                    startup_probe
                    and fingerprint is None
                    and (azure_denial or (discovery and response.status == 404))
                )
                if not waiting_for_gateway:
                    if response.status not in (502, 503, 504):
                        raise SystemExit(
                            f"Unexpected status {response.status} for {method} {path}"
                        )
                    unavailable_attempts += 1
                    if (
                        not (startup_probe and discovery)
                        and unavailable_attempts >= attempts
                    ):
                        raise SystemExit("Gateway did not become ready")
            finally:
                conn.close()
            time.sleep(
                min(4, max(0, readiness_seconds - (time.monotonic() - started)))
                if startup_probe
                else 4
            )


def close_site(bundle, env):
    group, site = target(env)
    rid = group + "/providers/Microsoft.Web/sites/" + site
    if digest(rid.lower()) != bundle["target_id_sha"]:
        raise SystemExit("Emergency close target mismatch")
    url = "https://management.azure.com" + rid + "?api-version=2024-11-01"
    azure(
        "rest",
        "--method",
        "patch",
        "--url",
        url,
        "--body",
        json.dumps({"properties": {"publicNetworkAccess": "Disabled"}}),
    )
    for _ in range(12):
        if (
            azure("rest", "--method", "get", "--url", url)["properties"].get(
                "publicNetworkAccess"
            )
            == "Disabled"
        ):
            print("Verified public ingress is disabled")
            return
        time.sleep(5)
    raise SystemExit("Urgent: unable to verify closed ingress")


def check_apply_identity(bundle, plan):
    observed = plan.copy()
    identity = observed.pop("preflight_identity_sha", "")
    if (
        not re.fullmatch("[a-f0-9]{64}", identity)
        or identity == bundle["preview_identity"]
        or observed.pop("preflight_only", None) is not True
        or observed
        != {k: v for k, v in bundle["blocked"].items() if k != "previous_settings_sha"}
    ):
        raise SystemExit(
            "Apply identity or Azure what-if differs from the approved plan"
        )


def receipt_context(bundle, stage):
    return f"knownfaces/{bundle['run']}/{stage}/{digest(bundle)}"


def read_receipt(rows, bundle, stage, owner):
    matches = [
        r
        for r in rows
        if r["context"] == receipt_context(bundle, stage)
        and str(r["creator"]["id"]) == owner
    ]
    if not matches:
        return None
    if len(matches) != 1 or matches[0]["state"] != "success":
        raise SystemExit("Workstation failed or posted conflicting receipts")
    row = matches[0]
    if not re.fullmatch(r"[0-9a-f]{64} [0-9a-f]{64}", row["description"]):
        raise SystemExit("Invalid workstation receipt")
    binding, settings = row["description"].split()
    checked = int(
        datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp()
    )
    if not 0 <= time.time() - checked <= 1800:
        raise SystemExit("Expired workstation receipt")
    if stage == "backup" and (
        binding != bundle["blocked"]["site_revision_binding"]
        or settings != bundle["blocked"]["previous_settings_sha"]
    ):
        raise SystemExit("Site changed since the approved what-if")
    return dict(binding=binding, settings_sha=settings, checked=checked)


def wait_receipt(bundle, stage, env, timeout=3600):
    path = f"repos/{env['GITHUB_REPOSITORY']}/commits/{env['GITHUB_SHA']}/statuses?per_page=100"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        receipt = read_receipt(github_api(path), bundle, stage, env["KF_OWNER_ID"])
        if receipt:
            output("evidence", json.dumps(receipt, separators=(",", ":")))
            return
        time.sleep(20)
    raise SystemExit("Timed out waiting for the trusted workstation")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "operation",
        choices=[
            "verify-target",
            "target",
            "bundle",
            "approval",
            "check-apply",
            "backup",
            "home",
            "blocked",
            "activation-digest",
            "verify-edge",
            "close",
        ],
    )
    args = cli.parse_args()
    env = os.environ
    base = Path(env["RUNNER_TEMP"]) / "release"
    if args.operation == "target":
        target(env)
        return
    if args.operation == "bundle":
        verify_gate(env, github_api)
        bundle = assemble(
            read(base / "preview.json"),
            env["RELEASE_MODE"],
            env,
            baseline_settings(env),
        )
        seal = digest(bundle)
        (base / "release.json").write_text(json.dumps(bundle))
        output("digest", seal)
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            print("## Production release review", file=f)
            print(
                f"\n**Required deployment approval comment:** `approve {seal}`\n\n"
                "Paste this entire line into the approval comment; approving without it fails.",
                file=f,
            )
            print(
                f"\nRelease `{env['GITHUB_SHA']}` · {bundle['mode']} · target `{bundle['target']}`",
                file=f,
            )
            print(f"\nPackage SHA-256 `{bundle['blocked']['package_sha']}`", file=f)
            print(
                f"\nRunning gateway must report SHA-256 `{bundle['blocked']['gateway_sha']}`",
                file=f,
            )
            print(
                "\nSanitized Azure what-if\n\n```json\n"
                + json.dumps(bundle["blocked"], indent=2)
                + "\n```",
                file=f,
            )
            if bundle["migration"]:
                print(
                    f"\nDirectory preview fingerprint `{bundle['graph_sha']}`. Reviewed changes on the workstation\n\n```json\n"
                    + json.dumps(bundle["migration"], indent=2)
                    + "\n```",
                    file=f,
                )
            print(
                "\nThe workstation backs up the gallery and verifies the exact installed release and policy. Routine releases update the existing image with its installed policy and make no Graph calls.\n\nActivation allows only the reviewed public access, default site rule and gateway mode switches. Failure after opening authorizes re-closing this exact site.",
                file=f,
            )
            print(
                f"\nUse the release digest above and run {bundle['run']} on the trusted workstation.",
                file=f,
            )
        return
    bundle = read(base / "release.json")
    check_bundle(bundle, env["RELEASE_DIGEST"], env)
    if "KF_PUBLISH_TARGETS" in env:
        group, site = target(env)
        if (group + "/providers/Microsoft.Web/sites/" + site).lower() != bundle[
            "target"
        ]:
            raise SystemExit("Pinned target changed")
    if args.operation == "verify-target":
        return
    if args.operation == "approval":
        check_approval(bundle, env["RELEASE_DIGEST"], env, github_api)
    elif args.operation == "check-apply":
        check_apply_identity(bundle, read(base / "apply.json"))
    elif args.operation in {"backup", "home"}:
        wait_receipt(bundle, args.operation, env)
    elif args.operation == "blocked":
        from scripts.azure_release import checked_settings

        expected = dict(
            bundle["blocked"],
            previous_settings_sha=checked_settings(
                bundle["blocked"]["site_revision_binding"], env["KF_OPERATOR_CHECK"]
            ),
        )
        if expected != bundle["blocked"]:
            raise SystemExit("Private settings differ from approval")
        (base / "blocked.json").write_text(json.dumps(expected))
        print(digest(expected))
    elif args.operation == "activation-digest":
        active = read(base / "active.json")
        check_activation(bundle, active)
        (base / "baseline.json").write_text(
            json.dumps(
                dict(
                    target=bundle["target"],
                    commit=active["commit"],
                    settings_sha=active["active_settings_sha"],
                )
            )
        )
        print(digest(active))
    elif args.operation == "close":
        close_site(bundle, env)
    else:
        verify_edge(
            site,
            bundle["blocked"]["gateway_sha"],
            readiness_seconds=ACTIVATION_READINESS_SECONDS,
        )
        print(
            "Verified HTTPS routes and running gateway SHA-256",
            bundle["blocked"]["gateway_sha"],
        )


if __name__ == "__main__":
    main()
