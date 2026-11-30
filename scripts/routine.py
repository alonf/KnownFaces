"""Deliver the protected-main CI artifact to the private package container."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile

from scripts.azure_release import azure_cli
from scripts.package_gateway import package
from scripts.production_release import verify_edge
from scripts.release_identity_gate import github_api, publish_target_state


def require(ok, message):
    if not ok:
        raise ValueError(message)


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def guard(env, branch):
    require(
        env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
        and env["GITHUB_REF"] == "refs/heads/main"
        and env["GITHUB_REF_PROTECTED"] == "true"
        and env["GITHUB_RUN_ATTEMPT"] == "1"
        and env["GITHUB_ACTOR_ID"] == env["KF_OWNER_ID"]
        and branch["protected"]
        and branch["commit"]["sha"] == env["GITHUB_SHA"],
        "Dispatch once as the owner from the current protected main commit",
    )


def ci_run(repo, sha):
    require(re.fullmatch("[a-f0-9]{40}", sha), "Invalid release commit")
    path = f"repos/{repo}/actions/workflows/ci.yml/runs"
    runs = github_api(
        path + f"?head_sha={sha}&branch=main&event=push&status=success&per_page=1"
    )["workflow_runs"]
    require(len(runs) == 1, "No successful main push CI for this commit")
    run = runs[0]
    require(
        run["event"] == "push"
        and run["head_branch"] == "main"
        and run["head_sha"] == sha
        and run["head_repository"]["full_name"] == repo
        and run["path"] == ".github/workflows/ci.yml"
        and run["conclusion"] == "success"
        and run["status"] == "completed",
        "Wrong CI provenance",
    )
    return run["id"]


def download(repo, run, name, files, directory):
    route = f"repos/{repo}/actions"
    rows = github_api(f"{route}/runs/{run}/artifacts?name={name}")["artifacts"]
    require(
        len(rows) == 1 and rows[0]["name"] == name and not rows[0]["expired"],
        "Missing unique CI artifact",
    )
    artifact = rows[0]
    archive = directory / (name + ".zip")
    with archive.open("wb") as out:
        subprocess.run(
            ["gh", "api", f"{route}/artifacts/{artifact['id']}/zip"],
            stdout=out,
            check=True,
        )
    require(
        "sha256:" + file_hash(archive) == artifact["digest"],
        "GitHub artifact digest mismatch",
    )
    with ZipFile(archive) as z:
        require(sorted(z.namelist()) == sorted(files), "Unexpected artifact contents")
        z.extractall(directory)


def eligible(base, sha):
    for rev in (base, sha):
        require(re.fullmatch("[a-f0-9]{40}", rev), "Invalid baseline")
    subprocess.run(["git", "merge-base", "--is-ancestor", base, sha], check=True)
    paths = (
        subprocess.check_output(
            ["git", "diff", "--no-renames", "--name-only", "-z", base, sha]
        )
        .decode()
        .split("\0")
    )
    ordinary = {
        "README.md",
        "knownfaces/vision.py",
        "knownfaces/photo_alert.py",
        "knownfaces/static/style.css",
    }
    for path in filter(None, paths):
        if path == "gateway/gateway.cjs":

            def surface(rev):
                code = subprocess.check_output(["git", "show", rev + ":" + path])
                match = re.search(rb"upstream\.setTimeout\(([0-9]+),", code)
                require(
                    match and 1000 <= int(match[1]) <= 120000,
                    "Unsupported gateway timeout",
                )
                return code[: match.start(1)] + code[match.end(1) :]

            require(
                surface(base) == surface(sha),
                "Gateway security or protocol change requires exceptional release",
            )
        else:
            require(
                path in ordinary or path.startswith(("docs/", "tests/", "openspec/")),
                "Requires reviewed exceptional release: " + path,
            )


def tested_edge(repo, sha, directory):
    run = ci_run(repo, sha)
    download(repo, run, "tested-edge", ["gateway.zip", "release.json"], directory)
    ref = json.loads((directory / "release.json").read_bytes())
    source = subprocess.check_output(["git", "show", sha + ":gateway/gateway.cjs"])
    _, expected_zip, expected_code = package(sha, source)
    require(
        ref["commit"] == sha
        and ref["zip"] == expected_zip == file_hash(directory / "gateway.zip")
        and ref["code"] == expected_code,
        "Artifact differs from tested release",
    )
    return run, ref


def target(env):
    sub, group, site = (
        env[k] for k in ("AZURE_SUBSCRIPTION_ID", "KF_GROUP", "KF_SITE")
    )
    require(
        publish_target_state(sub, group, site, json.loads(env["KF_PUBLISH_TARGETS"]))
        == "production-blocked",
        "Unpinned site",
    )
    prefix = f"/subscriptions/{sub}/resourceGroups/{group}/providers/Microsoft.Storage/storageAccounts/"
    rid = env["KF_ROUTINE_STORAGE_ID"]
    require(
        rid.lower().startswith(prefix.lower())
        and re.fullmatch("kf[a-z0-9]{13}", rid[len(prefix) :]),
        "Unpinned storage target",
    )
    return site, rid[len(prefix) :]


class Blobs:
    def __init__(self, account, folder):
        self.account, self.folder = account, folder

    def az(self, verb, name, *args):
        out = subprocess.check_output(
            [
                *azure_cli(),
                "storage",
                "blob",
                verb,
                "--account-name",
                self.account,
                "--container-name",
                "routine",
                "--name",
                name,
                "--auth-mode",
                "login",
                "--only-show-errors",
                *args,
            ]
        )
        return out.decode().strip()

    def read(self, name):
        etag = self.az("show", name, "--query", "properties.etag", "-o", "tsv")
        path = self.folder / "download.json"
        self.az(
            "download",
            name,
            "--file",
            str(path),
            "--overwrite",
            "true",
            "--if-match",
            etag,
            "-o",
            "none",
        )
        return json.loads(path.read_bytes()), etag

    def put(self, name, state, etag):
        path = self.folder / "pointer.json"
        path.write_text(json.dumps(state))
        self.az(
            "upload",
            name,
            "--file",
            str(path),
            "--overwrite",
            "true",
            "--if-match",
            etag,
            "-o",
            "none",
        )
        actual, newtag = self.read(name)
        require(actual == state, "Concurrent release or pointer mismatch")
        return newtag

    def package(self, ref):
        name = ref["zip"] + ".zip"
        if self.az("exists", name, "--query", "exists", "-o", "tsv").lower() == "false":
            self.az(
                "upload",
                name,
                "--file",
                str(self.folder / "gateway.zip"),
                "--if-none-match",
                "*",
                "-o",
                "none",
            )
        path = self.folder / "verify.zip"
        self.az(
            "download", name, "--file", str(path), "--overwrite", "true", "-o", "none"
        )
        require(file_hash(path) == ref["zip"], "Published bytes differ from CI")


def rollout(state, etag, next_ref, write, smoke, *, recovery=False):
    good = state["good"]
    require(
        not state.get("candidate") or state["expires"] <= time.time() * 1000,
        "Another release is active",
    )
    if not recovery:
        smoke(good)
    stable = dict(state, candidate=None, expires=0)
    if next_ref == good:
        return
    trial = dict(stable, candidate=next_ref, expires=int((time.time() + 480) * 1000))
    # A lost response or runner cancellation leaves an expiring trial. CAS protects other deployments.
    trial_tag = write(trial, etag)
    try:
        smoke(next_ref)
        require(time.time() * 1000 < trial["expires"], "Trial expired")
        write(dict(stable, good=next_ref, previous=good), trial_tag)
    except (Exception, SystemExit):
        write(stable, trial_tag)
        smoke(good)
        print("Restored and verified last known-good package", good, flush=True)
        raise


def main():
    op = argparse.ArgumentParser()
    op.add_argument("operation", choices=("deploy", "rollback"))
    args = op.parse_args()
    env = os.environ
    repo, sha = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"]

    def owner():
        guard(env, github_api(f"repos/{repo}/branches/main"))

    owner()
    site, account = target(env)
    base = env["KF_ROUTINE_BASE"]
    controls = env.get("KF_ROUTINE_POLICY_BASE") or base
    if args.operation == "deploy":
        eligible(controls, sha)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        if args.operation == "deploy":
            _, tested = tested_edge(repo, sha, folder)
        root = env["KF_ROUTINE_ROOT"]
        require(re.fullmatch("[a-f0-9]{64}", root), "Invalid seed package")
        storage = Blobs(account, folder)
        name = root + ".json"
        if (
            storage.az("exists", name, "--query", "exists", "-o", "tsv").lower()
            == "false"
        ):
            require(args.operation == "deploy", "No successful package to roll back")
            source = subprocess.check_output(
                ["git", "show", base + ":gateway/gateway.cjs"]
            )
            _, basezip, basecode = package(base, source)
            require(
                basezip == root,
                "Bootstrap package does not match reviewed cutover commit",
            )
            verify_edge(site, basecode, attempts=1)
            seed = dict(
                root=root,
                site=site + ".azurewebsites.net",
                baseline=base,
                good=dict(commit=base, zip=root, code=basecode),
                previous=None,
                candidate=None,
                expires=0,
            )
            seedfile = folder / "seed.json"
            seedfile.write_text(json.dumps(seed))
            storage.az(
                "upload",
                name,
                "--file",
                str(seedfile),
                "--if-none-match",
                "*",
                "-o",
                "none",
            )
        state, etag = storage.read(name)
        require(
            state["site"] == site + ".azurewebsites.net"
            and state["root"] == root
            and state["baseline"] == base,
            "Package pointer belongs to another cutover",
        )
        ref = (
            state.get("previous")
            if args.operation == "rollback"
            else {k: tested[k] for k in ("commit", "zip", "code")}
        )
        require(
            ref and all(re.fullmatch("[a-f0-9]{64}", ref[k]) for k in ("code", "zip")),
            "Missing package descriptor",
        )
        if args.operation == "deploy":
            good = state["good"]
            require(
                re.fullmatch("[a-f0-9]{40}", good["commit"]), "Invalid installed commit"
            )
            if not state.get("candidate") and not subprocess.check_output(
                ["git", "diff", "--name-only", good["commit"], sha, "--", "gateway"]
            ):
                source = subprocess.check_output(
                    ["git", "show", good["commit"] + ":gateway/gateway.cjs"]
                )
                expected = hashlib.sha256(
                    ("// KnownFaces release " + good["commit"] + "\n").encode()
                    + source.replace(b"\r\n", b"\n")
                ).hexdigest()
                require(
                    good["code"] == expected, "Unexpected installed gateway descriptor"
                )
                verify_edge(site, expected, attempts=1)
                print("Verified existing gateway", good["commit"], "for release", sha)
                return
            storage.package(ref)
        else:
            previous = ref["commit"]
            if previous != base:
                eligible(controls, previous)
            source = subprocess.check_output(
                ["git", "show", previous + ":gateway/gateway.cjs"]
            )
            _, zip_sha, code_sha = package(previous, source)
            require(
                (ref["zip"], ref["code"]) == (zip_sha, code_sha),
                "Unverified rollback descriptor",
            )
        owner()

        def smoke(desc):
            # Give the verified loader time to see the CAS update. Never retry an authorization failure.
            import http.client

            until = time.monotonic() + 100
            while time.monotonic() < until:
                conn = http.client.HTTPSConnection(state["site"], timeout=5)
                try:
                    conn.request("GET", "/.well-known/oauth-protected-resource/mcp")
                    if (
                        conn.getresponse().getheader("X-KnownFaces-Gateway-SHA256")
                        == desc["code"]
                    ):
                        break
                finally:
                    conn.close()
                time.sleep(3)
            verify_edge(site, desc["code"], attempts=1)

        rollout(
            state,
            etag,
            ref,
            lambda s, e: storage.put(name, s, e),
            smoke,
            recovery=args.operation == "rollback",
        )
        print("Verified", site, ref["commit"], ref["code"])


if __name__ == "__main__":
    main()
