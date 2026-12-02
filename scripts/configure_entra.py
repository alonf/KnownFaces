"""Preview and reconcile KnownFaces registrations and delegated grants in one tenant."""

import argparse
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from scripts.azure_release import digest
from scripts.bootstrap_infra import azure, config

MICROSOFT_GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
SIGNIN_SCOPES = {"openid", "profile"}
PHOTO = "knownfaces.photo.view"
WORKFLOW = {
    "knownfaces." + s for s in ("read", "intake", "recognize", "label", "enroll")
}
PENDING = "00000000-0000-4000-8000-000000000000"


def scopes(api_id):
    return {
        "knownfaces." + name: dict(
            id=str(uuid5(UUID(api_id), name)),
            value="knownfaces." + name,
            type="Admin",
            isEnabled=True,
            adminConsentDisplayName="KnownFaces " + name,
            adminConsentDescription="Allow this delegated KnownFaces operation: "
            + name,
        )
        for name in (
            "read",
            "recognize",
            "manage",
            "intake",
            "label",
            "enroll",
            "photo.view",
        )
    }


def resource_access(api_id, names):
    definitions = scopes(api_id)
    return (
        [
            {
                "resourceAppId": api_id,
                "resourceAccess": [
                    {"id": definitions[n]["id"], "type": "Scope"} for n in sorted(names)
                ],
            }
        ]
        if names
        else []
    )


def rows(graph, path, condition=None, *, select=None):
    query = {}
    if condition:
        query["$filter"] = condition
    if select:
        query["$select"] = select
    if query:
        path += "?" + urlencode(query)
    result = graph("GET", path)
    if result.get("@odata.nextLink"):
        raise SystemExit("Unexpected paginated identity or permission set")
    return result["value"]


def one(values):
    if len(values) > 1:
        raise SystemExit("Ambiguous registration, principal or consent")
    return next(iter(values), None)


def browser_api_grants(graph, consents, browser_sp, owner, require_signin):
    """Validate Graph sign-in consent separately from KnownFaces API consent."""
    graph_sp = one(
        rows(
            graph,
            "servicePrincipals",
            f"appId eq '{MICROSOFT_GRAPH_APP_ID}'",
            select="id,appId,accountEnabled",
        )
    )
    if (
        not graph_sp
        or graph_sp["appId"] != MICROSOFT_GRAPH_APP_ID
        or graph_sp.get("accountEnabled") is not True
    ):
        raise SystemExit("Microsoft Graph principal unavailable")
    signin = one([g for g in consents if g["resourceId"] == graph_sp["id"]])
    if signin is None:
        if require_signin:
            raise SystemExit("Missing owner-specific browser sign-in consent")
    elif (
        signin["clientId"] != browser_sp["id"]
        or signin["principalId"] != owner
        or signin["consentType"] != "Principal"
        or set(signin["scope"].split()) != SIGNIN_SCOPES
    ):
        raise SystemExit("Unexpected browser sign-in consent")
    return [g for g in consents if g["resourceId"] != graph_sp["id"]]


def load_state(graph, site, marker, production, owner, *, require_signin=False):
    state = {}
    for role in (
        ["api", "chatgpt", "photo-review"] if production else ["api", "chatgpt"]
    ):
        app = one(rows(graph, "applications", f"displayName eq '{site}-{role}'"))
        sp = grant = None
        if app:
            if marker not in app["tags"] or app["signInAudience"] != "AzureADMyOrg":
                raise SystemExit(f"Unexpected ownership or audience for {role}")
            sp = one(rows(graph, "servicePrincipals", f"appId eq '{app['appId']}'"))
            if sp and sp.get("accountEnabled") is not True:
                raise SystemExit(f"Disabled {role} principal requires operator review")
            if (
                role == "photo-review"
                and sp
                and (sp.get("passwordCredentials") or sp.get("keyCredentials"))
            ):
                raise SystemExit("Unexpected browser principal credentials")
            if role == "photo-review" and rows(
                graph, f"applications/{app['id']}/federatedIdentityCredentials"
            ):
                raise SystemExit("Unexpected federated browser credential")
            if sp and role != "api":
                consents = rows(
                    graph, "oauth2PermissionGrants", f"clientId eq '{sp['id']}'"
                )
                if any(row.get("consentType") == "AllPrincipals" for row in consents):
                    raise SystemExit(
                        f"Tenant-wide consent found on the dedicated {role} client"
                    )
                if role == "photo-review" and (require_signin or consents):
                    consents = browser_api_grants(
                        graph, consents, sp, owner, require_signin
                    )
                grant = one(consents)
                if rows(graph, f"servicePrincipals/{sp['id']}/appRoleAssignments"):
                    raise SystemExit(f"Unexpected application permissions for {role}")
        state[role] = dict(app=app, sp=sp, grant=grant)
    return state


