"""Run the approved private release steps from the owner's trusted workstation."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts.azure_release import digest
from scripts.bootstrap_infra import azure, config
from scripts.production_release import (
    MIGRATION_BASE,
    check_approval,
    read,
    receipt_context,
    target,
)
from scripts.release_identity_gate import IDENTITY_STEPS, github_api, steps_succeeded


def cmd(args, *, data=None):
    result = subprocess.run(args, capture_output=True, input=data)
    if result.returncode:
        raise SystemExit(
            f"{Path(args[0]).stem} {args[2] if args[1:2] == ['-m'] else ''} failed on the workstation (exit {result.returncode})"
        )
    return result.stdout


def module(name, *args):
    return cmd([sys.executable, "-m", "scripts." + name, *map(str, args)])


def workstation_ssh(record_path, private):
    record = read(record_path)
    addr = ipaddress.IPv4Address(record["address"])
    if not any(
        addr in ipaddress.ip_network(net)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise SystemExit("Expected the private Hyper-V guest address")
    alias, user = record["alias"], record["user"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", alias) or not re.fullmatch(
        r"[a-z_][a-z0-9_-]*", user
    ):
        raise SystemExit("Invalid private guest record")
    line = record["knownHostsLine"].strip()
    if not re.fullmatch(re.escape(alias) + r" ssh-ed25519 [A-Za-z0-9+/]+=*", line):
        raise SystemExit("Expected the independently pinned guest host key")
    hosts = private / "known_hosts"
    hosts.write_text(line + "\n", encoding="ascii")
    conf = private / "ssh_config"
    conf.write_text(
        f'Host knownfaces-release\n  HostName {addr}\n  User {user}\n  HostKeyAlias {alias}\n  UserKnownHostsFile "{hosts.as_posix()}"\n  GlobalKnownHostsFile none\n  StrictHostKeyChecking yes\n  BatchMode yes\n',
        encoding="utf8",
    )
    os.environ["KF_RELEASE_SSH_CONFIG"] = str(conf)


def guest(command, *, data=None):
    return cmd(
        [
            "ssh",
            "-F",
            os.environ["KF_RELEASE_SSH_CONFIG"],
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


def snapshot(private, enrollment_policy_sha=None):
    policy = guest("sudo -n cat /etc/knownfaces/policy.json")
    (private / "policy.json").write_bytes(policy)
    data = json.loads(policy)
    policy_sha = hashlib.sha256(policy).hexdigest()
    enrollment = "enroll" in (data.get("photo_review") or {}).get("permissions", [])
    if data.get("manage_enabled") or (
        (enrollment or enrollment_policy_sha is not None)
        and (not enrollment or enrollment_policy_sha != policy_sha)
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
    hcm = (
        guest("sudo -n grep '^KF_HCM_IMAGE=' /opt/knownfaces-home/current/images.env")
        .decode()
        .strip()
    )
    listener = re.fullmatch(r"KF_HCM_IMAGE=knownfaces-home-hcm:([a-f0-9]{40})", hcm)
    if not listener:
        raise SystemExit("Unknown installed relay image")
    for service in ("local", "mcp", "listener"):
        detail = (
            guest(
                "sudo -n docker inspect --format '{{.State.Health.Status}} {{index .Config.Labels \"org.opencontainers.image.revision\"}}' knownfaces-home-"
                + service
                + "-1"
            )
            .decode()
            .strip()
        )
        if detail != "healthy " + (listener[1] if service == "listener" else sha):
            raise SystemExit(
                "Unhealthy container or unexpected image revision: " + service
            )
    guest("curl -fsS --max-time 5 http://127.0.0.1:8093/health")
    return {
        "commit": sha,
        "policy_sha": policy_sha,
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
    return data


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
    guest(
        f"sudo -n python3 - /var/backups/knownfaces/{run_id}/gallery.db",
        data=Path(__file__).with_name("verify_gallery_restore.py").read_bytes(),
    )


def wait_steps(repo, bundle, names):
    path = f"repos/{repo}/actions/runs/{bundle['run']}"
    until = time.monotonic() + 3300
    while time.monotonic() < until:
        run = github_api(path)
        if (
            run["path"] != ".github/workflows/production.yml"
            or run["event"] != "workflow_dispatch"
            or run["head_sha"] != bundle["blocked"]["commit"]
            or run["head_branch"] != "main"
            or run["run_attempt"] != 1
            or run["status"] not in ("in_progress", "queued", "waiting")
        ):
            raise SystemExit(
                "Expected the active first attempt of the approved production run"
            )
        jobs = github_api(path + "/jobs?filter=latest&per_page=100")["jobs"]
        if steps_succeeded(jobs, names):
            return
        time.sleep(15)
    raise SystemExit("GitHub release stage timed out")


def post_receipt(repo, bundle, stage, state, description):
    body = {
        "state": state,
        "context": receipt_context(bundle, stage),
        "description": description,
    }
    cmd(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repo}/statuses/{bundle.get('workflow_sha') or bundle['blocked']['commit']}",
            "--input",
            "-",
        ],
        data=json.dumps(body).encode(),
    )


def blocked_site(cfg, *, web_default="Deny"):
    from scripts.azure_release import publication_ingress, azure_cli, run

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
    if publication_ingress(arm, rid) != ("Disabled", web_default, "Deny"):
        raise SystemExit("Unexpected public, web or SCM ingress configuration")


def verify_publisher_grant(cfg):
    # Use the operator's existing ARM inventory access after the gate, before backup.
    sub, group = cfg["subscription"], cfg["resourceGroup"]
    principal = azure(
        "identity",
        "show",
        "--subscription",
        sub,
        "-g",
        cfg["trustGroup"],
        "-n",
        cfg["siteName"] + "-publish",
        "--query",
        "principalId",
    )
    accounts = azure(
        "storage",
        "account",
        "list",
        "--subscription",
        sub,
        "-g",
        group,
        "--query",
        "[].id",
    )
    if len(accounts) != 1:
        raise SystemExit("Expected the dedicated package account")
    scope = accounts[0] + "/blobServices/default/containers/gateway"
    assignments = azure(
        "role", "assignment", "list", "--subscription", sub, "--scope", scope
    )
    prefix = "microsoft.storage/storageaccounts/blobservices/containers/blobs/"
    for assignment in assignments:
        if (
            assignment["scope"].lower() != scope.lower()
            or assignment["principalId"] != principal
            or assignment.get("condition")
        ):
            continue
        definition = azure(
            "rest",
            "--method",
            "get",
            "--url",
            "https://management.azure.com"
            + assignment["roleDefinitionId"]
            + "?api-version=2022-04-01",
        )
        for grant in definition["properties"]["permissions"]:
            if {x.lower() for x in grant["dataActions"]} == {
                prefix + "read",
                prefix + "write",
            } and not grant["notDataActions"]:
                return
    raise SystemExit(
        "Missing scoped publisher read/write grant on the reviewed package container"
    )


def check_production_policy(path, cfg, *, browser_enrollment=False):
    from knownfaces.remote_policy import RemotePolicy

    policy = RemotePolicy.load(path)
    photo = policy.photo_review
    origin = "https://" + cfg["siteName"] + ".azurewebsites.net"
    if (
        not photo
        or not photo.browser_client_id
        or photo.app_origin != origin
        or photo.network != "internet"
        or str(policy.authorized_user_oid) != cfg["authorizedUser"]
        or policy.resource != origin + "/mcp"
        or policy.manage_enabled
        or not policy.read_enabled
        or not policy.recognize_enabled
        or set(photo.permissions)
        != (
            {"intake", "label", "enroll"} if browser_enrollment else {"intake", "label"}
        )
    ):
        raise SystemExit(
            "Installed production policy does not match the reviewed permissions"
        )


def check_policy_mounts(policy_path):
    expected = hashlib.sha256(policy_path.read_bytes()).hexdigest()
    for service, path in (("mcp", "/policy.json"), ("local", "/review/policy.json")):
        if (
            guest(f"sudo -n docker exec knownfaces-home-{service}-1 sha256sum {path}")
            .decode()
            .split()[0]
            != expected
        ):
            raise SystemExit(
                "Effective container policy differs from the installed policy"
            )


def check_browser_ready():
    guest(
        "sudo -n docker exec -i knownfaces-home-mcp-1 python -",
        data=Path(__file__).with_name("check_home_review.py").read_bytes(),
    )


def verify_routine(home, private, cfg, release, cpath):
    check_policy_mounts(private / "policy.json")
    enrollment = cfg.get("ownerEnrollmentPolicySha256") is not None
    check_production_policy(private / "policy.json", cfg, browser_enrollment=enrollment)
    if enrollment:
        module(
            "configure_entra",
            *graph_args(cpath, private),
            "--require-browser-signin",
            "--verify-browser-enrollment",
        )
    cmd(["git", "merge-base", "--is-ancestor", home["commit"], release])


def install_home(release, policy=None):
    user = next(
        x.split()[1]
        for x in cmd(
            [
                "ssh",
                "-F",
                os.environ["KF_RELEASE_SSH_CONFIG"],
                "-G",
                "knownfaces-release",
            ]
        )
        .decode()
        .splitlines()
        if x.startswith("user ")
    )
    launcher = [
        "pwsh",
        "-NoProfile",
        "-File",
        "infra/home/Deploy-KnownFaces.ps1",
        "-Mode",
        "Existing",
        "-SshConfigFile",
        os.environ["KF_RELEASE_SSH_CONFIG"],
        "-SshHost",
        "knownfaces-release",
        "-SshUser",
        user,
        "-Release",
        release,
        "-Apply",
    ]
    cmd([*launcher, "-Action", "Update"])
    if policy is not None:
        cmd([*launcher, "-Action", "Policy", "-PolicyPath", str(policy)])


def migrate(graph, plan, release, private, cfg):
    module("configure_entra", *graph, "--apply", "--approved-digest", plan["digest"])
    policy = private / "production-policy.json"
    check_production_policy(policy, cfg)
    install_home(release, policy)


def private_steps(bundle, seal, cpath, cfg, private, env, recover_from=None):
    repo = cfg["repository"]
    release = env["GITHUB_SHA"]
    check_approval(bundle, seal, env, github_api)
    wait_steps(
        repo,
        bundle,
        IDENTITY_STEPS,
    )
    # A receipt is issued only after each local stage completes successfully.
    stage = "backup"
    pin = (
        cfg.get("ownerEnrollmentPolicySha256") if bundle["mode"] == "routine" else None
    )
    try:
        verify_publisher_grant(cfg)
        home = snapshot(private, pin)
        if bundle["mode"] == "migration":
            if home["commit"] != MIGRATION_BASE:
                raise SystemExit(
                    "Unexpected migration baseline. Review the installed release."
                )
            graph = graph_args(cpath, private)
            plan = graph_preview(graph)
            (private / "graph-before.json").write_text(json.dumps(plan, indent=2))
            if (
                plan["diff"] != bundle["migration"]
                or plan["digest"] != bundle["graph_sha"]
            ):
                raise SystemExit(
                    "Access diff differs. Review graph-before.json privately before a new release."
                )
        else:
            verify_routine(home, private, cfg, release, cpath)
        fresh = evidence("production-blocked")
        if (
            fresh["binding"] != bundle["blocked"]["site_revision_binding"]
            or fresh["settings_sha"] != bundle["blocked"]["previous_settings_sha"]
        ):
            raise SystemExit("Site revision changed after the approved preview")
        if recover_from:
            blocked_site(cfg)
        module(
            "capture_gateway",
            "--config",
            cpath,
            "--output",
            private / "gateway-before.json",
            *(["--recover-from", recover_from] if recover_from else []),
        )
        (private / "home-before.json").write_text(json.dumps(home))
        (private / "policy-before.json").write_bytes(
            (private / "policy.json").read_bytes()
        )
        backup(bundle["run"])
        post_receipt(
            repo,
            bundle,
            stage,
            "success",
            fresh["binding"] + " " + fresh["settings_sha"],
        )
        stage = "home"
        wait_steps(repo, bundle, ["Publish reviewed gateway"])
        check_approval(bundle, seal, env, github_api)
        blocked_site(cfg)
        if snapshot(private, pin) != home:
            raise SystemExit("Home changed since backup")
        if bundle["mode"] == "migration":
            if graph_preview(graph) != plan:
                raise SystemExit("Directory state changed since backup")
            migrate(graph, plan, release, private, cfg)
            after = snapshot(private)
            if (
                after["commit"] != release
                or after["volume_sha"] != home["volume_sha"]
                or read(private / "policy.json")
                != read(private / "production-policy.json")
            ):
                raise SystemExit("Installed release, gallery volume or policy mismatch")
            check_policy_mounts(private / "policy.json")
            verified = graph_preview(graph)["diff"]
            if (
                any(
                    any(verified[role][field].values())
                    for role in ("chatgpt", "photo-review")
                    for field in ("permissions", "singleUserGrant")
                )
                or verified["api"]["scopes"]["add"]
                or verified["photo-review"]["redirect"] != "keep"
            ):
                raise SystemExit("Directory verification failed")
        else:
            if home["commit"] != release:
                install_home(release)
            after = snapshot(private, pin)
            if after != dict(home, commit=release):
                raise SystemExit(
                    "Routine update changed the policy, gallery volume or installed revision"
                )
            verify_routine(after, private, cfg, release, cpath)
        check_browser_ready()
        blocked_site(cfg)
        fresh = evidence("production")
        post_receipt(
            repo,
            bundle,
            stage,
            "success",
            fresh["binding"] + " " + fresh["settings_sha"],
        )
    except (Exception, SystemExit, KeyboardInterrupt):
        post_receipt(
            repo,
            bundle,
            stage,
            "failure",
            "Workstation stopped. Consult private recovery record.",
        )
        raise


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", required=True, type=Path)
    cli.add_argument("--connection", required=True, type=Path)
    cli.add_argument("--run", required=True)
    cli.add_argument("--digest", required=True)
    cli.add_argument(
        "--recover-from",
        help="Reuse the verified active gateway backup from the run that blocked ingress",
    )
    args = cli.parse_args()
    if (
        os.environ.get("GITHUB_ACTIONS")
        or not re.fullmatch("[0-9]+", args.run)
        or not re.fullmatch("[0-9a-f]{64}", args.digest)
    ):
        cli.error("Run on the trusted workstation with the approved run ID and digest")
    cpath = args.config.resolve()
    if cpath.is_relative_to(Path.cwd().resolve()):
        cli.error("Private configuration must be outside the checkout")
    cfg = config(cpath)
    repo = cfg["repository"]
    if cmd(["git", "status", "--porcelain"]).strip():
        cli.error("Use a clean checkout of the reviewed release")
    sha = cmd(["git", "rev-parse", "HEAD"]).decode().strip()
    owner = str(github_api("users/" + cfg["reviewer"])["id"])
    if str(github_api("user")["id"]) != owner:
        cli.error("The workstation gh session must be the configured owner")
    env = dict(
        GITHUB_REPOSITORY=repo,
        GITHUB_SHA=sha,
        GITHUB_RUN_ID=args.run,
        GITHUB_RUN_ATTEMPT="1",
        KF_OWNER_ID=owner,
    )
    # Download data only. Never execute code supplied by an artifact.
    with tempfile.TemporaryDirectory() as tmp:
        cmd(
            [
                "gh",
                "run",
                "download",
                args.run,
                "-R",
                repo,
                "-n",
                "reviewed-release",
                "-D",
                tmp,
            ]
        )
        bundle = read(Path(tmp) / "release.json")
    check_approval(bundle, args.digest, env, github_api)
    pins = cfg.get(
        "publishTargets",
        {
            "production": f"/subscriptions/{cfg['subscription']}/resourceGroups/{cfg['resourceGroup']}/providers/Microsoft.Web/sites/{cfg['siteName']}"
        },
    )
    os.environ.update(
        AZURE_SUBSCRIPTION_ID=cfg["subscription"],
        KF_GROUP=cfg["resourceGroup"],
        KF_SITE=cfg["siteName"],
        KF_LOCATION=cfg["location"],
        KF_PUBLISH_TARGETS=json.dumps(pins),
    )
    group, site = target(os.environ)
    if (group + "/providers/Microsoft.Web/sites/" + site).lower() != bundle["target"]:
        cli.error("Private configuration differs from approved ARM target")
    private = cpath.parent / ("release-" + args.run)
    private.mkdir(mode=0o700, exist_ok=False)
    (private / "release.json").write_text(json.dumps(bundle), encoding="utf8")
    workstation_ssh(args.connection, private)
    private_steps(bundle, args.digest, cpath, cfg, private, env, args.recover_from)
    print(
        "Workstation verification complete. Follow activation and HTTPS checks in the approved run."
    )


if __name__ == "__main__":
    main()
