"""Exercise both modes at the CLI boundary without a tenant or delegated credentials."""

import json
import sys
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from scripts import configure_entra as entra


def uid(n):
    return str(UUID(int=n))


@pytest.fixture
def directory_cli(tmp_path, monkeypatch):
    c = dict(
        subscription=uid(1),
        resourceGroup="test-group",
        siteName="fixture",
        authorizedUser=uid(2),
    )
    tenant, api_id, client_id = uid(3), uid(4), uid(5)
    origin = "https://fixture.azurewebsites.net"
    policy = tmp_path / "installed.json"
    policy.write_text(
        json.dumps(
            dict(
                resource=origin + "/mcp",
                tenant_id=tenant,
                api_id=api_id,
                connector_id=client_id,
                authorized_user_oid=c["authorizedUser"],
            )
        )
    )
    marker = "KnownFaces-" + str(
        uuid5(NAMESPACE_URL, c["subscription"] + "/test-group/fixture")
    )

    def app(role, aid, oid):
        return dict(
            id=oid,
            appId=aid,
            displayName="fixture-" + role,
            tags=[marker],
            signInAudience="AzureADMyOrg",
            api={},
            requiredResourceAccess=[],
        )

    api, client, browser = (
        app("api", api_id, uid(6)),
        app("chatgpt", client_id, uid(7)),
        app("photo-review", uid(8), uid(9)),
    )
    client["web"] = {"redirectUris": ["https://chatgpt.com/connector/oauth/example"]}
    apps = [api, client, browser]
    principals = [
        dict(appId=a["appId"], id=uid(20 + i), accountEnabled=True)
        for i, a in enumerate(apps)
    ]
    principals.append(
        dict(appId=entra.MICROSOFT_GRAPH_APP_ID, id=uid(90), accountEnabled=True)
    )
    grants = []
    methods = []

    def azure(*args):
        if args[0] == "account":
            return {"tenantId": tenant}
        if args[0] == "webapp":
            return {"defaultHostName": origin.removeprefix("https://")}
        method = args[args.index("--method") + 1]
        methods.append(method)
        if method != "GET":
            pytest.fail("Unexpected Graph mutation")
        u = urlsplit(args[args.index("--url") + 1])
        path = u.path.removeprefix("/v1.0/")
        where = parse_qs(u.query).get("$filter", [""])[0]
        if path == "applications":
            result = [
                a for a in apps if where == f"displayName eq '{a['displayName']}'"
            ]
        elif path == "servicePrincipals":
            result = [s for s in principals if where == f"appId eq '{s['appId']}'"]
        elif path == "oauth2PermissionGrants":
            result = [g for g in grants if where == f"clientId eq '{g['clientId']}'"]
        elif path.endswith(("/federatedIdentityCredentials", "/appRoleAssignments")):
            result = []
        else:
            pytest.fail("Unplanned Graph read")
        return {"value": result}

    monkeypatch.setattr(entra, "config", lambda _: c)
    monkeypatch.setattr(entra, "azure", azure)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "entra",
            "--config",
            "fixture",
            "--private-dir",
            str(tmp_path),
            "--production-review",
            "--home-policy",
            str(policy),
            "--workflow-scopes",
            "intake",
            "recognize",
            "label",
        ],
    )
    return apps, grants, principals, methods


@pytest.fixture
def graph_cli(directory_cli):
    apps, grants, principals, methods = directory_cli
    return apps[2], grants, principals, methods