def declared(app, api_id, allowed):
    by_id = {s["id"]: name for name, s in scopes(api_id).items() if name in allowed}
    found = set()
    for resource in (app or {}).get("requiredResourceAccess", []):
        if resource["resourceAppId"] != api_id:
            raise SystemExit("Unexpected required resource on dedicated client")
        for permission in resource["resourceAccess"]:
            if permission["type"] != "Scope" or permission["id"] not in by_id:
                raise SystemExit("Unexpected declared client permission")
            found.add(by_id[permission["id"]])
    return found


def granted(entry, resource_sp, owner, allowed):
    grant = entry["grant"]
    if not grant:
        return set()
    names = set(grant["scope"].split())
    if (
        not resource_sp
        or grant["resourceId"] != resource_sp["id"]
        or grant["clientId"] != entry["sp"]["id"]
        or grant["consentType"] != "Principal"
        or grant["principalId"] != owner
        or not names <= allowed
    ):
        raise SystemExit("Unexpected delegated consent binding")
    return names


def browser_policy(installed, browser_id, origin, requested):
    from knownfaces.remote_policy import RemotePolicy

    data = installed.model_dump(mode="json")
    data.update(
        read_enabled="knownfaces.read" in requested,
        recognize_enabled="knownfaces.recognize" in requested,
    )
    data["photo_review"] = (data.get("photo_review") or {}) | {
        "network": "internet",
        "app_origin": origin,
        "browser_client_id": browser_id,
        "permissions": sorted(
            n.split(".")[1]
            for n in requested
            & {"knownfaces.intake", "knownfaces.label", "knownfaces.enroll"}
        ),
    }
    return RemotePolicy.model_validate(data)


