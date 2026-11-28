"""Reconcile the single-tenant resource and private connector registrations for the read pilot."""

import argparse
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from scripts.bootstrap_infra import azure, config


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", type=Path, required=True)
    cli.add_argument("--private-dir", type=Path, required=True)
    cli.add_argument("--redirect", help="Exact callback from ChatGPT when available")
    cli.add_argument("--apply", action="store_true")
    cli.add_argument(
        "--workflow-scopes",
        nargs="*",
        choices=["intake", "recognize", "label", "enroll"],
        help="Explicitly reconcile this user's photo workflow grants. An empty list restores read-only.",
    )
    cli.add_argument(
        "--production-review",
        action="store_true",
        help="Configure the dedicated single-user browser SPA and write a proposed production home policy",
    )
    cli.add_argument(
        "--home-policy",
        type=Path,
        help="Private copy of the installed policy, including existing owner mappings",
    )
    cli.add_argument(
        "--without-read",
        action="store_true",
        help="Omit the MCP history/read grant from an explicit workflow scope set",
    )
    args = cli.parse_args()
    if args.without_read and args.workflow_scopes is None:
        cli.error("--without-read needs explicit --workflow-scopes")
    if args.production_review and (
        args.workflow_scopes is None or not args.home_policy
    ):
        cli.error(
            "--production-review needs --home-policy and explicit --workflow-scopes"
        )
    c = config(args.config)
    requested = {"read", *(args.workflow_scopes or [])}
    if args.without_read:
        requested.discard("read")
    scope_text = " ".join("knownfaces." + s for s in sorted(requested))
    redirect = urlsplit(args.redirect or "")
    if args.redirect and (
        redirect.scheme != "https"
        or redirect.netloc != "chatgpt.com"
        or redirect.query
        or redirect.fragment
        or not redirect.path.startswith("/")
    ):
        cli.error("Supply the exact HTTPS callback displayed by ChatGPT")
    dest = args.private_dir.resolve()
    if dest.is_relative_to(Path.cwd().resolve()):
        cli.error("Choose a private directory outside the release checkout")
    if not args.apply:
        print(
            f"Would configure a single-tenant API and dedicated connector with one user's grants: {scope_text}"
        )
        if args.production_review:
            print(
                "Would configure a separate PKCE browser client, HTTPS /photos/auth redirect and single-user knownfaces.photo.view grant."
            )
        return
    tenant = azure("account", "show", "--subscription", c["subscription"])["tenantId"]
    host = azure(
        "webapp",
        "show",
        "--subscription",
        c["subscription"],
        "-g",
        c["resourceGroup"],
        "-n",
        c["siteName"],
    )["defaultHostName"]
    if not host.endswith(".azurewebsites.net"):
        raise SystemExit("Unexpected App Service hostname")
    dest.mkdir(mode=0o700, exist_ok=True)

    def graph(method, path, body=None):
        flags = [
            "rest",
            "--subscription",
            c["subscription"],
            "--method",
            method,
            "--url",
            "https://graph.microsoft.com/v1.0/" + path,
        ]
        if body is None:
            return azure(*flags)
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "request.json"
            file.write_text(json.dumps(body))
            return azure(
                *flags,
                "--headers",
                "Content-Type=application/json",
                "--body",
                "@" + str(file),
            )

    def find(kind, condition):
        page = graph("GET", kind + "?" + urlencode({"$filter": condition}))
        if page.get("@odata.nextLink") or len(page["value"]) > 1:
            raise SystemExit("Ambiguous identity or consent")
        return next(iter(page["value"]), None)

    marker = "KnownFaces-" + str(
        uuid5(
            NAMESPACE_URL,
            c["subscription"] + "/" + c["resourceGroup"] + "/" + c["siteName"],
        )
    )

    def application(suffix):
        name = c["siteName"] + "-" + suffix
        obj = find("applications", f"displayName eq '{name}'")
        if obj:
            if (
                marker not in obj.get("tags", [])
                or obj["signInAudience"] != "AzureADMyOrg"
            ):
                raise SystemExit(
                    "Application name is already in use outside this deployment"
                )
            return obj
        return graph(
            "POST",
            "applications",
            dict(displayName=name, tags=[marker], signInAudience="AzureADMyOrg"),
        )

    def principal(app):
        return find("servicePrincipals", "appId eq '" + app["appId"] + "'") or graph(
            "POST", "servicePrincipals", {"appId": app["appId"]}
        )

    api, client = application("api"), application("chatgpt")
    if args.production_review:
        from knownfaces.remote_policy import RemotePolicy

        installed = RemotePolicy.load(args.home_policy)
        if (
            str(installed.api_id) != api["appId"]
            or str(installed.connector_id) != client["appId"]
            or str(installed.tenant_id) != tenant
            or str(installed.authorized_user_oid) != c["authorizedUser"]
            or installed.resource != f"https://{host}/mcp"
        ):
            raise SystemExit("Installed policy disagrees with target")
    scopes = [
        dict(
            id=str(uuid5(UUID(api["appId"]), scope)),
            value="knownfaces." + scope,
            type="Admin",
            isEnabled=True,
            adminConsentDisplayName="KnownFaces " + scope,
            adminConsentDescription="Allow this delegated KnownFaces operation: "
            + scope,
        )
        for scope in (
            "read",
            "recognize",
            "manage",
            "intake",
            "label",
            "enroll",
            "photo.view",
        )
    ]
    graph(
        "PATCH",
        "applications/" + api["id"],
        dict(
            api=dict(requestedAccessTokenVersion=2, oauth2PermissionScopes=scopes),
        ),
    )
    # ChatGPT sends the HTTPS MCP URL as resource and an api://-qualified scope.
    # Register both on the same v2 API so Entra resolves them to the same audience.
    identifiers = api.get("identifierUris", [])
    required = ["api://" + api["appId"], f"https://{host}/mcp"]
    if any(uri not in identifiers for uri in required):
        graph(
            "PATCH",
            "applications/" + api["id"],
            {"identifierUris": list(dict.fromkeys([*identifiers, *required]))},
        )
    redirects = (client.get("web") or {}).get("redirectUris", [])
    graph(
        "PATCH",
        "applications/" + client["id"],
        dict(
            **(
                {"web": {"redirectUris": [*redirects, args.redirect]}}
                if args.redirect and args.redirect not in redirects
                else {}
            ),
            requiredResourceAccess=[
                {
                    "resourceAppId": api["appId"],
                    "resourceAccess": [
                        {"type": "Scope", "id": scope["id"]}
                        for scope in scopes
                        if scope["value"].split(".")[-1] in requested
                    ],
                }
            ]
            if requested
            else [],
        ),
    )
    rsp, csp = principal(api), principal(client)
    binding = f"clientId eq '{csp['id']}' and resourceId eq '{rsp['id']}'"
    grants = graph("GET", "oauth2PermissionGrants?" + urlencode({"$filter": binding}))
    for grant in grants["value"]:
        if (
            grant.get("principalId") != c["authorizedUser"]
            or not set(grant.get("scope", "").split()).issubset(
                {
                    "knownfaces." + s
                    for s in ("read", "intake", "recognize", "label", "enroll")
                }
                if args.workflow_scopes is not None
                else {"knownfaces.read"}
            )
            or grant.get("consentType") != "Principal"
        ):
            raise SystemExit(
                "Unexpected existing consent; review access before proceeding"
            )
    if grants.get("@odata.nextLink") or len(grants["value"]) > 1:
        raise SystemExit("Unexpected number of delegated grants")
    if not requested:
        if grants["value"]:
            graph("DELETE", "oauth2PermissionGrants/" + grants["value"][0]["id"])
    elif not grants["value"]:
        graph(
            "POST",
            "oauth2PermissionGrants",
            dict(
                clientId=csp["id"],
                resourceId=rsp["id"],
                consentType="Principal",
                principalId=c["authorizedUser"],
                scope=scope_text,
            ),
        )
    elif set(grants["value"][0]["scope"].split()) != set(scope_text.split()):
        graph(
            "PATCH",
            "oauth2PermissionGrants/" + grants["value"][0]["id"],
            {"scope": scope_text},
        )
    if args.production_review:
        browser = application("photo-review")
        redirect_uri = f"https://{host}/photos/auth"
        if (
            (browser.get("passwordCredentials") or browser.get("keyCredentials"))
            or (browser.get("web") or {}).get("redirectUris")
            or set((browser.get("spa") or {}).get("redirectUris", [])) - {redirect_uri}
        ):
            raise SystemExit("Unexpected browser credentials or redirect bindings")
        photo_scope = "knownfaces.photo.view"
        scope_id = next(s["id"] for s in scopes if s["value"] == photo_scope)
        graph(
            "PATCH",
            "applications/" + browser["id"],
            {
                "spa": {"redirectUris": [redirect_uri]},
                "isFallbackPublicClient": False,
                "requiredResourceAccess": [
                    {
                        "resourceAppId": api["appId"],
                        "resourceAccess": [{"type": "Scope", "id": scope_id}],
                    }
                ],
            },
        )
        bsp = principal(browser)
        existing = graph(
            "GET",
            "oauth2PermissionGrants?"
            + urlencode({"$filter": f"clientId eq '{bsp['id']}'"}),
        )
        expected = {
            "clientId": bsp["id"],
            "resourceId": rsp["id"],
            "consentType": "Principal",
            "principalId": c["authorizedUser"],
            "scope": photo_scope,
        }
        if existing.get("@odata.nextLink") or any(
            any(row.get(k) != v for k, v in expected.items())
            for row in existing["value"]
        ):
            raise SystemExit("Unexpected existing browser grants")
        if not existing["value"]:
            graph("POST", "oauth2PermissionGrants", expected)
        policy = installed.model_dump(mode="json")
        policy.update(
            read_enabled="read" in requested, recognize_enabled="recognize" in requested
        )
        policy["photo_review"] = (policy.get("photo_review") or {}) | {
            "network": "internet",
            "app_origin": f"https://{host}",
            "browser_client_id": browser["appId"],
            "permissions": sorted(requested & {"intake", "label", "enroll"}),
        }
        output = dest / "production-policy.json"
        validated = RemotePolicy.model_validate(policy)
        with tempfile.NamedTemporaryFile(mode="w", dir=dest, delete=False) as file:
            file.write(validated.model_dump_json(indent=2))
        os.replace(file.name, output)
        print(
            "Prepared private production-policy.json. Install it separately on the reviewed home release."
        )
    if args.workflow_scopes is not None:
        print(
            "Workflow grants reconciled. Home permissions are controlled independently."
        )
        return
    policy = dict(
        resource="https://" + host + "/mcp",
        tenant_id=tenant,
        api_id=api["appId"],
        connector_id=client["appId"],
        authorized_user_oid=c["authorizedUser"],
        recognize_enabled=False,
        manage_enabled=False,
        cameras=c.get("cameras", {}),
        subjects=c.get("subjects", {}),
        snapshots={},
    )

    def exclusive(name, value):
        with os.fdopen(
            os.open(dest / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            json.dump(value, f, indent=2)

    if (dest / "policy.json").exists():
        if json.loads((dest / "policy.json").read_bytes()) != policy:
            raise SystemExit(
                "Private policy differs; preserve and review the owner's mappings"
            )
    else:
        exclusive("policy.json", policy)
    if not (dest / "connector.json").exists():
        if client.get("passwordCredentials"):
            raise SystemExit(
                "A connector secret already exists. Supply its private record or approve rotation."
            )
        credential = graph(
            "POST",
            "applications/" + client["id"] + "/addPassword",
            {
                "passwordCredential": {
                    "displayName": "KnownFaces private ChatGPT connector"
                }
            },
        )
        exclusive(
            "connector.json",
            dict(
                client_id=client["appId"],
                client_secret=credential["secretText"],
                expires=credential["endDateTime"],
            ),
        )
    elif (
        json.loads((dest / "connector.json").read_bytes())["client_id"]
        != client["appId"]
    ):
        raise SystemExit(
            "Existing connector credential belongs to another registration"
        )
    print(
        "Private policy and connector credential are ready in the selected directory."
    )


if __name__ == "__main__":
    main()
