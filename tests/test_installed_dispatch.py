from pathlib import Path
import time

import pytest
import yaml

from scripts.installed_activation import parse_evidence
from scripts.installed_operator import require_current_grants


def test_run_evidence_requires_fresh_owner_success():
    now = int(time.time())
    a, b = "a" * 64, "b" * 64
    row = dict(creator={"id": 7}, state="success", description=f"{a} {b} {now}")
    assert parse_evidence(row, "7") == dict(binding=a, settings_sha=b, checked=now)
    for invalid in [
        dict(creator={"id": 8}),
        dict(state="failure"),
        dict(description=f"{a} {b} {now - 901}"),
        dict(description="approved"),
    ]:
        with pytest.raises(SystemExit):
            parse_evidence(row | invalid, "7")


def test_preflight_requires_zero_graph_diff():
    delta = {"add": [], "remove": []}
    client = dict(
        registration="existing",
        principal="existing",
        redirect="keep",
        permissions=delta,
        singleUserGrant=delta,
    )
    diff = dict(
        api=dict(
            registration="existing",
            principal="existing",
            tokenVersion=[2, 2],
            addIdentifierCount=0,
            scopes=delta,
        ),
        chatgpt=client,
        **{"photo-review": client},
    )
    require_current_grants(diff)
    for role in ("chatgpt", "photo-review"):
        for field in ("permissions", "singleUserGrant"):
            with pytest.raises(SystemExit):
                require_current_grants(
                    diff | {role: client | {field: {"add": ["scope"], "remove": []}}}
                )


def test_installed_writer_is_bound_to_owner_dispatch_and_successful_preview():
    workflow = yaml.safe_load(Path(".github/workflows/routine.yml").read_text())
    writer = yaml.safe_load(Path(".github/workflows/installed-writer.yml").read_text())
    assert set(workflow[True]) == {"workflow_dispatch"} and set(writer[True]) == {
        "workflow_call"
    }
    assert workflow["jobs"]["activate-installed"]["needs"] == "installed-preview"
    assert (
        workflow["jobs"]["activate-installed"]["uses"]
        == "./.github/workflows/installed-writer.yml"
    )
    assert "'activate-installed'" in workflow["jobs"]["release"]["if"]
    required = {
        "AZURE_TENANT_ID",
        "AZURE_SUBSCRIPTION_ID",
        "KF_GROUP",
        "KF_SITE",
        "KF_LOCATION",
        "KF_PUBLISH_TARGETS",
    }
    assert workflow["jobs"]["activate-installed"]["secrets"] == {
        name: "${{ secrets." + name + " }}" for name in required
    }
    assert writer[True]["workflow_call"]["secrets"] == {
        name: {"required": True} for name in required
    }
    job = writer["jobs"]["activate"]
    for condition in (
        "workflow_dispatch",
        "github.workflow_ref",
        "/routine.yml@refs/heads/main",
        "github.actor_id == vars.KF_RELEASE_OWNER_ID",
        "github.ref_protected",
        "github.event.inputs.operation == 'activate-installed'",
        "github.run_attempt == '1'",
    ):
        assert condition in job["if"]
    assert [s["run"] for s in job["steps"] if "run" in s][-3:] == [
        "python3 -m scripts.installed_activation open",
        "python3 -m scripts.installed_activation smoke",
        "python3 -m scripts.installed_activation close",
    ]
    assert "failure() || cancelled()" in job["steps"][-1]["if"]
    fic = Path("infra/bootstrap/installed-activation.bicep").read_text()
    for claim in (
        "repository_id",
        "repository_owner_id",
        "job_workflow_ref",
        "installed-writer.yml@refs/heads/main",
    ):
        assert claim in fic
    assert " matches " not in fic
