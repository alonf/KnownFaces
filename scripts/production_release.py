"""Bind a single protected-main production rollout to one owner-reviewed manifest."""

import argparse
import html
import http.client
import time
import json
import os
import re
from pathlib import Path

from scripts.azure_release import digest, release_parameters, require_review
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


def assemble(blocked, preflights, graph, home, env):
    group_id, site = target(env)
    sha = env["GITHUB_SHA"]
    if (
        blocked["state"] != "production-blocked"
        or blocked["commit"] != sha
        or "previous_settings_sha" not in blocked
    ):
        raise SystemExit(
            "Expected a full operator-verified blocked preview of the selected SHA"
        )
    expected = dict(blocked, preflight_only=True)
    del expected["previous_settings_sha"]
    identities = [p.get("preflight_identity_sha", "") for p in preflights]
    if (
        len(identities) != 2
        or len(set(identities)) != 2
        or not all(re.fullmatch("[a-f0-9]{64}", i) for i in identities)
    ):
        raise SystemExit("Two distinct verified Azure identities are required")
    if any(
        {k: v for k, v in p.items() if k != "preflight_identity_sha"} != expected
        for p in preflights
    ):
        raise SystemExit("Both identity what-ifs must match the operator preview")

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
    if graph["diff"]["chatgpt"]["desiredGrant"] != sorted(
        "knownfaces." + s for s in ["read", "intake", "recognize", "label"]
    ) or graph["diff"]["photo-review"]["desiredGrant"] != ["knownfaces.photo.view"]:
        raise SystemExit("Unexpected production scope set")
    rid = group_id.lower() + "/providers/microsoft.web/sites/" + site.lower()
    return dict(
        preflight_identities=identities,
        activation_resources=sorted([digest(rid), digest(rid + "/config/web")]),
        blocked=blocked,
        graph=graph,
        home=home,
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


def check_activation(bundle, active):
    # azure_release.inspect_plan already compared the complete provider before/after
    # images, allowing only its production activation switches on these two resources.
    old = bundle["blocked"]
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
    if resources != bundle["activation_resources"]:
        raise SystemExit("Activation targets a different resource")
    if sorted(edits) != ["microsoft.web/sites", "microsoft.web/sites/config"] or any(
        c["effect"] not in {"NoChange", "Modify"} for c in active["changes"]
    ):
        raise SystemExit(
            "Activation exceeds the approved site and web configuration changes"
        )


def check_approval(bundle, seal, env, api):
    check_bundle(bundle, seal, env)
    repo = "repos/" + env["GITHUB_REPOSITORY"]
    current = api(repo + "/branches/main")
    if not current["protected"] or current["commit"]["sha"] != env["GITHUB_SHA"]:
        raise SystemExit("Protected main changed; start a new release")
    owner = env.get("KF_OWNER_ID", "")
    if not re.fullmatch(r"[0-9]+", owner):
        raise SystemExit("Missing configured release owner")
    approvals = api(repo + "/actions/runs/" + env["GITHUB_RUN_ID"] + "/approvals")
    if not any(
        row["state"] == "approved"
        and str(row["user"]["id"]) == owner
        and row.get("comment") == "approve " + seal
        and any(e["name"] == "knownfaces-production" for e in row["environments"])
        for row in approvals
    ):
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


def verify_edge(site):
    # Never follow redirects, retain photos, or send tokens during a public smoke test.
    host = site + ".azurewebsites.net"
    photo = "/v1/photo-review/00000000-0000-4000-8000-000000000001"
    for method, path, expected in [
        ("GET", "/.well-known/oauth-protected-resource/mcp", 200),
        ("POST", "/mcp", 401),
        ("GET", "/photos/auth", 200),
        ("GET", photo, 401),
        ("GET", photo + "/preview", 401),
        ("GET", "/admin", 404),
        ("POST", "/v1/snapshots", 404),
        ("GET", "/media/image", 404),
    ]:
        for attempt in range(10):
            conn = http.client.HTTPSConnection(host, timeout=10)
            try:
                conn.request(method, path)
                response = conn.getresponse()
                if response.status == expected:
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
                    break
                if response.status not in (502, 503, 504):
                    raise SystemExit(
                        f"Unexpected status {response.status} for {method} {path}"
                    )
            finally:
                conn.close()
            if attempt == 9:
                raise SystemExit("Gateway did not become ready")
            time.sleep(4)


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


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "operation",
        choices=[
            "target",
            "bundle",
            "approval",
            "activation",
            "verify-bundle",
            "gate-config",
            "blocked-digest",
            "activation-digest",
            "verify-edge",
            "close",
        ],
    )
    cli.add_argument("directory", type=Path, nargs="?", default=Path("."))
    args = cli.parse_args()
    env = os.environ
    if args.operation == "gate-config":
        verify_gate(env, github_api)
        return
    if args.operation == "target":
        target(env)
        return
    base = args.directory
    if args.operation == "bundle":
        bundle = assemble(
            read(base / "blocked.json"),
            [read(base / "preview.json"), read(base / "apply.json")],
            read(base / "graph.json"),
            read(base / "home.json"),
            env,
        )
        if read(base / "writer.json") != {
            "graph": bundle["graph"]["digest"],
            "home": bundle["home"],
        }:
            raise SystemExit(
                "Operator identities disagree on the proposed directory or home change"
            )
        seal = digest(bundle)
        (base / "release.json").write_text(json.dumps(bundle))
        output("digest", seal)
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            print("## Production release review\n", file=f)
            print(
                f"Release `{bundle['blocked']['commit']}` on protected main. Target: pinned KnownFaces production App Service.\n",
                file=f,
            )
            print(
                f"ARM target fingerprint `{bundle['target_id_sha']}`. Activation parameters digest `{bundle['activation_target_sha']}`. Gateway ZIP `{bundle['blocked']['package_sha']}`.\n",
                file=f,
            )
            print(
                "This approval also authorizes closing public access on this site if deployment or verification fails.\n",
                file=f,
            )
            print(
                "Both identity what-ifs agree. Planned blocked-stage changes:\n", file=f
            )
            for row in bundle["blocked"]["changes"]:
                print(
                    f"- {row['effect']} {row['type']} ({', '.join(row['fields'])})",
                    file=f,
                )
            print(
                "\nEntra changes (single owner, enrollment disabled):\n<pre>"
                + html.escape(json.dumps(bundle["graph"]["diff"], indent=2))
                + "</pre>",
                file=f,
            )
            print(
                f"Home update from `{bundle['home']['commit']}`. Activation permits only the validated public-access, default site access and gateway-mode switches for these reviewed package bytes.\n",
                file=f,
            )
            print(
                f"Review deployments → knownfaces-production. Enter this approval comment: `approve {seal}`.",
                file=f,
            )
        return
    bundle = read(base / "release.json")
    seal = env["RELEASE_DIGEST"]
    check_bundle(bundle, seal, env)
    if args.operation == "close":
        close_site(bundle, env)
    elif args.operation == "verify-edge":
        _, site = target(env)
        verify_edge(site)
    elif args.operation == "blocked-digest":
        print(digest(bundle["blocked"]))
    elif args.operation == "activation-digest":
        active = read(base / "active.json")
        check_activation(bundle, active)
        print(digest(active))
    elif args.operation == "approval":
        check_approval(bundle, seal, env, github_api)
    elif args.operation == "activation":
        check_activation(bundle, read(base / "active.json"))
    else:
        require_review(
            read(base / "blocked.json"), bundle["blocked"], digest(bundle["blocked"])
        )


if __name__ == "__main__":
    main()
