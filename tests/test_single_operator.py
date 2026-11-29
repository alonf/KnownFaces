import copy
import json

import pytest

from scripts import production_release as release
from scripts.azure_release import digest, release_parameters
from scripts.release_identity_gate import check


@pytest.fixture
def inputs():
    subscription = "00000000-0000-4000-8000-000000000002"
    group = f"/subscriptions/{subscription}/resourceGroups/test"
    site = group + "/providers/Microsoft.Web/sites/example"
    env = dict(
        AZURE_SUBSCRIPTION_ID=subscription,
        KF_GROUP="test",
        KF_SITE="example",
        KF_LOCATION="westus",
        KF_PUBLISH_TARGETS=json.dumps({"production": site}),
        GITHUB_SHA="2" * 40,
        GITHUB_RUN_ID="44",
        GITHUB_RUN_ATTEMPT="1",
        GITHUB_REPOSITORY="test/test",
        KF_OWNER_ID="17",
    )
    blocked = dict(
        commit=env["GITHUB_SHA"],
        state="production-blocked",
        package_sha="3" * 64,
        gateway_sha="4" * 64,
        template_sha="5" * 64,
        previous_settings_sha="6" * 64,
        site_revision_binding="7" * 64,
        changes=[],
        plan_sha="8" * 64,
    )
    params = release_parameters(
        "production-blocked",
        "example",
        "westus",
        blocked["package_sha"],
        blocked["gateway_sha"],
    )
    blocked["target_sha"] = digest([group, params])
    pre = dict(blocked, preflight_only=True)
    del pre["previous_settings_sha"]
    pre["preflight_identity_sha"] = "a" * 64
    return pre, "migration", env


@pytest.mark.parametrize("change", ["wrong-sha", "mode", "target", "write-manifest"])
def test_bundle_rejects_mismatches(inputs, change):
    pre, mode, env = inputs
    if change == "wrong-sha":
        pre["commit"] = "a" * 40
    elif change == "mode":
        mode = "unsafe"
    elif change == "target":
        env["KF_GROUP"] = "other"
    else:
        pre["previous_settings_sha"] = "b" * 64
    with pytest.raises(SystemExit):
        release.assemble(pre, mode, env, baseline="9" * 64)


def test_apply_identity_repeats_exact_preview(inputs):
    pre, _, _ = inputs
    bundle = release.assemble(*inputs, baseline="9" * 64)
    valid = dict(pre, preflight_identity_sha="b" * 64)
    release.check_apply_identity(bundle, valid)
    for replacement in (
        pre,
        dict(valid, plan_sha="0" * 64),
        dict(valid, commit="0" * 40),
        dict(valid, preflight_only=False),
    ):
        with pytest.raises(SystemExit):
            release.check_apply_identity(bundle, replacement)


def test_approval_is_for_this_owner_digest_main_and_run(inputs):
    bundle = release.assemble(*inputs, baseline="9" * 64)
    env = inputs[-1]
    seal = digest(bundle)
    branch = {"protected": True, "commit": {"sha": env["GITHUB_SHA"]}}
    approval = dict(
        state="approved",
        user={"id": 17},
        comment="approve " + seal,
        environments=[{"name": "knownfaces-production"}],
    )

    def api(path):
        return branch if path.endswith("/branches/main") else [approval]

    with pytest.raises(SystemExit):
        release.check_approval(bundle, "0" * 64, env, api)
    with pytest.raises(SystemExit):
        release.check_approval(dict(bundle, mode="routine"), seal, env, api)
    release.check_approval(bundle, seal, {**env, "GITHUB_ACTOR_ID": "17"}, api)
    for field, value in [
        ("comment", "approve"),
        ("user", {"id": 22}),
        ("state", "rejected"),
        ("environments", [{"name": "knownfaces-apply"}]),
    ]:
        original = approval[field]
        approval[field] = value
        with pytest.raises(SystemExit):
            release.check_approval(bundle, seal, env, api)
        approval[field] = original
    for field, value in [
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_RUN_ID", "45"),
        ("GITHUB_SHA", "a" * 40),
    ]:
        with pytest.raises(SystemExit):
            release.check_approval(bundle, seal, {**env, field: value}, api)
    branch["protected"] = False
    with pytest.raises(SystemExit):
        release.check_approval(bundle, seal, env, api)


def test_activation_rejects_foreign_resources_or_drift(inputs):
    bundle = release.assemble(*inputs, baseline="9" * 64)
    resources = bundle["activation_resources"]
    active = dict(
        bundle["blocked"],
        previous_settings_sha="5" * 64,
        state="production",
        target_sha=bundle["activation_target_sha"],
        changes=[
            dict(type=t, resource_id_sha=r, effect="Modify")
            for t, r in zip(
                ["microsoft.web/sites", "microsoft.web/sites/config"], resources
            )
        ],
    )
    release.check_activation(bundle, active)
    for field in ["target_sha", "package_sha", "template_sha", "commit", "gateway_sha"]:
        with pytest.raises(SystemExit):
            release.check_activation(bundle, dict(active, **{field: "other"}))
    drift = copy.deepcopy(active)
    drift["changes"][1]["resource_id_sha"] = "foreign"
    with pytest.raises(SystemExit):
        release.check_activation(bundle, drift)