def validate(
    state,
    tenant,
    origin,
    owner,
    requested,
    redirect,
    installed,
    explicit,
    *,
    browser_label=False,
    verify_browser_enrollment=False,
):
    api = state["api"]["app"] or {}
    client = state["chatgpt"]["app"] or {}
    api_id = api.get("appId", PENDING)
    definitions = scopes(api_id)
    current = api.get("api") or {}
    published = current.get("oauth2PermissionScopes", [])
    for item in published:
        expected = definitions.get(item["value"])
        if not expected or any(
            item.get(k) != expected[k] for k in ("id", "type", "isEnabled")
        ):
            raise SystemExit("Unexpected API scope definition")
    if current.get("preAuthorizedApplications") or current.get(
        "knownClientApplications"
    ):
        raise SystemExit("Unexpected API client preauthorization")
    identifiers = {"api://" + api_id, origin + "/mcp"}
    if set(api.get("identifierUris", [])) - identifiers:
        raise SystemExit("Unexpected API identifier binding")
    callbacks = (client.get("web") or {}).get("redirectUris", [])
    for uri in [*callbacks, *([redirect] if redirect else [])]:
        u = urlsplit(uri)
        if (
            u.scheme != "https"
            or u.netloc != "chatgpt.com"
            or u.fragment
            or u.query
            or not u.path.startswith("/")
        ):
            raise SystemExit("Unexpected ChatGPT callback")

    def delta(before, after):
        return {"add": sorted(after - before), "remove": sorted(before - after)}

    diff = {
        "api": {
            "registration": "existing" if api else "create",
            "principal": "existing" if state["api"]["sp"] else "create",
            "tokenVersion": [current.get("requestedAccessTokenVersion"), 2],
            "addIdentifierCount": len(identifiers - set(api.get("identifierUris", []))),
            "scopes": delta({s["value"] for s in published}, set(definitions)),
        }
    }
    if installed:
        if (
            str(installed.api_id) != api_id
            or str(installed.connector_id) != client.get("appId")
            or str(installed.tenant_id) != tenant
            or str(installed.authorized_user_oid) != owner
            or installed.resource != origin + "/mcp"
            or not (callbacks or redirect)
        ):
            raise SystemExit(
                "Installed policy or connector callback disagrees with production target"
            )
        browser = state["photo-review"]["app"] or {}
        web = browser.get("web") or {}
        uris = set((browser.get("spa") or {}).get("redirectUris", []))
        if (
            browser.get("passwordCredentials")
            or browser.get("keyCredentials")
            or web.get("redirectUris")
            or any((web.get("implicitGrantSettings") or {}).values())
            or (browser.get("publicClient") or {}).get("redirectUris")
            or browser.get("isFallbackPublicClient")
            or uris - {origin + "/photos/auth"}
            or browser.get("identifierUris")
            or browser.get("appRoles")
            or (browser.get("api") or {}).get("oauth2PermissionScopes")
        ):
            raise SystemExit(
                "Unexpected browser credentials, permissions or redirect bindings"
            )
        pinned = installed.photo_review and installed.photo_review.browser_client_id
        if pinned and str(pinned) != browser.get("appId"):
            raise SystemExit("Browser registration differs from installed policy")
        browser_policy(installed, browser.get("appId", PENDING), origin, requested)
    for role in state.keys() - {"api"}:
        entry = state[role]
        target = {PHOTO} if role == "photo-review" else requested
        allowed = {PHOTO} if role == "photo-review" else WORKFLOW
        allowed_grants = (
            allowed | {"knownfaces.label"} if role == "photo-review" else allowed
        )
        if verify_browser_enrollment and role == "photo-review":
            allowed_grants = allowed_grants | {"knownfaces.enroll"}
        before = granted(
            entry,
            state["api"]["sp"],
            owner,
            allowed_grants if explicit else {"knownfaces.read"},
        )
        # The editable screen uses incremental delegated consent. The browser
        # registration continues to declare only its original viewing permission.
        grant_target = target
        if role == "photo-review" and (browser_label or "knownfaces.label" in before):
            grant_target = target | {"knownfaces.label"}
        if verify_browser_enrollment:
            if role == "photo-review":
                grant_target = {PHOTO, "knownfaces.label", "knownfaces.enroll"}
            if (
                before != grant_target
                or declared(entry["app"], api_id, allowed) != target
            ):
                raise SystemExit("Owner-only browser or connector permissions changed")
        diff[role] = {
            "registration": "existing" if entry["app"] else "create",
            "principal": "existing" if entry["sp"] else "create",
            "redirect": ("add" if not uris else "keep")
            if role == "photo-review"
            else ("add" if redirect and redirect not in callbacks else "keep"),
            "permissions": delta(declared(entry["app"], api_id, allowed), target),
            "singleUserGrant": delta(before, grant_target),
            "desiredGrant": sorted(grant_target),
        }
    return diff