@pytest.mark.parametrize(
    "case", ["valid", "no-owner-enroll", "connector-enroll", "tenant", "apply"]
)
def test_verify_existing_browser_enrollment(directory_cli, case):
    apps, grants, principals, methods = directory_cli
    api, chat, browser = apps
    connector = entra.WORKFLOW - {"knownfaces.enroll"}
    chat["requiredResourceAccess"] = entra.resource_access(api["appId"], connector)
    browser["requiredResourceAccess"] = entra.resource_access(
        api["appId"], [entra.PHOTO]
    )
    common = dict(
        consentType="Principal", principalId=uid(2), resourceId=principals[0]["id"]
    )
    grants.extend(
        [
            dict(
                common, clientId=principals[1]["id"], scope=" ".join(sorted(connector))
            ),
            dict(
                common,
                clientId=principals[2]["id"],
                scope=entra.PHOTO + " knownfaces.label knownfaces.enroll",
            ),
            dict(
                common,
                clientId=principals[2]["id"],
                resourceId=principals[3]["id"],
                scope="openid profile",
            ),
        ]
    )
    sys.argv.extend(["--require-browser-signin", "--verify-browser-enrollment"])
    if case == "valid":
        entra.main()
    else:
        if case == "apply":
            sys.argv.append("--apply")
        if case == "no-owner-enroll":
            grants[1]["scope"] = entra.PHOTO + " knownfaces.label"
        if case == "connector-enroll":
            grants[0]["scope"] += " knownfaces.enroll"
        if case == "tenant":
            grants[1]["consentType"] = "AllPrincipals"
        with pytest.raises(SystemExit):
            entra.main()
    assert set(methods) == (set() if case == "apply" else {"GET"})


@pytest.mark.parametrize(
    "drift",
    [
        "credential",
        "redirect",
        "public-client",
        "permission",
        "consent",
        "duplicate-consent",
    ],
)
def test_invalid_browser_blocks_all_graph_writes(graph_cli, drift):
    browser, grants, principals, methods = graph_cli
    grant = dict(
        id=uid(33),
        clientId=principals[2]["id"],
        resourceId=principals[0]["id"],
        principalId=uid(2),
        consentType="Principal",
        scope=entra.PHOTO,
    )
    if drift == "credential":
        browser["passwordCredentials"] = [{"keyId": uid(34)}]
    if drift == "redirect":
        browser["spa"] = {"redirectUris": ["https://other.invalid/photos/auth"]}
    if drift == "public-client":
        browser["isFallbackPublicClient"] = True
    if drift == "permission":
        browser["requiredResourceAccess"] = entra.resource_access(
            uid(4), {"knownfaces.label"}
        )
    if drift == "consent":
        grants.append(grant | {"consentType": "AllPrincipals"})
    if drift == "duplicate-consent":
        grants.extend([grant, grant])
    sys.argv.extend(["--apply", "--approved-digest", "0" * 64])
    with pytest.raises(SystemExit, match="browser|permission|consent"):
        entra.main()
    assert methods and set(methods) == {"GET"}


def test_preview_reads_and_reports_separate_grants(graph_cli, capsys):
    browser, _, _, methods = graph_cli
    entra.main()
    out = capsys.readouterr().out
    report = json.loads(out.split("Graph review digest")[0])
    assert report["photo-review"]["desiredGrant"] == [entra.PHOTO]
    assert report["chatgpt"]["desiredGrant"] == [
        "knownfaces.intake",
        "knownfaces.label",
        "knownfaces.read",
        "knownfaces.recognize",
    ]
    assert browser["id"] not in out and "chatgpt.com" not in out
    assert set(methods) == {"GET"}
    seal = out.split("Graph review digest ")[1].strip()
    browser["spa"] = {"redirectUris": ["https://fixture.azurewebsites.net/photos/auth"]}
    sys.argv.extend(["--apply", "--approved-digest", seal])
    with pytest.raises(SystemExit, match="reviewed production digest"):
        entra.main()
    assert set(methods) == {"GET"}