def test_publish_requires_both_completed_jobs_on_same_run(inputs):
    manifest, _, env = inputs
    env = dict(
        env,
        OPERATION="publish-gateway",
        APPROVED_DIGEST=digest(manifest),
        IDENTITY_RUN=env["GITHUB_RUN_ID"],
    )
    run = dict(
        event="workflow_dispatch",
        path=".github/workflows/production.yml",
        head_branch="main",
        head_sha=env["GITHUB_SHA"],
        conclusion=None,
        status="in_progress",
        run_attempt=1,
    )
    jobs = [
        dict(name=f"read-only production preflight ({identity})", conclusion="success")
        for identity in ("preview", "apply")
    ]

    def api(path):
        return {"jobs": jobs} if "/jobs?" in path else run

    check(manifest, env, api)
    for field, value in [
        ("status", "waiting"),
        ("head_sha", "other"),
        ("event", "pull_request"),
        ("run_attempt", 2),
    ]:
        original = run[field]
        run[field] = value
        with pytest.raises(SystemExit):
            check(manifest, env, api)
        run[field] = original
    for result in ("skipped", "failure", None):
        jobs[1]["conclusion"] = result
        with pytest.raises(SystemExit):
            check(manifest, env, api)
    jobs.pop()
    with pytest.raises(SystemExit):
        check(manifest, env, api)


def test_emergency_close_only_changes_pinned_site(inputs, monkeypatch):
    bundle = release.assemble(*inputs, baseline="9" * 64)
    calls = []

    def azure(*args):
        calls.append(args)
        return {"properties": {"publicNetworkAccess": "Disabled"}}

    monkeypatch.setattr(release, "azure", azure)
    release.close_site(bundle, inputs[-1])
    assert [call[2] for call in calls] == ["patch", "get"]
    assert json.loads(calls[0][-1]) == {
        "properties": {"publicNetworkAccess": "Disabled"}
    }
    with pytest.raises(SystemExit):
        release.close_site(dict(bundle, target_id_sha="foreign"), inputs[-1])
    assert len(calls) == 2


