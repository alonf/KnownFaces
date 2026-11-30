import copy
import json
from io import BytesIO
from zipfile import ZipFile

import pytest

from scripts.azure_release import digest, inspect_plan, require_review
from scripts.package_gateway import package
from scripts.publish_gateway import publish
from scripts.release_identity_gate import check as check_identity_gate

GROUP = "/subscriptions/00000000-0000-4000-8000-000000000001/resourceGroups/fixture"
PUBLISH_TARGETS = {
    "production": GROUP + "/providers/Microsoft.Web/sites/site",
    "nonproduction": GROUP + "-test/providers/Microsoft.Web/sites/test-site",
}
INPUT = {
    "group_id": GROUP,
    "state": "blocked",
    "commit": "a" * 40,
    "parameters": {
        "siteName": "fixture",
        "packageSha": "0" * 64,
        "gatewaySha": "1" * 64,
    },
    "template_sha": "2" * 64,
}


def prediction():
    return {
        "status": "Succeeded",
        "changes": [
            {
                "resourceId": GROUP + "/providers/Microsoft.Web/sites/fixture",
                "changeType": "Modify",
                "after": {"properties": {"privateField": "sentinel-do-not-log"}},
                "delta": [
                    {
                        "path": "properties.privateField",
                        "propertyChangeType": "Modify",
                        "after": "sentinel-do-not-log",
                    }
                ],
            }
        ],
    }


def test_package_is_deterministic_source_only():
    payload, package_id, code_id = package()
    assert (payload, package_id, code_id) == package()
    with ZipFile(BytesIO(payload)) as archive:
        assert archive.namelist() == ["gateway.cjs"]
        assert b"8093" not in archive.read("gateway.cjs")


def test_site_only_reopen_verifies_unchanged_web_evidence():
    site = GROUP + "/providers/Microsoft.Web/sites/fixture"
    settings = {"KF_EDGE_STATE": "production"}
    inputs = INPUT | dict(
        state="production",
        settings_sha=digest(settings),
        reopen_settings_sha=digest(settings),
        production_site_id=site.lower(),
    )
    parent = dict(
        resourceId=site,
        changeType="Modify",
        before={"properties": {"publicNetworkAccess": "Disabled"}},
        after={"properties": {"publicNetworkAccess": "Enabled"}},
        delta=[
            {"path": "properties.publicNetworkAccess", "propertyChangeType": "Modify"}
        ],
    )
    web = dict(resourceId=site + "/config/web", changeType="NoChange")
    props = dict(
        appSettings=[{"name": "KF_EDGE_STATE", "value": "production"}],
        ipSecurityRestrictions=[],
        ipSecurityRestrictionsDefaultAction="Allow",
        scmIpSecurityRestrictionsDefaultAction="Deny",
        httpLoggingEnabled=False,
    )

    def inspect(snapshot):
        return inspect_plan(
            {
                "status": "Succeeded",
                "changes": [parent, web | dict(before=snapshot, after=snapshot)],
            },
            inputs,
        )

    assert inspect({"properties": props})["active_settings_sha"] == digest(settings)
    for snapshot in (
        None,
        {},
        {
            "properties": {
                k: v for k, v in props.items() if k != "ipSecurityRestrictions"
            }
        },
        {"properties": props | dict(appSettings=[])},
        {
            "properties": props
            | dict(ipSecurityRestrictions=[{"action": "Allow", "priority": 10}])
        },
    ):
        with pytest.raises(ValueError):
            inspect(snapshot)


def test_review_binds_target_and_private_changes_without_rendering_values():
    raw = prediction()
    old = inspect_plan(raw, INPUT)
    assert not {"group_id", "parameters"} & old.keys()
    assert GROUP not in json.dumps(old) and "fixture" not in json.dumps(old)
    assert "sentinel" not in json.dumps(old)
    changed = copy.deepcopy(INPUT)
    changed["parameters"]["siteName"] = "different"
    with pytest.raises(SystemExit):
        require_review(inspect_plan(raw, changed), old, digest(old))
    require_review(old, old, digest(old))
    for field, changed in [
        ("state", "synthetic"),
        ("commit", "b" * 40),
        ("template_sha", "0" * 64),
        ("target_sha", "0" * 64),
    ]:
        with pytest.raises(SystemExit):
            require_review(old | {field: changed}, old, digest(old))
    drift = copy.deepcopy(raw)
    drift["changes"][0]["after"]["properties"]["privateField"] = "different"
    with pytest.raises(SystemExit):
        require_review(inspect_plan(drift, INPUT), old, digest(old))