def test_partial_browser_creation_resumes_without_duplicate_app_or_grant(graph_cli):
    browser, _, principals, _ = graph_cli
    origin = "https://fixture.azurewebsites.net"
    scope_names = {
        "knownfaces.read",
        "knownfaces.intake",
        "knownfaces.recognize",
        "knownfaces.label",
    }
    from knownfaces.remote_policy import RemotePolicy
    from pathlib import Path

    installed = RemotePolicy.load(Path(sys.argv[sys.argv.index("--home-policy") + 1]))
    marker = browser["tags"][0]
    api, chat = (
        {
            "id": uid(6 + i),
            "appId": str(a),
            "api": {},
            "web": {"redirectUris": ["https://chatgpt.com/connector/oauth/example"]}
            if i
            else {},
        }
        for i, a in enumerate((installed.api_id, installed.connector_id))
    )
    state = {
        "api": {"app": api, "sp": principals[0], "grant": None},
        "chatgpt": {"app": chat, "sp": principals[1], "grant": None},
        "photo-review": {"app": None, "sp": None, "grant": None},
    }
    calls = []
    broken = True

    def graph(method, path, body):
        nonlocal broken
        calls.append((method, path))
        if path == "applications":
            return browser
        if path.startswith("applications/"):
            app = next(
                v["app"]
                for v in state.values()
                if v["app"] and path.endswith(v["app"]["id"])
            )
            app.update(body)
        elif path == "servicePrincipals":
            if broken:
                broken = False
                raise RuntimeError("temporary replication delay")
            return principals[2]
        elif path == "oauth2PermissionGrants":
            role = (
                "chatgpt" if body["clientId"] == principals[1]["id"] else "photo-review"
            )
            state[role]["grant"] = body | {"id": uid(88)}
        else:
            pytest.fail("Unexpected write")

    def diff():
        return entra.validate(
            state,
            str(installed.tenant_id),
            origin,
            str(installed.authorized_user_oid),
            scope_names,
            None,
            installed,
            True,
        )

    def apply():
        entra.reconcile(
            graph,
            "fixture",
            marker,
            state,
            diff(),
            origin,
            str(installed.authorized_user_oid),
            scope_names,
            None,
        )

    with pytest.raises(RuntimeError, match="replication"):
        apply()
    assert state["photo-review"]["app"] and state["chatgpt"]["grant"]
    apply()
    prior = len(calls)
    apply()
    assert prior == len(calls)
    assert calls.count(("POST", "applications")) == 1
    assert calls.count(("POST", "oauth2PermissionGrants")) == 2


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "label-granted",
        "label-requested",
        "missing",
        "tenant",
        "wrong-owner",
        "extra",
        "offline",
        "partial",
        "duplicate",
        "wrong-resource",
        "missing-photo",
    ],
)
def test_installed_browser_signin_preflight(graph_cli, capsys, case):
    _, grants, principals, methods = graph_cli
    api, _, browser, graph = principals
    photo = dict(
        clientId=browser["id"],
        resourceId=api["id"],
        principalId=uid(2),
        consentType="Principal",
        scope=entra.PHOTO,
        id=uid(51),
    )
    signin = photo | dict(resourceId=graph["id"], scope="profile openid", id=uid(52))
    if case == "label-granted":
        photo["scope"] += " knownfaces.label"
    if case == "label-requested":
        sys.argv.append("--browser-label")
    if case != "missing-photo":
        grants.append(photo)
    changes = {
        "tenant": {"consentType": "AllPrincipals", "principalId": None},
        "wrong-owner": {"principalId": uid(99)},
        "extra": {"scope": "openid profile User.Read"},
        "offline": {"scope": "openid profile offline_access"},
        "partial": {"scope": "openid"},
        "wrong-resource": {"resourceId": uid(96)},
    }
    if case != "missing":
        grants.append(signin | changes.get(case, {}))
    if case == "duplicate":
        grants.append(signin | {"id": uid(53)})
    sys.argv.append("--require-browser-signin")
    if case in {"valid", "label-granted", "label-requested", "missing-photo"}:
        entra.main()
        report = json.loads(capsys.readouterr().out.split("Graph review digest")[0])
        assert report["photo-review"]["singleUserGrant"]["add"] == (
            [entra.PHOTO]
            if case == "missing-photo"
            else ["knownfaces.label"]
            if case == "label-requested"
            else []
        )
        assert "knownfaces.label" not in report["photo-review"]["permissions"]["add"]
    else:
        with pytest.raises(SystemExit, match="consent"):
            entra.main()
    assert set(methods) == {"GET"}