def test_workflow_credentials_and_release_order():
    from pathlib import Path
    import yaml

    workflow = yaml.safe_load(Path(".github/workflows/production.yml").read_text())
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {}

    def deps(name):
        needs = jobs[name].get("needs", [])
        direct = {needs} if isinstance(needs, str) else set(needs)
        return direct.union(*(deps(job) for job in direct))

    assert {job for job in jobs if "owner" not in deps(job)} == {"preview", "owner"}
    assert jobs["preview"]["environment"] == "knownfaces-preview"
    assert not any(k in jobs["preview"] for k in ("strategy", "needs"))
    assert "github.ref_protected" in jobs["preview"]["if"]
    assert "refs/heads/main" in jobs["preview"]["if"]
    assert jobs["owner"]["environment"] == "knownfaces-production"
    assert jobs["owner"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["preview"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "id-token": "write",
    }
    expected_env = {
        "preview": "preview",
        "apply-readiness": "apply",
        "publisher-readiness": "publish",
        "block": "apply",
        "publish": "publish",
        "activate": "apply",
    }
    for name, job in jobs.items():
        assert job["runs-on"] == "ubuntu-24.04"
        if name != "preview":
            assert (
                "if" not in job
            )  # Default success() propagates skipped and failed prerequisites.
        operations = json.dumps(job["steps"])
        assert all(
            word not in operations
            for word in [
                "production_operator",
                "configure_entra",
                "ssh ",
                "graph.microsoft",
                "KF_OPERATOR_WRITE_CLIENT_ID",
            ]
        )
        if name in expected_env:
            assert job["environment"] == "knownfaces-" + expected_env[name]
            logins = [
                s for s in job["steps"] if s.get("uses", "").startswith("azure/login@")
            ]
            assert (
                len(logins) == 1
                and logins[0]["with"]["client-id"] == "${{ secrets.AZURE_CLIENT_ID }}"
            )
        else:
            assert (
                "id-token" not in job["permissions"] and "azure/login" not in operations
            )
    assert {"apply-readiness", "publisher-readiness"} <= deps("backup")
    assert "backup" in deps("block") and "block" in deps("publish")
    assert "publish" in deps("home") and "home" in deps("activate")
    opening = next(s for s in jobs["activate"]["steps"] if s.get("id") == "open")
    assert "if" not in opening and "activate-production" in opening["run"]
    assert jobs["home"]["permissions"]["statuses"] == "read"


def test_only_fresh_owner_success_for_exact_stage_can_unlock(inputs):
    from datetime import datetime, timezone

    bundle = release.assemble(*inputs, baseline="9" * 64)
    stage = "home"
    row = dict(
        context=release.receipt_context(bundle, stage),
        state="success",
        creator={"id": 17},
        description="a" * 64 + " " + "b" * 64,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    assert release.read_receipt([row], bundle, stage, "17")["settings_sha"] == "b" * 64
    for changed in [
        dict(row, creator={"id": 18}),
        dict(row, context=release.receipt_context(bundle, "backup")),
        dict(row, context=release.receipt_context(dict(bundle, run="45"), stage)),
    ]:
        assert release.read_receipt([changed], bundle, stage, "17") is None
    for rows in (
        [dict(row, state="failure")],
        [row, row],
        [dict(row, created_at="2020-01-01T00:00:00Z")],
    ):
        with pytest.raises(SystemExit):
            release.read_receipt(rows, bundle, stage, "17")


@pytest.mark.parametrize(
    "mode,fails", [("migration", True), ("routine", True), ("routine", False)]
)
def test_rollout_receipt_requires_verified_home(
    inputs, monkeypatch, tmp_path, mode, fails
):
    from scripts import production_operator as op

    pre, _, env = inputs
    bundle = release.assemble(pre, mode, env, baseline="9" * 64)
    calls = []
    home = dict(
        commit=(release.MIGRATION_BASE if mode == "migration" else env["GITHUB_SHA"]),
        volume_sha="f" * 64,
        policy_sha="0" * 64,
    )
    (tmp_path / "policy.json").write_text("{}")

    def record(name):
        return lambda *a, **k: calls.append(name)

    for name in (
        "check_approval",
        "wait_jobs",
        "module",
        "backup",
        "blocked_site",
        "verify_publisher_grant",
        "install_home",
    ):
        monkeypatch.setattr(op, name, record(name))
    monkeypatch.setattr(op, "snapshot", lambda *a: home)
    expected = dict(
        binding=bundle["blocked"]["site_revision_binding"], settings_sha="9" * 64
    )
    monkeypatch.setattr(op, "evidence", lambda *a: expected)

    def receipt(repo, bundle, stage, state, description):
        calls.append((stage, state))

    monkeypatch.setattr(op, "post_receipt", receipt)

    def graph_preview(*args):
        assert mode == "migration"
        return dict(digest=bundle["graph_sha"], diff=bundle["migration"])

    monkeypatch.setattr(op, "graph_preview", graph_preview)

    def rejected(*args):
        raise SystemExit("Installed policy mismatch")

    monkeypatch.setattr(op, "migrate", rejected)

    def routine(*a):
        assert mode == "routine"
        if fails and ("backup", "success") in calls:
            rejected()

    monkeypatch.setattr(op, "verify_routine", routine)

    def run():
        op.private_steps(
            bundle,
            digest(bundle),
            tmp_path / "config",
            {"repository": "test/test"},
            tmp_path,
            env,
        )

    if fails:
        with pytest.raises(SystemExit, match="policy mismatch"):
            run()
        assert calls[-1] == ("home", "failure") and ("home", "success") not in calls
    else:
        run()
        assert calls[-1] == ("home", "success")
    assert (
        calls.index("backup")
        < calls.index(("backup", "success"))
        < calls.index("blocked_site")
    )


def test_one_time_migration_preserves_previously_reviewed_grants(inputs):
    bundle = release.assemble(*inputs, baseline="9" * 64)
    delta = {"add": ["knownfaces.label"], "remove": []}
    assert bundle["migration"]["chatgpt"]["permissions"] == delta
    assert bundle["migration"]["chatgpt"]["singleUserGrant"] == delta
    assert bundle["migration"]["photo-review"]["desiredGrant"] == [
        "knownfaces.photo.view"
    ]
    assert "knownfaces.enroll" not in bundle["migration"]["chatgpt"]["desiredGrant"]


def test_workstation_requires_exact_scoped_blob_role(monkeypatch):
    from scripts import production_operator as op

    cfg = dict(
        subscription="sub", resourceGroup="group", siteName="site", trustGroup="trust"
    )
    container = "/account/blobServices/default/containers/gateway"
    row = {
        "scope": container,
        "principalId": "publisher",
        "roleDefinitionId": "/roles/writer",
    }
    verbs = [
        "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/" + v
        for v in ("read", "write")
    ]

    def arm(*args):
        if args[0] == "identity":
            return "publisher"
        if args[0] == "storage":
            return ["/account"]
        if args[0] == "role":
            return [row]
        return {
            "properties": {
                "permissions": [{"dataActions": verbs, "notDataActions": []}]
            }
        }

    monkeypatch.setattr(op, "azure", arm)
    op.verify_publisher_grant(cfg)
    verbs.pop()
    with pytest.raises(SystemExit):
        op.verify_publisher_grant(cfg)


def test_receipt_rejects_private_settings_drift(inputs):
    from datetime import datetime, timezone

    bundle = release.assemble(*inputs, baseline="9" * 64)
    row = dict(
        context=release.receipt_context(bundle, "backup"),
        state="success",
        creator={"id": 17},
        description=bundle["blocked"]["site_revision_binding"] + " " + "0" * 64,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    with pytest.raises(SystemExit):
        release.read_receipt([row], bundle, "backup", "17")