@pytest.mark.parametrize(
    "changes",
    [
        {"changeType": "Ignore"},
        {"changeType": "Unsupported"},
        {"changeType": "Delete"},
        {"diagnostics": [{}]},
        {"resourceId": "/outside/the/group"},
        {"after": {"key": "[listKeys('x','y')]"}},
        {"after": None},
        {"delta": []},
    ],
)
def test_unreliable_what_if_stops(changes):
    raw = prediction()
    raw["changes"][0].update(changes)
    with pytest.raises(ValueError):
        inspect_plan(raw, INPUT)


def test_activation_requires_existing_resources():
    raw = prediction()
    raw["changes"][0]["changeType"] = "Create"
    with pytest.raises(ValueError):
        inspect_plan(raw, INPUT | {"state": "synthetic"})
    raw["diagnostics"] = [{"message": "sentinel"}]
    with pytest.raises(ValueError, match="diagnostics"):
        inspect_plan(raw, INPUT)


def test_activation_accepts_only_three_switches():
    raw = prediction()
    change = raw["changes"][0]

    def site(network, access, state):
        return {
            "properties": {
                "publicNetworkAccess": network,
                "siteConfig": {
                    "ipSecurityRestrictionsDefaultAction": access,
                    "scmIpSecurityRestrictionsDefaultAction": "Deny",
                    "appSettings": [{"name": "KF_EDGE_STATE", "value": state}],
                },
            }
        }

    change["before"] = site("Disabled", "Deny", "blocked")
    change["after"] = site("Enabled", "Allow", "synthetic")
    assert inspect_plan(raw, INPUT | {"state": "synthetic"})["state"] == "synthetic"
    change["after"]["properties"]["siteConfig"]["httpLoggingEnabled"] = True
    with pytest.raises(ValueError, match="unrelated"):
        inspect_plan(raw, INPUT | {"state": "synthetic"})


@pytest.mark.parametrize(
    "access,web,scm",
    [
        ("Disabled", "Deny", "Deny"),
        ("Enabled", "Deny", "Deny"),
        ("Disabled", "Allow", "Deny"),
        ("Disabled", "Deny", "Allow"),
        ("Disabled", None, "Deny"),
    ],
)
def test_publication_requires_blocked_site(access, web, scm, tmp_path):
    site_id = (
        "/subscriptions/test/resourceGroups/group/providers/Microsoft.Web/sites/site"
    )
    base = "https://management.azure.com" + site_id
    reads = []
    payload, sha, source_sha = package()
    manifest = {"state": "blocked", "package_sha": sha, "gateway_sha": source_sha}
    calls = []

    def azure(*args):
        calls.append(args[:3])
        if args[:4] == ("rest", "--method", "get", "--url"):
            assert args[5:] == ("-o", "json")
            reads.append(args[4])
            props = {
                base + "?api-version=2024-11-01": {"publicNetworkAccess": access},
                base + "/config/web?api-version=2024-11-01": {
                    "ipSecurityRestrictionsDefaultAction": web,
                    "scmIpSecurityRestrictionsDefaultAction": scm,
                },
            }[args[4]]
            return json.dumps({"properties": props})
        if args[:3] == ("storage", "account", "list"):
            return '["fixture"]'
        if args[:3] == ("storage", "blob", "exists"):
            return "false"
        if args[:3] == ("storage", "blob", "upload"):
            assert args[args.index("--if-none-match") + 1] == "*"
            return b""
        if args[:3] == ("storage", "blob", "download"):
            (tmp_path / "download.zip").write_bytes(payload)
            return b""
        pytest.fail("Unexpected Azure command")

    if (access, web, scm) != ("Disabled", "Deny", "Deny"):
        with pytest.raises(SystemExit, match="blocked site|ingress properties"):
            publish(manifest, digest(manifest), azure, "group", site_id, tmp_path)
        assert ("storage", "blob", "upload") not in calls
    else:
        publish(manifest, digest(manifest), azure, "group", site_id, tmp_path)
        assert (
            reads
            == [
                base + "?api-version=2024-11-01",
                base + "/config/web?api-version=2024-11-01",
            ]
            * 2
        )
        assert calls.count(("storage", "blob", "upload")) == 1


def test_production_activation_requires_exact_blocked_package():
    from scripts.azure_release import production_activation

    old = dict(
        ipSecurityRestrictionsDefaultAction="Deny",
        scmIpSecurityRestrictionsDefaultAction="Deny",
        httpLoggingEnabled=False,
    )
    live = {"KF_EDGE_STATE": "blocked", "KF_PACKAGE_SHA": "reviewed"}
    after = dict(
        old,
        ipSecurityRestrictionsDefaultAction="Allow",
        appSettings=[
            {"name": "KF_EDGE_STATE", "value": "production"},
            {"name": "KF_PACKAGE_SHA", "value": "reviewed"},
        ],
    )
    change = {
        "resourceId": "/config/web",
        "before": {"properties": old},
        "after": {"properties": after},
    }
    production_activation(change, digest(live), "production")
    with pytest.raises(ValueError):
        production_activation(
            change, digest(live | {"KF_PACKAGE_SHA": "other"}), "production"
        )
    after["requestTracingEnabled"] = True
    with pytest.raises(ValueError):
        production_activation(change, digest(live), "production")