def reconcile(graph, site, marker, state, diff, origin, owner, requested, redirect):
    for role, entry in state.items():
        if not entry["app"]:
            entry["app"] = graph(
                "POST",
                "applications",
                {
                    "displayName": site + "-" + role,
                    "tags": [marker],
                    "signInAudience": "AzureADMyOrg",
                },
            )
        app = entry["app"]
        api_id = state["api"]["app"]["appId"]
        patch = {}
        change = diff[role]
        if role == "api":
            current = app.get("api") or {}
            existing = current.get("oauth2PermissionScopes", [])
            missing = change["scopes"]["add"]
            if missing or current.get("requestedAccessTokenVersion") != 2:
                patch["api"] = {
                    "requestedAccessTokenVersion": 2,
                    "oauth2PermissionScopes": [
                        *existing,
                        *(scopes(api_id)[n] for n in missing),
                    ],
                }
            if change["addIdentifierCount"]:
                patch["identifierUris"] = ["api://" + api_id, origin + "/mcp"]
        else:
            target = {PHOTO} if role == "photo-review" else requested
            if any(change["permissions"].values()):
                patch["requiredResourceAccess"] = resource_access(api_id, target)
            if change["redirect"] == "add":
                if role == "photo-review":
                    patch.update(
                        spa={"redirectUris": [origin + "/photos/auth"]},
                        isFallbackPublicClient=False,
                    )
                else:
                    callbacks = (app.get("web") or {}).get("redirectUris", [])
                    patch["web"] = {"redirectUris": [*callbacks, redirect]}
        if patch:
            graph("PATCH", "applications/" + app["id"], patch)
        if not entry["sp"]:
            entry["sp"] = graph("POST", "servicePrincipals", {"appId": app["appId"]})
        if role != "api" and any(change["singleUserGrant"].values()):
            target = set(change["desiredGrant"])
            grant = entry["grant"]
            body = {"scope": " ".join(sorted(target))}
            if not target:
                graph("DELETE", "oauth2PermissionGrants/" + grant["id"])
            elif grant:
                graph("PATCH", "oauth2PermissionGrants/" + grant["id"], body)
            else:
                graph(
                    "POST",
                    "oauth2PermissionGrants",
                    body
                    | {
                        "clientId": entry["sp"]["id"],
                        "resourceId": state["api"]["sp"]["id"],
                        "consentType": "Principal",
                        "principalId": owner,
                    },
                )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", required=True, type=Path)
    cli.add_argument("--private-dir", required=True, type=Path)
    cli.add_argument("--redirect")
    cli.add_argument("--apply", action="store_true")
    cli.add_argument(
        "--approved-digest", help="Reviewed production Graph preview digest"
    )
    cli.add_argument(
        "--workflow-scopes",
        nargs="*",
        choices=["intake", "recognize", "label", "enroll"],
    )
    cli.add_argument("--production-review", action="store_true")
    cli.add_argument(
        "--require-browser-signin",
        action="store_true",
        help="Verify the installed browser owner has exactly openid and profile on Microsoft Graph",
    )
    cli.add_argument(
        "--browser-label",
        action="store_true",
        help="Include owner-only browser labeling consent",
    )
    cli.add_argument("--home-policy", type=Path)
    cli.add_argument(
        "--verify-browser-enrollment",
        action="store_true",
        help="Verify an existing owner-only enrollment grant without applying changes",
    )
    cli.add_argument("--without-read", action="store_true")
    args = cli.parse_args()
    if args.verify_browser_enrollment and (
        not args.require_browser_signin
        or args.apply
        or args.without_read
        or set(args.workflow_scopes or []) != {"intake", "recognize", "label"}
    ):
        cli.error(
            "Browser enrollment verification requires a read-only production sign-in check with the existing connector scopes"
        )
    if args.require_browser_signin and (not args.production_review or args.apply):
        cli.error("Browser sign-in preflight requires a read-only production review")
    explicit = args.workflow_scopes is not None
    if args.browser_label and not args.production_review:
        cli.error("Browser labeling requires the installed production policy")
    if args.without_read and not explicit:
        cli.error("--without-read requires explicit --workflow-scopes")
    if args.production_review and (
        not explicit or not args.home_policy or "enroll" in args.workflow_scopes
    ):
        cli.error(
            "Production release requires the installed policy and explicit scopes with enrollment disabled"
        )
    requested = {"knownfaces." + s for s in args.workflow_scopes or []}
    if not args.without_read:
        requested.add("knownfaces.read")
    dest = args.private_dir.resolve()
    if dest.is_relative_to(Path.cwd().resolve()):
        cli.error("Choose a private directory outside the release checkout")
    c = config(args.config)
    sub, site, owner = c["subscription"], c["siteName"], c["authorizedUser"]
    tenant = azure("account", "show", "--subscription", sub)["tenantId"]
    host = azure(
        "webapp", "show", "--subscription", sub, "-g", c["resourceGroup"], "-n", site
    )["defaultHostName"]
    if host != site + ".azurewebsites.net":
        raise SystemExit("Unexpected App Service hostname")
    origin = "https://" + host
    marker = "KnownFaces-" + str(
        uuid5(NAMESPACE_URL, sub + "/" + c["resourceGroup"] + "/" + site)
    )

    def graph(method, path, body=None):
        flags = [
            "rest",
            "--subscription",
            sub,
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

    installed = None
    if args.production_review:
        from knownfaces.remote_policy import RemotePolicy

        installed = RemotePolicy.load(args.home_policy)
    state = load_state(
        graph,
        site,
        marker,
        args.production_review,
        owner,
        require_signin=args.require_browser_signin,
    )
    diff = validate(
        state,
        tenant,
        origin,
        owner,
        requested,
        args.redirect,
        installed,
        explicit,
        browser_label=args.browser_label,
        verify_browser_enrollment=args.verify_browser_enrollment,
    )

    def local_policy():
        return dict(
            resource=origin + "/mcp",
            tenant_id=tenant,
            api_id=state["api"]["app"]["appId"],
            connector_id=state["chatgpt"]["app"]["appId"],
            authorized_user_oid=owner,
            recognize_enabled=False,
            manage_enabled=False,
            cameras=c.get("cameras", {}),
            subjects=c.get("subjects", {}),
            snapshots={},
        )

    policy_file, cred_file = dest / "policy.json", dest / "connector.json"
    if not explicit:
        client = state["chatgpt"]["app"] or {}
        if cred_file.exists():
            if json.loads(cred_file.read_bytes())["client_id"] != client.get("appId"):
                raise SystemExit("Private credential belongs to a different client")
        elif client.get("passwordCredentials"):
            raise SystemExit(
                "Existing credential requires its private record or approved rotation"
            )
        if policy_file.exists() and (
            not client
            or not state["api"]["app"]
            or json.loads(policy_file.read_bytes()) != local_policy()
        ):
            raise SystemExit("Private policy differs from the requested binding")
    print(json.dumps(diff, sort_keys=True, indent=2))

    # Bind review to the target and observed registrations/consent. Graph collection
    # ordering is unspecified; canonicalize arrays before hashing.
    def canonical(obj):
        if isinstance(obj, dict):
            return {
                k: canonical(v) for k, v in obj.items() if not k.startswith("@odata.")
            }
        if isinstance(obj, list):
            return sorted(
                (canonical(v) for v in obj), key=lambda v: json.dumps(v, sort_keys=True)
            )
        return obj

    if installed:
        seal = digest(
            canonical(
                [
                    state,
                    diff,
                    tenant,
                    origin,
                    owner,
                    args.redirect,
                    installed.model_dump(mode="json"),
                ]
            )
        )
        print("Graph review digest", seal)
        if args.apply and args.approved_digest != seal:
            raise SystemExit(
                "Graph state or request differs from the reviewed production digest"
            )
    if not args.apply:
        return
    dest.mkdir(mode=0o700, exist_ok=True)
    reconcile(graph, site, marker, state, diff, origin, owner, requested, args.redirect)
    if installed:
        validated = browser_policy(
            installed, state["photo-review"]["app"]["appId"], origin, requested
        )
        with tempfile.NamedTemporaryFile(mode="w", dir=dest, delete=False) as f:
            f.write(validated.model_dump_json(indent=2))
        os.replace(f.name, dest / "production-policy.json")
    if explicit:
        return

    def exclusive(path, value):
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            json.dump(value, f, indent=2)

    if not policy_file.exists():
        exclusive(policy_file, local_policy())
    if not cred_file.exists():
        app = state["chatgpt"]["app"]
        cred = graph(
            "POST",
            f"applications/{app['id']}/addPassword",
            {
                "passwordCredential": {
                    "displayName": "KnownFaces private ChatGPT connector"
                }
            },
        )
        exclusive(
            cred_file,
            dict(
                client_id=app["appId"],
                client_secret=cred["secretText"],
                expires=cred["endDateTime"],
            ),
        )


if __name__ == "__main__":
    main()
