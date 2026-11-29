"""Private release steps on an already authorized, deployment-only operator runner."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.azure_release import digest
from scripts.bootstrap_infra import azure, config
from scripts.production_release import check_bundle, output, read


def cmd(args, *, data=None):
    result = subprocess.run(args, capture_output=True, input=data)
    if result.returncode:
        raise SystemExit(
            f"{Path(args[0]).stem} failed during private release step (exit {result.returncode})"
        )
    return result.stdout


def module(name, *args):
    return cmd([sys.executable, "-m", "scripts." + name, *map(str, args)])


def guest(command, *, data=None):
    return cmd(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=15",
            "knownfaces-release",
            command,
        ],
        data=data,
    )


def graph_args(cfg, private):
    return [
        "--config",
        cfg,
        "--private-dir",
        private,
        "--home-policy",
        private / "policy.json",
        "--production-review",
        "--workflow-scopes",
        "intake",
        "recognize",
        "label",
    ]


def snapshot(private):
    policy = guest("sudo -n cat /etc/knownfaces/policy.json")
    (private / "policy.json").write_bytes(policy)
    data = json.loads(policy)
    if data.get("manage_enabled") or "enroll" in (data.get("photo_review") or {}).get(
        "permissions", []
    ):
        raise SystemExit(
            "Review existing management or enrollment access before rollout"
        )
    sha = guest("sudo -n cat /opt/knownfaces-home/current/commit").decode().strip()
    if not re.fullmatch("[a-f0-9]{40}", sha):
        raise SystemExit("Unknown home release")
    volume = (
        guest(
            """sudo -n docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' knownfaces-home-local-1"""
        )
        .decode()
        .strip()
    )
    if not re.fullmatch("[A-Za-z0-9_-]+", volume):
        raise SystemExit("Missing named gallery volume")
    guest("curl -fsS --max-time 5 http://127.0.0.1:8093/health")
    return {
        "commit": sha,
        "policy_sha": hashlib.sha256(policy).hexdigest(),
        "volume_sha": digest(volume),
    }


def graph_preview(args):
    text = module("configure_entra", *args).decode()
    diff, sep, seal = text.rpartition("Graph review digest ")
    if not sep or not re.fullmatch("[a-f0-9]{64}", seal.strip()):
        raise SystemExit("Missing reviewed Graph diff")
    return {"diff": json.loads(diff), "digest": seal.strip()}


def evidence(state):
    data = json.loads(module("azure_release", "operator-check", "--target", state))
    os.environ["KF_OPERATOR_CHECK"] = json.dumps(data, separators=(",", ":"))
    return os.environ["KF_OPERATOR_CHECK"]


def backup(run_id):
    if not re.fullmatch("[0-9]+", run_id):
        raise SystemExit("Invalid run ID")
    # manage backup uses SQLite's online backup and verifies integrity. Media and references are BLOBs.
    guest(f"""sudo -n sh -es <<'KF_BACKUP'
umask 077
dir=/var/backups/knownfaces/{run_id}
install -d -m 0700 /var/backups/knownfaces
mkdir -m 0700 "$dir"
cp -p /etc/knownfaces/policy.json "$dir/policy-before.json"
cp /opt/knownfaces-home/current/commit "$dir/home-before"
file=/tmp/kf-backup-{run_id}.db
trap 'docker exec knownfaces-home-local-1 rm -f "$file"' EXIT
docker exec knownfaces-home-local-1 python -m knownfaces.manage backup "$file"
docker cp "knownfaces-home-local-1:$file" "$dir/gallery.db"
chmod 0600 "$dir/gallery.db"
KF_BACKUP""")