@pytest.mark.parametrize(
    "case,allowed",
    [
        ("observed", True),
        ("existing-default", True),
        ("explicit", False),
        ("windows", False),
        ("other-site", False),
        ("runtime-changed", False),
        ("unrelated", False),
        ("unrecognized-version", False),
        ("explicit-null", False),
    ],
)
def test_parent_framework_default_only_on_pinned_linux_runtime(case, allowed):
    from copy import deepcopy
    from scripts.azure_release import production_activation

    site = "/subscriptions/sub/resourcegroups/group/providers/microsoft.web/sites/site"
    before = {
        "kind": "app,linux",
        "properties": {
            "reserved": True,
            "publicNetworkAccess": "Disabled",
            "siteConfig": {"linuxFxVersion": "NODE|22-lts"},
        },
    }
    after = deepcopy(before)
    after["properties"]["publicNetworkAccess"] = "Enabled"
    old = before["properties"]["siteConfig"]
    new = after["properties"]["siteConfig"]
    new["netFrameworkVersion"] = {
        "existing-default": "v4.0",
        "unrecognized-version": "v4.8",
    }.get(case, "v4.6")
    if case == "explicit":
        old["netFrameworkVersion"] = "v4.0"
    if case == "explicit-null":
        old["netFrameworkVersion"] = None
    if case == "windows":
        before["kind"] = after["kind"] = "app"
        before["properties"]["reserved"] = after["properties"]["reserved"] = False
    if case == "runtime-changed":
        new["linuxFxVersion"] = "NODE|24-lts"
    if case == "unrelated":
        after["properties"]["httpsOnly"] = False
    change = dict(
        resourceId=site if case != "other-site" else site + "2",
        before=before,
        after=after,
    )
    if allowed:
        production_activation(change, None, "production", production_site_id=site)
    else:
        with pytest.raises(ValueError, match="unrelated"):
            production_activation(change, None, "production", production_site_id=site)


@pytest.mark.parametrize(
    "state,relay,production",
    [
        ("production-blocked", False, True),
        ("blocked", True, False),
        ("blocked", True, True),
    ],
)
def test_publisher_accepts_exact_preview_parameters(
    monkeypatch, tmp_path, state, relay, production
):
    import sys
    from scripts import publish_gateway as publisher
    from scripts.azure_release import release_parameters

    sub = "00000000-0000-4000-8000-000000000001"
    group, site = ("fixture", "site") if production else ("fixture-test", "test-site")
    for key, value in dict(
        AZURE_SUBSCRIPTION_ID=sub,
        KF_GROUP=group,
        KF_SITE=site,
        KF_LOCATION="eastus",
        KF_PUBLISH_TARGETS=json.dumps(PUBLISH_TARGETS),
        GITHUB_REPOSITORY="owner/repo",
        IDENTITY_RUN="123",
    ).items():
        monkeypatch.setenv(key, value)
    params = release_parameters(state, site, "eastus", "a" * 64, "b" * 64)
    assert ("attachRelay" in params) is relay
    plan = dict(
        commit="c" * 40,
        state=state,
        target_sha=digest([f"/subscriptions/{sub}/resourceGroups/{group}", params]),
    )
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    monkeypatch.setattr(
        sys, "argv", ["publish", "--approved", str(path), "--digest", digest(plan)]
    )
    monkeypatch.setattr(publisher, "package", lambda: (b"", "a" * 64, "b" * 64))
    monkeypatch.setattr(publisher, "run", lambda args: plan["commit"].encode())
    reached = []
    monkeypatch.setattr(publisher, "publish", lambda *args: reached.append(args[0]))

    def github(path):
        assert production and state == "production-blocked"
        if path.endswith("/123"):
            return dict(
                event="workflow_dispatch",
                path=".github/workflows/azure.yml",
                head_branch="main",
                head_sha=plan["commit"],
                conclusion="success",
            )
        return {
            "jobs": [
                {
                    "name": f"read-only production preflight ({role})",
                    "conclusion": "success",
                }
                for role in ("preview", "apply")
            ]
        }

    monkeypatch.setattr(publisher, "github_api", github)
    if production and state == "blocked":
        with pytest.raises(SystemExit, match="configured publisher target"):
            publisher.main()
        assert not reached
        return
    publisher.main()
    assert reached == [plan]
    monkeypatch.setenv("KF_SITE", "different")
    with pytest.raises(SystemExit):
        publisher.main()
    assert reached == [plan]


