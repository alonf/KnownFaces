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
    graph = {
        "digest": "9" * 64,
        "diff": {
            "chatgpt": {
                "desiredGrant": [
                    "knownfaces." + s for s in ("intake", "label", "read", "recognize")
                ]
            },
            "photo-review": {"desiredGrant": ["knownfaces.photo.view"]},
        },
    }
    return (
        blocked,
        [
            dict(pre, preflight_identity_sha="a" * 64),
            dict(pre, preflight_identity_sha="b" * 64),
        ],
        graph,
        {"commit": "1" * 40},
        env,
    )


@pytest.mark.parametrize(
    "change", ["missing", "wrong-sha", "drift", "target", "enroll", "same-identity"]
)
def test_bundle_rejects_mismatches(inputs, change):
    blocked, pre, graph, home, env = inputs
    if change == "missing":
        pre.pop()
    elif change == "same-identity":
        pre[1]["preflight_identity_sha"] = pre[0]["preflight_identity_sha"]
    elif change == "wrong-sha":
        pre[1]["commit"] = "a" * 40
    elif change == "drift":
        pre[0]["plan_sha"] = "b" * 64
    elif change == "target":
        env["KF_GROUP"] = "other"
    else:
        graph["diff"]["chatgpt"]["desiredGrant"].append("knownfaces.enroll")
    with pytest.raises(SystemExit):
        release.assemble(*inputs)


def test_approval_is_for_this_owner_digest_main_and_run(inputs):
    bundle = release.assemble(*inputs)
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
    bundle = release.assemble(*inputs)
    resources = bundle["activation_resources"]
    active = dict(
        inputs[0],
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
    manifest, _, _, _, env = inputs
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
    bundle = release.assemble(*inputs)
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
