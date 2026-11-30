from pathlib import Path

import pytest
import yaml

from scripts.azure_release import digest
from scripts.resume_activation import check_source


def test_resume_requires_approved_run_stopped_before_activation():
    prior = {
        "run": "123",
        "attempt": "1",
        "blocked": {"commit": "a" * 40, "state": "production-blocked"},
    }
    run = dict(
        id=123,
        path=".github/workflows/production.yml",
        event="workflow_dispatch",
        head_branch="main",
        run_attempt=1,
        conclusion="failure",
        head_sha="a" * 40,
    )
    steps = dict.fromkeys(
        [
            "Verify owner approval",
            "Validate apply identity",
            "Validate publisher identity",
            "Wait for workstation backup",
            "Block ingress",
            "Publish reviewed gateway",
            "Wait for verified home release",
        ],
        "success",
    )
    steps.update(
        {
            "Compare activation to the approved predicates": "failure",
            "Open reviewed ingress": "skipped",
        }
    )
    approvals = [
        dict(
            state="approved",
            user={"id": 1},
            comment="approve " + digest(prior),
            environments=[{"name": "knownfaces-production"}],
        )
    ]

    def check(r, s, p):
        check_source(r, s, p, {"KF_OWNER_ID": "1"}, approvals)

    check(run, steps, prior)
    for r, s, p in [
        (dict(run, head_branch="other"), steps, prior),
        (dict(run, run_attempt=2), steps, prior),
        (run, dict(steps, **{"Wait for verified home release": "skipped"}), prior),
        (run, dict(steps, **{"Open reviewed ingress": "success"}), prior),
        (run, steps, dict(prior, extra="digest mismatch")),
    ]:
        with pytest.raises(SystemExit):
            check(r, s, p)


def test_resume_workflow_only_opens_reviewed_release_and_closes_on_failed_checks():
    flow = yaml.safe_load(Path(".github/workflows/resume-activation.yml").read_text())
    preview, activate = flow["jobs"]["preview"], flow["jobs"]["activate"]
    assert (
        preview["environment"] == "knownfaces-preview"
        and activate["environment"] == "knownfaces-production"
    )
    assert (
        activate["needs"] == "preview"
        and flow["concurrency"]["group"] == "knownfaces-azure"
    )
    for forbidden in [
        "publish_gateway",
        "configure_entra",
        "production_operator",
        "block-production",
        "KF_PUBLISH_CLIENT_ID",
    ]:
        assert forbidden not in str(flow)
    steps = activate["steps"]
    operations = [
        s.get("run", "").split()[-1]
        for s in steps
        if "scripts.resume_activation " in s.get("run", "")
    ]
    assert operations == [
        "approval",
        "home",
        "open",
        "smoke",
        "access",
        "baseline",
        "close",
    ]
    assert (
        "failure()" in steps[-1]["if"]
        and "cancelled()" in steps[-1]["if"]
        and "always()" in steps[-1]["if"]
    )
    assert "KF_APPLY_CLIENT_ID" not in str(preview)