def test_identity_preflight_only_calls_public_gets(monkeypatch):
    from scripts import azure_release as release

    site = (
        "/subscriptions/fixture/resourceGroups/group/providers/Microsoft.Web/sites/site"
    )
    config = dict(
        httpLoggingEnabled=False,
        detailedErrorLoggingEnabled=False,
        requestTracingEnabled=False,
    )
    calls = []

    def azure(*args):
        calls.append(args)
        assert args[:4] == ("rest", "--method", "get", "--url")
        endpoint = args[4].split("?")[0].removeprefix("https://management.azure.com")
        return json.dumps(
            {
                "properties": {
                    site: {"lastModifiedTimeUtc": "stamp"},
                    site + "/config/web": config,
                }[endpoint]
            }
        )

    assert release.public_site_check(azure, site) == "stamp" and len(calls) == 2
    config["httpLoggingEnabled"] = True
    with pytest.raises(SystemExit):
        release.public_site_check(azure, site)
    monkeypatch.setattr(release.time, "time", lambda: 2000)
    evidence = dict(checked=1900, binding="abc", settings_sha="b" * 64)
    assert release.checked_settings("abc", json.dumps(evidence)) == "b" * 64
    for changed in (
        {"checked": 1},
        {"checked": 2001},
        {"binding": "other"},
        {"settings_sha": "invalid"},
    ):
        with pytest.raises(SystemExit):
            release.checked_settings("abc", json.dumps(evidence | changed))


@pytest.mark.parametrize(
    "state,case,denial",
    [
        ("blocked", "no-run", None),
        ("blocked", "legacy-production", "configured publisher target"),
        ("blocked", "unknown", "outside"),
        ("blocked", "unconfigured", "Configure"),
        ("blocked", "shared-group", "separate resource group"),
        ("production-blocked", "success", None),
        ("production-blocked", "no-run", "identity_run"),
        ("production-blocked", "missing-preview", "preview"),
        ("production-blocked", "skipped-apply", "apply"),
        ("production-blocked", "wrong-sha", "commit"),
        ("production-blocked", "wrong-branch", "main"),
        ("production-blocked", "tampered-state", "digest"),
    ],
)
def test_publish_identity_gate_uses_protected_target(state, case, denial):
    sha = "1" * 40
    manifest = {"state": state, "commit": sha}
    env = dict(
        OPERATION="publish-gateway",
        GITHUB_SHA=sha,
        GITHUB_REPOSITORY="owner/repo",
        APPROVED_DIGEST=digest(manifest),
        IDENTITY_RUN="" if case == "no-run" else "123",
        AZURE_SUBSCRIPTION_ID=GROUP.split("/")[2],
        KF_GROUP="FIXTURE",
        KF_SITE="SITE",
        KF_PUBLISH_TARGETS=json.dumps(PUBLISH_TARGETS),
    )
    if case == "no-run" and state == "blocked":
        env.update(KF_GROUP="fixture-test", KF_SITE="test-site")
    elif case == "unknown":
        env.update(KF_SITE="unlisted")
    elif case == "unconfigured":
        del env["KF_PUBLISH_TARGETS"]
    elif case == "shared-group":
        env.update(
            KF_SITE="second-site",
            KF_PUBLISH_TARGETS=json.dumps(
                PUBLISH_TARGETS
                | {
                    "nonproduction": GROUP
                    + "/providers/Microsoft.Web/sites/second-site"
                }
            ),
        )
    if case == "tampered-state":
        manifest["state"] = "blocked"

    def api(path):
        assert case not in {"no-run", "tampered-state"}
        root = "repos/owner/repo/actions/runs/123"
        if path == root:
            return dict(
                event="workflow_dispatch",
                path=".github/workflows/azure.yml",
                head_sha="2" * 40 if case == "wrong-sha" else sha,
                head_branch="release" if case == "wrong-branch" else "main",
                conclusion="success",
            )
        assert path.startswith(root + "/jobs?")
        return {
            "jobs": [
                {
                    "name": f"read-only production preflight ({role})",
                    "conclusion": "skipped"
                    if (role, case) == ("apply", "skipped-apply")
                    else "success",
                }
                for role in ("preview", "apply")
                if (role, case) != ("preview", "missing-preview")
            ]
        }

    if denial:
        with pytest.raises(SystemExit, match=denial):
            check_identity_gate(manifest, env, api)
    else:
        check_identity_gate(manifest, env, api)
