import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import routine


def test_dispatch_is_owner_on_exact_protected_main():
    sha = "a" * 40
    env = dict(
        GITHUB_EVENT_NAME="workflow_dispatch",
        GITHUB_REF="refs/heads/main",
        GITHUB_REF_PROTECTED="true",
        GITHUB_RUN_ATTEMPT="1",
        GITHUB_ACTOR_ID="17",
        KF_OWNER_ID="17",
        GITHUB_SHA=sha,
    )
    branch = {"protected": True, "commit": {"sha": sha}}
    routine.guard(env, branch)
    for field, wrong in (
        ("GITHUB_EVENT_NAME", "push"),
        ("GITHUB_REF", "refs/heads/other"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_ACTOR_ID", "19"),
        ("GITHUB_SHA", "b" * 40),
    ):
        with pytest.raises(ValueError):
            routine.guard({**env, field: wrong}, branch)
    with pytest.raises(ValueError):
        routine.guard(env, dict(branch, protected=False))


def test_ci_provenance_and_tampered_download(monkeypatch, tmp_path):
    sha = "a" * 40
    run = dict(
        id=10,
        event="push",
        head_branch="main",
        head_sha=sha,
        path=".github/workflows/ci.yml",
        head_repository={"full_name": "a/r"},
        status="completed",
        conclusion="success",
    )

    def runs(**kw):
        monkeypatch.setattr(
            routine, "github_api", lambda _: {"workflow_runs": [dict(run, **kw)]}
        )

    runs()
    assert routine.ci_run("a/r", sha) == 10
    for key, val in (
        ("head_sha", "b" * 40),
        ("event", "pull_request"),
        ("path", "other.yml"),
        ("conclusion", "skipped"),
    ):
        runs(**{key: val})
        with pytest.raises(ValueError):
            routine.ci_run("a/r", sha)
    monkeypatch.setattr(routine, "github_api", lambda _: {"workflow_runs": []})
    with pytest.raises(ValueError):
        routine.ci_run("a/r", sha)
    monkeypatch.setattr(
        routine,
        "github_api",
        lambda _: {
            "artifacts": [
                dict(
                    id=1, name="tested-edge", expired=False, digest="sha256:" + "0" * 64
                )
            ]
        },
    )
    monkeypatch.setattr(
        subprocess, "run", lambda *a, stdout, **kw: stdout.write(b"changed")
    )
    with pytest.raises(ValueError, match="digest mismatch"):
        routine.download("a/r", 10, "tested-edge", ["gateway.zip"], tmp_path)


def test_wrong_site_and_package_account():
    sub = "00000000-0000-4000-8000-000000000044"
    group = f"/subscriptions/{sub}/resourceGroups/main"
    env = dict(
        AZURE_SUBSCRIPTION_ID=sub,
        KF_GROUP="main",
        KF_SITE="site",
        KF_PUBLISH_TARGETS=json.dumps(
            dict(production=group + "/providers/Microsoft.Web/sites/site")
        ),
        KF_ROUTINE_STORAGE_ID=group
        + "/providers/Microsoft.Storage/storageAccounts/kf1234567890123",
    )
    assert routine.target(env) == ("site", "kf1234567890123")
    with pytest.raises(SystemExit):
        routine.target(dict(env, KF_SITE="another"))
    with pytest.raises(ValueError):
        routine.target(
            dict(
                env,
                KF_ROUTINE_STORAGE_ID=env["KF_ROUTINE_STORAGE_ID"].replace(
                    "Groups/main", "Groups/other"
                ),
            )
        )


@pytest.mark.parametrize(
    "file",
    [
        "knownfaces/auth.py",
        "knownfaces/photo_store.py",
        "gateway/gateway.cjs",
        ".github/workflows/ci.yml",
        "infra/review-edge.bicep",
    ],
)
def test_routine_refuses_exceptional_changes(monkeypatch, file):
    base, head = "1" * 40, "2" * 40
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: None)

    def output(cmd):
        if "diff" in cmd:
            return file.encode() + b"\0"
        return (cmd[-1] + ":upstream.setTimeout(60000,").encode()

    monkeypatch.setattr(subprocess, "check_output", output)
    with pytest.raises(ValueError):
        routine.eligible(base, head)


def test_failed_smoke_restores_and_verifies_previous_package():
    stable = {"good": "old", "previous": "older", "candidate": None, "expires": 0}
    events = []

    def write(state, etag):
        events.append(("write", state["good"], state["candidate"], etag))
        return "next-tag"

    def smoke(ref):
        events.append(("verify", ref))
        if ref == "bad":
            raise SystemExit("protected route failed")

    with pytest.raises(SystemExit, match="protected route failed"):
        routine.rollout(stable, "old-tag", "bad", write, smoke)
    assert events == [
        ("verify", "old"),
        ("write", "old", "bad", "old-tag"),
        ("verify", "bad"),
        ("write", "old", None, "next-tag"),
        ("verify", "old"),
    ]


def test_workflow_is_dispatch_only_and_has_no_exceptional_access():
    flow = yaml.safe_load(Path(".github/workflows/routine.yml").read_text())
    assert set(flow.get("on", flow.get(True))) == {"workflow_dispatch"}
    job = flow["jobs"]["release"]
    assert job["environment"] == "knownfaces-routine"
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "id-token": "write",
    }
    for forbidden in (
        "production_operator",
        "azure_release",
        "configure_entra",
        "workflow run",
        "ssh ",
        "KF_APPLY_CLIENT_ID",
    ):
        assert forbidden not in str(job)


def test_ci_artifact_content_must_match_commit(monkeypatch, tmp_path):
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    _, zip_sha, code_sha = routine.package(sha)
    monkeypatch.setattr(routine, "ci_run", lambda *args: 10)

    def download(*args):
        (tmp_path / "release.json").write_text(
            json.dumps({"commit": sha, "zip": zip_sha, "code": code_sha})
        )
        (tmp_path / "gateway.zip").write_bytes(b"bytes from another build")

    monkeypatch.setattr(routine, "download", download)
    with pytest.raises(ValueError, match="Artifact differs"):
        routine.tested_edge("owner/repo", sha, tmp_path)


def test_rollback_from_unhealthy_current_package():
    stable = {"good": "unhealthy", "previous": "old"}
    written = []
    verified = []

    def smoke(ref):
        assert ref == "old"
        verified.append(ref)

    def write(state, etag):
        written.append(state)
        return "next"

    routine.rollout(stable, "current", "old", write, smoke, recovery=True)
    assert verified == ["old"] and written[-1]["good"] == "old"
