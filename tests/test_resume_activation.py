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