def writer_access(cfg):
    # Verify existing app-only directory authorization using Graph GETs only.
    root = "https://graph.microsoft.com/v1.0/"

    def get(path):
        page = azure("rest", "--method", "get", "--url", root + path)
        if page.get("@odata.nextLink"):
            raise SystemExit("Cannot verify paginated operator permissions")
        return page

    client = os.environ["EXPECTED_CLIENT"]
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", client):
        raise SystemExit("Expected a dedicated operator client")
    me = get(f"servicePrincipals(appId='{client}')")["id"]
    graph = get(
        "servicePrincipals(appId='00000003-0000-0000-c000-000000000000')?$select=id,appRoles"
    )
    assigned = {
        x["appRoleId"]
        for x in get(f"servicePrincipals/{me}/appRoleAssignments")["value"]
        if x["resourceId"] == graph["id"]
    }
    roles = {
        x["value"] for x in graph["appRoles"] if x["id"] in assigned and x["isEnabled"]
    }
    if not roles & {
        "DelegatedPermissionGrant.ReadWrite.All",
        "Directory.ReadWrite.All",
    }:
        raise SystemExit("Existing operator lacks verified delegated-consent authority")
    if roles & {"Application.ReadWrite.All", "Directory.ReadWrite.All"}:
        return
    if "Application.ReadWrite.OwnedBy" not in roles:
        raise SystemExit("Existing operator lacks verified registration authority")
    from urllib.parse import urlencode

    for suffix in ("api", "chatgpt", "photo-review"):
        query = urlencode(
            {
                "$filter": f"displayName eq '{cfg['siteName']}-{suffix}'",
                "$select": "id,appId",
            }
        )
        for app in get("applications?" + query)["value"]:
            if me not in {
                x["id"]
                for x in get(f"applications/{app['id']}/owners?$select=id")["value"]
            }:
                raise SystemExit(
                    "Owned-by authority does not cover a release application"
                )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("step", choices=["writer", "plan", "backup", "home"])
    cli.add_argument("directory", type=Path)
    args = cli.parse_args()
    dest = args.directory
    dest.mkdir(parents=True, exist_ok=True)
    cpath = Path(os.environ["KF_OPERATOR_CONFIG"]).resolve()
    if cpath.is_relative_to(Path.cwd().resolve()):
        raise SystemExit("Operator configuration belongs outside the checkout")
    cfg = config(cpath)
    if (
        cfg["repository"] != os.environ["GITHUB_REPOSITORY"]
        or cfg["subscription"] != os.environ["AZURE_SUBSCRIPTION_ID"]
    ):
        raise SystemExit("Operator configuration disagrees with OIDC target")
    os.environ.update(
        KF_GROUP=cfg["resourceGroup"],
        KF_SITE=cfg["siteName"],
        KF_LOCATION=cfg["location"],
    )
    from scripts.production_release import target

    target(os.environ)
    account = azure("account", "show", "--subscription", cfg["subscription"])["user"]
    if (
        account.get("type") != "servicePrincipal"
        or account.get("name", "").lower() != os.environ["EXPECTED_CLIENT"].lower()
    ):
        raise SystemExit("Expected the configured noninteractive operator identity")
    cmd(["pwsh", "-NoProfile", "-Command", "exit 0"])
    with tempfile.TemporaryDirectory() as directory:
        private = Path(directory)
        home = snapshot(private)
        graph = graph_args(cpath, private)
        plan = graph_preview(graph)
        if args.step == "writer":
            writer_access(cfg)
            evidence("production-blocked")
            (dest / "writer.json").write_text(
                json.dumps({"graph": plan["digest"], "home": home})
            )
            return
        if args.step == "plan":
            evidence("production-blocked")
            module(
                "azure_release",
                "preview",
                "--target",
                "production-blocked",
                "--record",
                dest / "blocked.json",
            )
            (dest / "graph.json").write_text(json.dumps(plan))
            (dest / "home.json").write_text(json.dumps(home))
            return
        bundle = read(dest / "release.json")
        check_bundle(bundle, os.environ["RELEASE_DIGEST"], os.environ)
        if (
            home != bundle["home"]
            or plan != bundle["graph"]
            or digest(
                (
                    target(os.environ)[0]
                    + "/providers/Microsoft.Web/sites/"
                    + cfg["siteName"]
                ).lower()
            )
            != bundle["target_id_sha"]
        ):
            raise SystemExit("Home, target or Entra state changed after review")
        if args.step == "backup":
            fresh = evidence("production-blocked")
            module(
                "azure_release",
                "preview",
                "--target",
                "production-blocked",
                "--record",
                private / "blocked.json",
            )
            if read(private / "blocked.json") != bundle["blocked"]:
                raise SystemExit("Blocked what-if changed after approval")
            run_id = os.environ["GITHUB_RUN_ID"]
            baseline = private / "gateway-before.json"
            module("capture_gateway", "--config", cpath, "--output", baseline)
            backup(run_id)
            for name, content in [
                ("gateway-before.json", baseline.read_bytes()),
                ("graph-before.json", json.dumps(plan["diff"]).encode()),
            ]:
                guest(
                    f"sudo -n sh -c 'umask 077; set -C; cat > /var/backups/knownfaces/{run_id}/{name}'",
                    data=content,
                )
            output("evidence", fresh)
            return
        from scripts.azure_release import arm_properties
        from scripts.azure_release import azure_cli, run

        def arm(*args):
            return run(
                [
                    *azure_cli(),
                    *args,
                    "--subscription",
                    cfg["subscription"],
                    "--only-show-errors",
                ]
            )

        rid = f"/subscriptions/{cfg['subscription']}/resourceGroups/{cfg['resourceGroup']}/providers/Microsoft.Web/sites/{cfg['siteName']}"
        if (
            arm_properties(arm, rid).get("publicNetworkAccess") != "Disabled"
            or arm_properties(arm, rid + "/config/web").get(
                "ipSecurityRestrictionsDefaultAction"
            )
            != "Deny"
        ):
            raise SystemExit(
                "Home and directory changes require verified blocked ingress"
            )
        module(
            "configure_entra", *graph, "--apply", "--approved-digest", plan["digest"]
        )
        policy = private / "production-policy.json"
        generated = read(policy)
        if (
            generated["manage_enabled"]
            or "enroll" in generated["photo_review"]["permissions"]
        ):
            raise SystemExit("Refusing unexpected enrollment or management grant")
        user = next(
            x.split()[1]
            for x in cmd(["ssh", "-G", "knownfaces-release"]).decode().splitlines()
            if x.startswith("user ")
        )
        launcher = [
            "pwsh",
            "-NoProfile",
            "-File",
            "infra/home/Deploy-KnownFaces.ps1",
            "-Mode",
            "Existing",
            "-SshHost",
            "knownfaces-release",
            "-SshUser",
            user,
            "-Release",
            os.environ["GITHUB_SHA"],
            "-Apply",
        ]
        cmd([*launcher, "-Action", "Update"])
        cmd([*launcher, "-Action", "Policy", "-PolicyPath", str(policy)])
        after = snapshot(private)
        if (
            after["commit"] != os.environ["GITHUB_SHA"]
            or after["volume_sha"] != home["volume_sha"]
            or read(private / "policy.json") != generated
        ):
            raise SystemExit("Installed release, policy or gallery volume mismatch")
        verified = graph_preview(graph)["diff"]
        if any(
            any(verified[role][field].values())
            for role in ("photo-review", "chatgpt")
            for field in ("permissions", "singleUserGrant")
        ):
            raise SystemExit("Directory consent differs after apply")
        output("evidence", evidence("production"))


if __name__ == "__main__":
    main()
