import copy
import json
import sqlite3
from contextlib import closing

import pytest

from scripts import production_release as release
from scripts.azure_release import digest, release_parameters
from scripts.release_identity_gate import check
from scripts.verify_gallery_restore import verify_restore


@pytest.mark.parametrize("pin", [None, "0" * 64])
def test_enrollment_policy_requires_approved_bytes(tmp_path, monkeypatch, pin):
    from scripts import production_operator as op

    def read_policy(command):
        assert command == "sudo -n cat /etc/knownfaces/policy.json"
        return b'{"photo_review":{"permissions":["intake","label","enroll"]}}'

    monkeypatch.setattr(op, "guest", read_policy)
    with pytest.raises(SystemExit, match="enrollment"):
        op.snapshot(tmp_path, pin)


@pytest.mark.parametrize("person", [1, 2])
def test_gallery_restore_checks_a_disposable_copy(tmp_path, person):
    backup = tmp_path / "gallery.db"
    with closing(sqlite3.connect(backup)) as db:
        db.executescript("""
            CREATE TABLE people(id INTEGER PRIMARY KEY);
            CREATE TABLE samples(id INTEGER PRIMARY KEY);
            CREATE TABLE snapshots(id INTEGER PRIMARY KEY);
            CREATE TABLE ring_sightings(person INTEGER REFERENCES people);
            INSERT INTO people VALUES(1);
        """)
        db.execute("INSERT INTO ring_sightings VALUES(?)", (person,))
        db.commit()
    original = backup.read_bytes()
    if person == 1:
        verify_restore(backup)
    else:
        with pytest.raises(ValueError, match="foreign key"):
            verify_restore(backup)
    assert backup.read_bytes() == original
    assert list(tmp_path.iterdir()) == [backup]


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
    from scripts.release_identity_gate import DEPLOY_JOB, IDENTITY_STEPS

    steps = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in IDENTITY_STEPS
    ]
    jobs = [
        dict(name="read-only production preflight (preview)", conclusion="success"),
        dict(name=DEPLOY_JOB, status="in_progress", steps=steps),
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
        steps[1]["conclusion"] = result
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

    assert set(jobs) == {"preview", "deploy"}
    preview, deploy = jobs["preview"], jobs["deploy"]
    assert preview["environment"] == "knownfaces-preview"
    assert "needs" not in preview and "strategy" not in preview
    assert (
        "github.ref_protected" in preview["if"] and "refs/heads/main" in preview["if"]
    )
    assert (
        deploy["environment"] == "knownfaces-production"
        and deploy["needs"] == "preview"
    )
    assert "if" not in deploy
    for job in jobs.values():
        assert (
            job["runs-on"] == "ubuntu-24.04"
            and job["permissions"]["id-token"] == "write"
        )
        assert (
            job["permissions"]["contents"] == "read"
            and job["permissions"]["actions"] == "read"
        )
        assert all(
            word not in json.dumps(job)
            for word in [
                "production_operator",
                "configure_entra",
                "ssh ",
                "graph.microsoft",
            ]
        )
    assert "KF_APPLY_CLIENT_ID" not in str(
        preview
    ) and "KF_PUBLISH_CLIENT_ID" not in str(preview)
    assert deploy["permissions"]["statuses"] == "read"
    steps = deploy["steps"]
    names = [s.get("name") for s in steps]
    sequence = [
        "Verify owner approval",
        "Authenticate apply identity",
        "Validate apply identity",
        "Authenticate publish identity",
        "Validate publisher identity",
        "Wait for workstation backup",
        "Block ingress",
        "Publish reviewed gateway",
        "Wait for verified home release",
        "Compare activation to the approved predicates",
        "Open reviewed ingress",
        "Verify running gateway and HTTPS routes",
        "Close unverified ingress",
    ]
    assert [n for n in names if n in sequence] == sequence
    publisher_step = steps[names.index("Validate publisher identity")]
    assert "scripts.publish_gateway --check-ingress-read" in publisher_step["run"]
    assert publisher_step["env"]["AZURE_CONFIG_DIR"].endswith("/kf-publish")
    for step in steps:
        if step.get("uses", "").startswith("azure/login@"):
            assert steps.index(step) > names.index("Verify owner approval")
            role = "publish" if "publish identity" in step["name"] else "apply"
            assert (
                step["with"]["client-id"]
                == "${{ secrets.KF_" + role.upper() + "_CLIENT_ID }}"
            )
            assert step["env"]["AZURE_CONFIG_DIR"].endswith("/kf-" + role)
        if "if" in step:
            assert step["run"].endswith("production_release close")
    assert "steps.verify.outcome != 'success'" in steps[-1]["if"]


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
        "wait_steps",
        "module",
        "backup",
        "blocked_site",
        "verify_publisher_grant",
        "install_home",
        "check_browser_ready",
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
        assert calls.count("check_browser_ready") == 1
        assert (
            calls.index(("backup", "success"))
            < calls.index("check_browser_ready")
            < calls.index(("home", "success"))
        )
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


@pytest.mark.parametrize("actual", ["approved", "stale", "absent", "duplicate"])
def test_live_fingerprint_required_even_when_routes_are_correct(monkeypatch, actual):
    from types import SimpleNamespace

    expected = "a" * 64
    values = {
        "approved": expected,
        "stale": "b" * 64,
        "absent": None,
        "duplicate": expected + ", " + expected,
    }

    class Connection:
        def __init__(self, host, timeout):
            self.host = host

        def request(self, method, path):
            self.path = path

        def getresponse(self):
            status = 404
            if self.path.startswith(("/photos", "/.well-known")):
                status = 200
            if self.path.startswith(("/mcp", "/v1/photo-review")):
                status = 401
            headers = {
                "X-KnownFaces-Gateway-SHA256": values[actual],
                "WWW-Authenticate": "Bearer",
            }
            return SimpleNamespace(
                status=status,
                getheader=headers.get,
                read=lambda _: json.dumps(
                    {"resource": "https://" + self.host + "/mcp"}
                ).encode(),
            )

        def close(self):
            pass

    monkeypatch.setattr(release.http.client, "HTTPSConnection", Connection)
    if actual == "approved":
        release.verify_edge("fixture", expected)
    else:
        with pytest.raises(SystemExit, match="Running gateway"):
            release.verify_edge("fixture", expected)


def test_cutover_checks_entire_federated_trust(monkeypatch):
    from scripts import bootstrap_infra as bootstrap

    c = dict(
        repository="owner/test",
        siteName="fixture",
        subscription="test",
        trustGroup="test-trust",
    )
    subject = "repo:owner@17/test@22"
    prefix = subject + ":environment:knownfaces-"

    def credential(env):
        return dict(
            name="github-environment",
            issuer="https://token.actions.githubusercontent.com",
            audiences=["api://AzureADTokenExchange"],
            subject=prefix + env,
        )

    bindings = {
        r: [credential("preview" if r == "preview" else "production")]
        for r in ("preview", "apply", "publish")
    }
    monkeypatch.setattr(
        bootstrap, "azure", lambda *args: bindings[args[-1].removeprefix("fixture-")]
    )
    bootstrap.verify_federation(c, subject)
    for r in ("apply", "publish"):
        bindings[r].append(credential(r))
        with pytest.raises(SystemExit):
            bootstrap.verify_federation(c, subject, migrating=True)
        bindings[r].pop()
        bindings[r] = [credential(r)]
        bootstrap.verify_federation(c, subject, migrating=True)
        with pytest.raises(SystemExit):
            bootstrap.verify_federation(c, subject)
        bindings[r] = [credential("production")]
    for role in bindings:
        bindings[role] = [
            dict(
                credential(role),
                subject="repo:owner/test:environment:knownfaces-" + role,
            )
        ]
    assert len(bootstrap.verify_federation(c, subject, migrating=True)) == 3
    with pytest.raises(SystemExit):
        bootstrap.verify_federation(c, subject)
    bindings["preview"] = [credential("production")]
    with pytest.raises(SystemExit):
        bootstrap.verify_federation(c, subject)


def test_cutover_uses_github_verified_immutable_repository_subject():
    from scripts.bootstrap_infra import repository_subject

    repo = {
        "full_name": "owner/test",
        "name": "test",
        "id": 22,
        "owner": {"login": "owner", "id": 17},
    }
    config = {
        "use_default": True,
        "use_immutable_subject": True,
        "sub_claim_prefix": "repo:owner@17/test@22",
    }

    def api(path):
        return config if path.endswith("/sub") else repo

    assert repository_subject("owner/test", api) == "repo:owner@17/test@22"
    for wrong in ("repo:owner/test", "repo:owner@17/test@21", None):
        config["sub_claim_prefix"] = wrong
        with pytest.raises(SystemExit):
            repository_subject("owner/test", api)


def test_recover_only_matching_previously_approved_gateway(tmp_path):
    from scripts.capture_gateway import recovery_record, recover_chain, with_package

    cfg = dict(subscription="sub", resourceGroup="group", siteName="site")
    base = "https://kf123456789abcd.blob.core.windows.net/gateway/"
    active = dict(
        KF_EDGE_STATE="synthetic",
        KF_PACKAGE_SHA="a" * 64,
        KF_GATEWAY_SHA="b" * 64,
        KF_PACKAGE_LOADER="original",
        KF_PACKAGE_URL=base + "a" * 64 + ".zip",
    )
    current = dict(
        active,
        KF_EDGE_STATE="blocked",
        KF_PACKAGE_SHA="c" * 64,
        KF_GATEWAY_SHA="d" * 64,
        KF_PACKAGE_URL=base + "c" * 64 + ".zip",
    )
    record = dict(
        subscription="sub",
        resourceGroup="group",
        site="site",
        edgeState="synthetic",
        packageSha="a" * 64,
        gatewaySha="b" * 64,
        loaderBase64="original",
    )
    prior = dict(
        run="123",
        target="/subscriptions/sub/resourcegroups/group/providers/microsoft.web/sites/site",
        blocked=dict(
            state="production-blocked",
            previous_settings_sha=digest(active),
            package_sha="c" * 64,
            gateway_sha="d" * 64,
        ),
    )
    assert recovery_record(cfg, "123", current, record, prior) == record
    for live, saved, bundle in [
        (current, record, dict(prior, run="234")),
        (current, record, dict(prior, target="other")),
        (dict(current, KF_PACKAGE_SHA="e" * 64), record, prior),
        (dict(current, KF_PACKAGE_URL=base + "other.zip"), record, prior),
        (current, dict(record, loaderBase64="changed"), prior),
        (current, dict(record, edgeState="blocked"), prior),
    ]:
        with pytest.raises(SystemExit):
            recovery_record(cfg, "123", live, saved, bundle)

    original = tmp_path / "release-123"
    original.mkdir()
    (original / "gateway-before.json").write_text(json.dumps(record))
    retry = tmp_path / "release-456"
    retry.mkdir()
    link = retry / "gateway-recovery.json"
    link.write_text(json.dumps(dict(run="123", loader=current["KF_PACKAGE_LOADER"])))
    latest = with_package(current, "blocked", "e" * 64, "f" * 64, "next loader")
    successor = dict(
        prior,
        run="456",
        blocked=dict(
            prior["blocked"],
            package_sha="e" * 64,
            gateway_sha="f" * 64,
            previous_settings_sha=digest(current),
        ),
    )
    bundles = {"123": prior, "456": successor}

    def fetch(config, rid, directory):
        return bundles[rid]

    assert recover_chain(cfg, "456", latest, tmp_path, fetch) == record
    link.write_text(json.dumps(dict(run="123", loader="changed")))
    with pytest.raises(SystemExit, match="approved settings"):
        recover_chain(cfg, "456", latest, tmp_path, fetch)
    link.write_text(json.dumps(dict(run="456", loader="next loader")))
    with pytest.raises(SystemExit, match="Invalid gateway recovery history"):
        recover_chain(cfg, "456", latest, tmp_path, fetch)


def test_saved_release_requires_exact_original_owner_approval(tmp_path, monkeypatch):
    from scripts import capture_gateway as capture

    cfg = dict(reviewer="owner", repository="owner/repo")
    bundle = {"run": "123", "target": "original"}
    folder = tmp_path / "release-123"
    folder.mkdir()
    saved = folder / "release.json"
    saved.write_text(json.dumps(bundle))
    review = dict(
        state="approved",
        user={"id": 42},
        comment="approve " + digest(bundle),
        environments=[{"name": "knownfaces-production"}],
    )
    monkeypatch.setattr(
        capture,
        "github_api",
        lambda path: {"id": 42} if path == "users/owner" else [review],
    )
    monkeypatch.setattr(
        capture, "command", lambda *a: pytest.fail("Locally retained bundle available")
    )
    assert capture.approved_bundle(cfg, "123", tmp_path) == bundle
    saved.write_text(json.dumps(dict(bundle, target="other")))
    with pytest.raises(SystemExit, match="verify the approval"):
        capture.approved_bundle(cfg, "123", tmp_path)