def test_resumed_baseline_uses_the_installed_commit(monkeypatch):
    from scripts import production_release as release
    import json

    runs = [
        dict(
            id=1,
            run_attempt=1,
            path=".github/workflows/production.yml",
            head_sha="old",
            updated_at="2026-01-01",
        ),
        dict(
            id=3,
            run_attempt=1,
            path=".github/workflows/resume-activation.yml",
            head_sha="tools",
            updated_at="2026-01-03",
        ),
    ]

    def api(path):
        if path.endswith("/runs/2"):
            return dict(
                path=runs[0]["path"],
                head_branch="main",
                event="workflow_dispatch",
                conclusion="failure",
                run_attempt=1,
                head_sha="installed",
            )
        return {"workflow_runs": [runs[int("resume-activation.yml" in path)]]}

    record = dict(
        target="site",
        commit="installed",
        workflow_sha="tools",
        prior_run="2",
        settings_sha="settings",
    )
    monkeypatch.setattr(release, "github_api", api)
    monkeypatch.setattr(release.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(release, "read", lambda p: record)
    env = dict(
        GITHUB_REPOSITORY="owner/repo",
        KF_PUBLISH_TARGETS=json.dumps({"production": "site"}),
    )
    assert release.baseline_settings(env) == "settings"
    record["commit"] = "tools"
    with pytest.raises(SystemExit, match="commit mismatch"):
        release.baseline_settings(env)


def test_browser_denial_requires_a_real_sign_in_and_both_http_denials():
    import subprocess
    from scripts.resume_browser import NEGATIVE_SIGN_IN, PROBE

    assert (
        "scopes:['openid','profile']" in NEGATIVE_SIGN_IN
        and "config.scope" not in NEGATIVE_SIGN_IN
    )
    harness = """
    const assert=require('node:assert/strict');
    global.location={origin:'https://site'};
    let mode, status, reads;
    global.msal={PublicClientApplication:class {
        async initialize(){}
        getActiveAccount(){return {localAccountId:'other'};}
        async acquireTokenSilent({scopes}){
            if (scopes.includes('photo')) {
                if(mode==='grant')return {accessToken:'photo-token'};
                throw {errorCode:mode};
            }
            return {idToken:'sign-in-token',idTokenClaims:{aud:'client',oid:'other'}};
        }
    }};
    global.fetch=async (url,options)=>{
        if(url==='/photos/config') return Response.json({scope:'photo',clientId:'client'});
        reads.push([url,options.headers.Authorization]);
        return new Response(null,{status,headers:{'X-KnownFaces-Gateway-SHA256':'hash'}});
    };
    const args={sid:'synthetic',origin:location.origin,expectedOwner:'owner',owner:false,gateway:'hash'};
    (async ()=>{
        for(const [scenario, token] of [['consent_required','sign-in-token'],['grant','photo-token']]){
            mode=scenario; status=403; reads=[]; await probe(args);
            assert.deepEqual(reads,['','/preview'].map(s=>['/v1/photo-review/synthetic'+s,'Bearer '+token]));
            status=200; await assert.rejects(probe(args));
        }
        mode='network_error';reads=[];await assert.rejects(probe(args));assert.equal(reads.length,0);
    })().catch(e=>{console.error(e);process.exitCode=1});
    """
    subprocess.run(["node", "-e", "const probe=" + PROBE + ";\n" + harness], check=True)


@pytest.mark.parametrize(
    "case",
    [
        "ready",
        "deadline",
        "wrong",
        "marked404",
        "unverified200",
        "wrong-resource",
        "later404",
        "routine",
        "azure403-ready",
        "azure403-deadline",
        "azure403-fingerprinted",
        "azure403-wrong-fingerprint",
        "azure403-routine",
        "azure403-later",
        "unattributed403",
    ],
)
def test_discovery_warmup_is_bounded_and_fingerprint_checked(monkeypatch, capsys, case):
    import json
    from types import SimpleNamespace
    from scripts import production_release as release

    sha = "a" * 64
    clock = [0]
    calls = []

    class Connection:
        def __init__(self, host, timeout):
            assert 0 < timeout <= 10

        def request(self, method, path):
            calls.append(path)

        def close(self):
            pass

        def getresponse(self):
            path = calls[-1]
            status, mark = 404, None
            if path.startswith("/.well-known"):
                status, mark = 200, sha
                if (
                    len(calls) == 1 and case in {"ready", "routine"}
                ) or case == "deadline":
                    status, mark = 404, None
                if case == "wrong":
                    status, mark = 503, "b" * 64
                if case == "marked404":
                    status = 404
                if case == "unverified200":
                    mark = None
                if case == "unattributed403" or (
                    case.startswith("azure403-")
                    and case != "azure403-later"
                    and (len(calls) == 1 or case == "azure403-deadline")
                ):
                    status = 403
                    mark = {
                        "azure403-fingerprinted": sha,
                        "azure403-wrong-fingerprint": "b" * 64,
                    }.get(case)
            elif path in ("/mcp", "/photos/auth") or path.startswith(
                "/v1/photo-review/"
            ):
                status, mark = (200 if path == "/photos/auth" else 401), sha
                if case == "later404":
                    status, mark = 404, None
                if case == "azure403-later" and path == "/photos/auth":
                    status, mark = 403, None
            return SimpleNamespace(
                status=status,
                getheader={
                    "X-KnownFaces-Gateway-SHA256": mark,
                    "WWW-Authenticate": "Bearer",
                    "x-ms-forbidden-ip": "192.0.2.1"
                    if case.startswith("azure403-") and status == 403
                    else None,
                }.get,
                read=lambda _: json.dumps(
                    {
                        "resource": "wrong"
                        if case == "wrong-resource"
                        else "https://site.azurewebsites.net/mcp"
                    }
                ).encode(),
            )

    monkeypatch.setattr(release.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(release.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        release.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    def probe():
        release.verify_edge(
            "site",
            sha,
            readiness_seconds=0 if case in ("routine", "azure403-routine") else 5,
        )

    if case in ("ready", "azure403-ready"):
        probe()
        assert calls[0] == calls[1] and clock[0] == 4
        assert "/v1/snapshots/00000000-0000-4000-8000-000000000001/image" in calls
    else:
        with pytest.raises(SystemExit):
            probe()
        expected_calls = {
            "azure403-later": 3,
            "later404": 2,
            "deadline": 2,
            "azure403-deadline": 2,
        }
        assert len(calls) == expected_calls.get(case, 1)
        assert clock[0] == (5 if case in ("deadline", "azure403-deadline") else 0)
    log = capsys.readouterr().out
    assert (
        "attempt=1 elapsed=0.0s status=" in log
        and " fingerprint=" in log
        and sha not in log
        and "192.0.2.1" not in log
    )


@pytest.mark.parametrize(
    "case,expected_error,expected_times",
    [
        ("propagates", None, [2, 6]),
        ("persistent", "deadline", [2, 6]),
        ("late-401", "deadline", [2, 6]),
        ("unmarked-403", "Unexpected status 403", [2]),
        ("app-403", "Unexpected status 403", [2]),
        ("wrong-build", "Running gateway", [2]),
        ("routine", "Unexpected status 403", [2]),
        ("no-challenge", "Missing MCP bearer challenge", [2, 6]),
        ("no-fingerprint", "Running gateway", [2, 6]),
    ],
)
def test_mcp_activation_after_discovery(
    monkeypatch, case, expected_error, expected_times
):
    from unittest.mock import Mock
    from scripts import production_release as release

    sha = "a" * 64
    now = [0]
    times = []
    timeouts = []
    paths = []

    def advance(seconds):
        now[0] += seconds

    def connect(host, timeout):
        def request(method, path):
            paths.append((method, path))

        def respond():
            method, path = paths[-1]
            headers = {"X-KnownFaces-Gateway-SHA256": sha}
            if path.startswith("/.well-known"):
                advance(2)
                status = 200
            elif path == "/mcp":
                assert method == "POST"
                times.append(now[0])
                timeouts.append(timeout)
                if len(times) == 1 or case == "persistent":
                    status = 403
                    headers = (
                        {}
                        if case == "unmarked-403"
                        else {"x-ms-forbidden-ip": "192.0.2.1"}
                    )
                    if case in ("app-403", "wrong-build"):
                        headers["X-KnownFaces-Gateway-SHA256"] = (
                            sha if case == "app-403" else "b" * 64
                        )
                else:
                    status = 401
                    if case != "no-challenge":
                        headers["WWW-Authenticate"] = "Bearer"
                    if case == "no-fingerprint":
                        del headers["X-KnownFaces-Gateway-SHA256"]
                    if case == "late-401":
                        advance(1)
            elif path == "/photos/auth":
                status = 200
            elif path.startswith("/v1/photo-review/"):
                status = 401
            else:
                status = 404
            return Mock(
                status=status,
                getheader=headers.get,
                read=lambda _: b'{"resource":"https://site.azurewebsites.net/mcp"}',
            )

        return Mock(request=request, getresponse=respond)

    monkeypatch.setattr(release.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(release.time, "sleep", advance)
    monkeypatch.setattr(release.http.client, "HTTPSConnection", connect)
    options = dict(attempts=1, readiness_seconds=0 if case == "routine" else 7)
    if expected_error:
        with pytest.raises(SystemExit, match=expected_error):
            release.verify_edge("site", sha, **options)
        assert paths[-1] == ("POST", "/mcp")
    else:
        release.verify_edge("site", sha, **options)
        assert paths[-1] == ("GET", "/media/image")
    assert times == expected_times
    if case != "routine":
        assert timeouts == [7 - start for start in times]
    if expected_error == "deadline":
        assert now[0] == 7


def test_reopen_patches_only_public_access_and_refuses_changed_ingress(monkeypatch):
    import json
    from scripts import azure_release as az

    site = (
        "/subscriptions/test/resourceGroups/example/providers/Microsoft.Web/sites/site"
    )
    calls = []

    def arm(*args):
        calls.append(args)

    for state in [
        ("Enabled", "Allow", "Deny"),
        ("Disabled", "Deny", "Deny"),
        ("Disabled", "Allow", "Allow"),
    ]:
        monkeypatch.setattr(az, "publication_ingress", lambda callback, resource: state)
        with pytest.raises(SystemExit, match="ingress changed"):
            az.reopen_public_access(arm, site)
    assert calls == []
    monkeypatch.setattr(
        az,
        "publication_ingress",
        lambda callback, resource: ("Disabled", "Allow", "Deny"),
    )
    az.reopen_public_access(arm, site)
    assert calls == [
        (
            "rest",
            "--method",
            "patch",
            "--url",
            "https://management.azure.com" + site + "?api-version=2024-11-01",
            "--body",
            json.dumps({"properties": {"publicNetworkAccess": "Enabled"}}),
            "-o",
            "none",
        )
    ]


def test_reclosed_web_projection_requires_unchanged_production_settings_and_rules():
    from copy import deepcopy
    from scripts.azure_release import production_activation

    settings = {"KF_EDGE_STATE": "production", "KF_PACKAGE_SHA": "installed"}
    props = dict(
        ipSecurityRestrictionsDefaultAction="Allow",
        scmIpSecurityRestrictionsDefaultAction="Deny",
        httpLoggingEnabled=False,
        requestTracingEnabled=False,
        detailedErrorLoggingEnabled=False,
    )
    before = dict(
        props,
        ipSecurityRestrictions=[
            dict(ipAddress="Any", priority=2147483647, action="Allow")
        ],
    )
    after = dict(
        props,
        ipSecurityRestrictions=[],
        appSettings=[dict(name=k, value=v) for k, v in settings.items()],
    )
    change = dict(
        resourceId="/site/config/web",
        before=dict(properties=before),
        after=dict(properties=after),
    )

    def check(c):
        production_activation(c, digest(settings), "production", reopening=True)

    check(change)
    for side, field, value in [
        ("before", "ipSecurityRestrictionsDefaultAction", "Deny"),
        ("after", "scmIpSecurityRestrictionsDefaultAction", "Allow"),
        ("after", "appSettings", []),
        ("after", "appSettings", after["appSettings"] * 2),
        ("before", "ipSecurityRestrictions", before["ipSecurityRestrictions"] * 2),
        (
            "before",
            "ipSecurityRestrictions",
            [before["ipSecurityRestrictions"][0] | {"headers": {"example": ["x"]}}],
        ),
        ("after", "httpLoggingEnabled", True),
        (
            "before",
            "ipSecurityRestrictions",
            [dict(ipAddress="Any", priority=200, action="Allow")],
        ),
        ("after", "linuxFxVersion", "other"),
    ]:
        changed = deepcopy(change)
        changed[side]["properties"][field] = value
        with pytest.raises(ValueError):
            check(changed)


def test_reclosure_requires_prior_approved_run_and_successful_emergency_close(
    monkeypatch,
):
    import json
    from scripts import resume_activation as resume

    prior = dict(run="20", target="/site", blocked={"commit": "a" * 40})
    opened = dict(
        prior_run="20",
        prior_digest=digest(prior),
        run="30",
        attempt="1",
        workflow_sha="b" * 40,
        target="/site",
        active={"active_settings_sha": "c" * 64},
    )
    steps = {
        "Verify current home release and policy": "success",
        "Verify package and apply exact activation preview": "success",
        "Verify running fingerprint and anonymous denial": "failure",
        "Wait for authenticated and unauthorized access checks": "skipped",
        "Reclose ingress on failed or incomplete activation": "success",
    }
    run = dict(
        path=resume.WORKFLOW,
        event="workflow_dispatch",
        head_branch="main",
        run_attempt=1,
        conclusion="failure",
        head_sha="b" * 40,
    )
    approval = dict(
        state="approved",
        user=dict(id=17),
        comment="approve " + digest(opened),
        environments=[dict(name="knownfaces-production")],
    )

    statuses = []
    timeout = b"activate\tWait for authenticated and unauthorized access checks\t2026-11-30T08:43:13.6275021Z Timed out waiting for the trusted workstation\n"
    log = timeout

    def job_log(args):
        assert args == [
            "gh",
            "run",
            "view",
            "--repo",
            "owner/repo",
            "--job",
            "77",
            "--log-failed",
        ]
        return log

    monkeypatch.setattr(resume.subprocess, "check_output", job_log)

    def api(path):
        if "/statuses" in path:
            base = (
                "repos/owner/repo/commits/" + "b" * 40 + "/statuses?per_page=100&page="
            )
            assert path.startswith(base)
            start = (int(path.removeprefix(base)) - 1) * 100
            return statuses[start : start + 100]
        if path.endswith("/jobs"):
            return {
                "jobs": [
                    dict(
                        name="activate",
                        id=77,
                        steps=[dict(name=k, conclusion=v) for k, v in steps.items()],
                    )
                ]
            }
        if path.endswith("/approvals"):
            return [approval]
        return run

    monkeypatch.setattr(resume, "github_api", api)
    monkeypatch.setattr(
        resume,
        "download",
        lambda repo, rid, name, folder: (Path(folder) / "resume.json").write_text(
            json.dumps(opened)
        ),
    )
    monkeypatch.setattr(resume.release, "check_activation", lambda *a, **kw: None)

    def check():
        return resume.reclosure_record("owner/repo", "30", prior, "17")

    assert check()["settings_sha"] == "c" * 64
    approval["comment"] = "approve other"
    with pytest.raises(SystemExit, match="approval"):
        check()
    approval["comment"] = "approve " + digest(opened)
    steps["Reclose ingress on failed or incomplete activation"] = "failure"
    with pytest.raises(SystemExit, match="reclosure"):
        check()

    # An access check that timed out with no workstation result is a recoverable closure.
    steps["Reclose ingress on failed or incomplete activation"] = "success"
    steps["Verify running fingerprint and anonymous denial"] = "success"
    steps["Wait for authenticated and unauthorized access checks"] = "failure"
    assert check()["settings_sha"] == "c" * 64
    for log in (
        b"",
        timeout.replace(b"Timed out", b"API error"),
        timeout.replace(b"Wait for authenticated", b"Other step"),
    ):
        with pytest.raises(SystemExit, match="reclosure"):
            check()
    log = timeout
    # Any access receipt, success or failure, means the workstation answered: not recoverable.
    context = resume.release.receipt_context(opened, "access")
    for state in ("failure", "success"):
        statuses[:] = [dict(context=context, state=state)]
        with pytest.raises(SystemExit, match="unanswered access check"):
            check()
    statuses[:] = [dict(context="other")] * 100 + [
        dict(context=context, state="failure")
    ]
    with pytest.raises(SystemExit, match="reclosure"):
        check()
    statuses[:] = [dict(context=context.replace("/access/", "/home/"), state="success")]
    assert check()["settings_sha"] == "c" * 64
    interrupted = dict(
        context=context,
        state="failure",
        creator={"id": 17},
        description=resume.INTERRUPTED_SIGN_IN,
    )
    receipt_log = timeout.replace(
        b"Timed out waiting for the trusted workstation",
        b"Workstation failed or posted conflicting receipts",
    )
    for log in (timeout, receipt_log):
        statuses[:] = [interrupted]
        assert check()["settings_sha"] == "c" * 64
        for invalid in (
            [interrupted | {"creator": {"id": 18}}],
            [interrupted | {"description": "Trusted workstation verification failed"}],
            [interrupted | {"state": "success"}],
            [interrupted] + [dict(context="other")] * 99 + [interrupted],
        ):
            statuses[:] = invalid
            with pytest.raises(SystemExit, match="reclosure"):
                check()
    statuses.clear()
    with pytest.raises(SystemExit, match="reclosure"):
        check()
    log = timeout
    # The access wait still needs the fingerprint check to have passed and the reclose to succeed.
    steps["Verify running fingerprint and anonymous denial"] = "failure"
    with pytest.raises(SystemExit, match="reclosure"):
        check()
    steps["Verify running fingerprint and anonymous denial"] = "success"
    steps["Reclose ingress on failed or incomplete activation"] = "failure"
    with pytest.raises(SystemExit, match="reclosure"):
        check()


def test_legacy_interruption_is_bound_to_one_immutable_status():
    from scripts.resume_activation import reviewed_legacy_interruption

    row = dict(
        id=60200129583,
        description="Trusted workstation verification failed",
        context="knownfaces/46399415037/access/b878de1f12cfd7486bbafc7ab94e092a05f84e9398cfdc17e7fb248fb004ed9a",
    )
    assert reviewed_legacy_interruption("alonf/KnownFaces", row)
    assert not reviewed_legacy_interruption("other/repo", row)
    for changes in ({"id": 2}, {"context": "other"}, {"description": "Access denied"}):
        assert not reviewed_legacy_interruption("alonf/KnownFaces", row | changes)


def test_private_browser_binds_deadline_to_active_access_step():
    from scripts.resume_operator import access_deadline

    smoke = {
        "name": "Verify running fingerprint and anonymous denial",
        "conclusion": "success",
        "completed_at": "2026-11-30T10:00:00Z",
    }
    wait = {
        "name": "Wait for authenticated and unauthorized access checks",
        "status": "in_progress",
        "started_at": "2026-11-30T10:00:01Z",
    }
    job = {"name": "activate", "status": "in_progress", "steps": [smoke, wait]}
    assert access_deadline([job]).isoformat() == "2026-11-30T10:20:01+00:00"
    wait["status"] = "pending"
    assert access_deadline([job]).isoformat() == "2026-11-30T10:20:00+00:00"
    wait["status"] = "completed"
    with pytest.raises(SystemExit):
        access_deadline([job])
    wait["status"] = "in_progress"
    smoke["conclusion"] = "failure"
    with pytest.raises(SystemExit):
        access_deadline([job])


def test_only_window_closure_before_probe_is_an_interrupted_signin():
    from unittest.mock import MagicMock
    from scripts.resume_browser import probe_account, SignInWindowClosed

    browser = MagicMock()
    page = browser.new_context.return_value.__enter__.return_value.new_page.return_value
    closed = RuntimeError("Target page, context or browser has been closed")
    page.wait_for_function.side_effect = closed
    page.is_closed.return_value = True
    args = (browser, "https://site", "synthetic", "gateway", "owner", True)
    page.goto.side_effect = RuntimeError(
        "Page.goto: Target page, context or browser has been closed\nCall log:\n  - navigating"
    )
    with pytest.raises(SignInWindowClosed):
        probe_account(*args)
    page.wait_for_function.assert_not_called()
    page.evaluate.assert_not_called()
    page.goto.side_effect = None
    with pytest.raises(SignInWindowClosed):
        probe_account(*args)
    page.evaluate.assert_not_called()
    page.wait_for_function.side_effect = RuntimeError("Timeout")
    with pytest.raises(RuntimeError, match="Timeout"):
        probe_account(*args)
    page.wait_for_function.side_effect = None
    page.evaluate.side_effect = closed
    with pytest.raises(RuntimeError, match="Target page"):
        probe_account(*args)


@pytest.mark.parametrize(
    "outcomes,roles,raised",
    [
        (["closed", "ok", "ok"], [True, True, False], None),
        (["ok", "closed", "ok"], [True, False, False], None),
        (["closed", "closed"], [True, True], "closed"),
        (["closed", "ok", "closed"], [True, True, False], "closed"),
        (["ok", "denial failed"], [True, False], "denial failed"),
    ],
)
def test_browser_retries_only_interrupted_signin(monkeypatch, outcomes, roles, raised):
    import sys
    from unittest.mock import MagicMock
    from scripts import resume_browser as verifier

    playwright = MagicMock()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", playwright)
    probe = MagicMock(
        side_effect=[
            verifier.SignInWindowClosed()
            if result == "closed"
            else RuntimeError(result)
            if result != "ok"
            else result
            for result in outcomes
        ]
    )
    monkeypatch.setattr(verifier, "probe_account", probe)
    args = (
        {"siteName": "site", "authorizedUser": "owner"},
        "00000000-0000-4000-8000-000000000001",
        "fingerprint",
    )
    if raised:
        with pytest.raises(
            verifier.SignInWindowClosed if raised == "closed" else RuntimeError
        ):
            verifier.verify_access(*args)
    else:
        verifier.verify_access(*args)
    assert [call.args[-1] for call in probe.call_args_list] == roles
