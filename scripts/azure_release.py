"""Preview by default. Azure output stays in memory. Print only the reviewed manifest."""

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import UUID

from scripts.package_gateway import package


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def release_parameters(state, site, location, package_sha, gateway_sha):
    """Canonical parameters for preview, protected apply and package publication."""
    params = dict(
        siteName=site,
        location=location,
        packageSha=package_sha,
        gatewaySha=gateway_sha,
        edgeState=state if state in {"production", "synthetic"} else "blocked",
    )
    if state in {"foundation", "blocked", "synthetic"}:
        params["attachRelay"] = state != "foundation"
    return params


def run(args):
    proc = subprocess.run(args, capture_output=True)
    if proc.returncode or proc.stderr.strip():
        raise SystemExit(
            f"{Path(args[0]).stem} reported an error or warning; review privately and generate a fresh plan"
        )
    return proc.stdout


def bicep():
    binary = shutil.which("bicep") or Path.home() / ".azure/bin" / (
        "bicep.exe" if os.name == "nt" else "bicep"
    )
    if "0.41.2 " not in run([binary, "--version"]).decode():
        raise SystemExit("Use Bicep 0.41.2 for reproducible review")
    return binary


def azure_cli():
    binary = shutil.which("az")
    if not binary:
        raise SystemExit("Install Azure CLI")
    if os.name == "nt":
        python = Path(binary).resolve().parent.parent / "python.exe"
        if not python.is_file():
            raise SystemExit(
                "Use the Microsoft Azure CLI installer or run the release on Linux"
            )
        return [str(python), "-IBm", "azure.cli"]
    return [binary]


TYPES = {
    "microsoft.web/serverfarms",
    "microsoft.web/sites",
    "microsoft.web/sites/config",
    "microsoft.web/sites/basicpublishingcredentialspolicies",
    "microsoft.web/sites/hybridconnectionnamespaces/relays",
    "microsoft.relay/namespaces",
    "microsoft.relay/namespaces/hybridconnections",
    "microsoft.storage/storageaccounts",
    "microsoft.storage/storageaccounts/blobservices/containers",
}
SAFE_FIELDS = {
    "publicNetworkAccess",
    "ipSecurityRestrictionsDefaultAction",
    "scmIpSecurityRestrictionsDefaultAction",
    "httpsOnly",
    "ftpsState",
    "requiresClientAuthorization",
    "allow",
    "appSettings",
    "rights",
    "port",
    "hostname",
    "sendKeyValue",
    "appCommandLine",
    "identity",
    "linuxFxVersion",
}


def activation_only(change, target="synthetic"):
    """Compare full provider snapshots. A pilot may open only the three activation switches."""
    before, after = (copy.deepcopy(change.get(key)) for key in ("before", "after"))
    for snapshot, network, access, state in (
        (before, "Disabled", "Deny", "blocked"),
        (after, "Enabled", "Allow", target),
    ):
        props = (snapshot or {}).get("properties", {})
        child = change["resourceId"].lower().endswith("/config/web")
        inline = "siteConfig" in props
        if not child and props.pop("publicNetworkAccess", None) != network:
            raise ValueError("Cannot verify predicted activation switches")
        if not child and not inline:
            continue
        config = props if child else props["siteConfig"]
        settings = config.get("appSettings") or []
        flags = [item for item in settings if item.get("name") == "KF_EDGE_STATE"]
        if (
            config.pop("ipSecurityRestrictionsDefaultAction", None) != access
            or config.get("scmIpSecurityRestrictionsDefaultAction") != "Deny"
            or len(flags) != 1
            or flags[0].get("value") != state
        ):
            raise ValueError("Cannot verify predicted activation switches")
        flags[0]["value"] = None
        settings.sort(key=lambda item: item["name"])
    if before != after:
        raise ValueError("Activation has unrelated changes")


def production_activation(
    change, settings_sha, target, *, production_site_id=None, reopening=False
):
    """Prove the final switch against the effective settings omitted from ARM's before image."""
    before, after = (copy.deepcopy(change[key]) for key in ("before", "after"))
    old, new = before["properties"], after["properties"]
    if change["resourceId"].lower().endswith("/config/web"):
        if (
            old.get("ipSecurityRestrictionsDefaultAction")
            != ("Allow" if reopening else "Deny")
            or new.get("ipSecurityRestrictionsDefaultAction") != "Allow"
        ):
            raise ValueError("Expected the reviewed web access switch")
        if any(
            cfg.get("scmIpSecurityRestrictionsDefaultAction") != "Deny"
            or cfg.get("httpLoggingEnabled") is not False
            or cfg.get("requestTracingEnabled") is True
            or cfg.get("detailedErrorLoggingEnabled") is True
            for cfg in (old, new)
        ):
            raise ValueError("Unexpected diagnostic or SCM settings")
        expected = {s["name"]: s["value"] for s in new.get("appSettings", [])}
        if (
            expected.get("KF_EDGE_STATE") != target
            or digest(
                expected if reopening else expected | {"KF_EDGE_STATE": "blocked"}
            )
            != settings_sha
        ):
            raise ValueError("Effective blocked settings disagree with activation")
        if (
            "appSettings" in old
            and digest({s["name"]: s["value"] for s in old["appSettings"]})
            != settings_sha
        ):
            raise ValueError("ARM and live settings disagree")
        for cfg in (old, new):
            rows = cfg.pop("appSettings", [])
            if reopening and (
                any(set(row) != {"name", "value"} for row in rows)
                or len({row["name"] for row in rows}) != len(rows)
            ):
                raise ValueError("Unexpected or duplicate app setting")
            cfg.pop("ipSecurityRestrictionsDefaultAction")
            # App Service synthesizes a final default rule when no custom rules exist.
            rules = cfg.pop("ipSecurityRestrictions", [])
            if reopening and (
                len(rules) > 1
                or any(
                    set(rule)
                    - {"ipAddress", "action", "priority", "name", "description"}
                    or rule.get("name", "Allow all") != "Allow all"
                    or rule.get("description", "Allow all access") != "Allow all access"
                    for rule in rules
                )
            ):
                raise ValueError("Unexpected custom ingress rule")
            if any(
                rule.get("ipAddress") != "Any"
                or rule.get("priority") != 2147483647
                or rule.get("action")
                not in ({"Allow"} if reopening else {"Allow", "Deny"})
                for rule in rules
            ):
                raise ValueError("Unexpected custom ingress rule")
    else:
        if (
            old.pop("publicNetworkAccess", None) != "Disabled"
            or new.pop("publicNetworkAccess", None) != "Enabled"
        ):
            raise ValueError("Expected the reviewed public access switch")
        # ARM may populate the parent's omitted .NET default on this Linux Node site.
        if (
            production_site_id == change["resourceId"].lower()
            and target == "production"
            and all(s.get("kind") == "app,linux" for s in (before, after))
            and all(
                p.get("reserved") is True
                and p.get("siteConfig", {}).get("linuxFxVersion") == "NODE|22-lts"
                for p in (old, new)
            )
            and "netFrameworkVersion" not in old["siteConfig"]
            and new["siteConfig"].get("netFrameworkVersion") == "v4.6"
        ):
            del new["siteConfig"]["netFrameworkVersion"]
        # Preserve the previously verified platform defaults.
        for key, default in (
            ("localMySqlEnabled", False),
            ("netFrameworkVersion", "v4.0"),
        ):
            if (
                key not in old.get("siteConfig", {})
                and new.get("siteConfig", {}).get(key) == default
            ):
                del new["siteConfig"][key]
    if before != after:
        raise ValueError("Activation has unrelated changes")


def review_generated_fields(change, kind, inputs):
    """Prove the three provider-masked inputs from the exact compiled release template.

    On existing resources a delta touching a concealed value or its parent is
    never reviewable. Leave that mask in place for the ordinary rejection below.
    """
    checked = copy.deepcopy(change)
    template = inputs.get("template", {})
    if not template or digest(template) != inputs["template_sha"]:
        return checked, []
    specs = {
        "microsoft.web/sites": (
            "identity",
            {"type": "SystemAssigned"},
            "system-assigned identity",
        ),
        "microsoft.relay/namespaces/hybridconnections": (
            "properties.userMetadata",
            '[[{"key":"endpoint","value":"knownfaces-mcp.invalid:8094"}]',
            "fixed TCP endpoint knownfaces-mcp.invalid:8094",
        ),
        "microsoft.web/sites/hybridconnectionnamespaces/relays": (
            "properties.sendKeyValue",
            "[if(parameters('attachRelay'), listKeys(resourceId('Microsoft.Relay/namespaces/hybridConnections/authorizationRules', "
            "format('kf-{0}', variables('suffix')), 'mcp', 'edge-send'), '2024-01-01').primaryKey, '')]",
            "ARM resolves the primary key of this release's mcp/edge-send rule",
        ),
    }
    if kind not in specs:
        return checked, []
    path, expected, description = specs[kind]
    candidates = [r for r in template["resources"] if r["type"].lower() == kind]
    if len(candidates) != 1:
        return checked, []

    def parent(obj):
        return obj.get("properties", {}) if "." in path else obj

    leaf = path.split(".")[-1]
    if parent(candidates[0]).get(leaf) != expected:
        return checked, []
    rid = change["resourceId"].lower()
    site_id = (
        inputs["group_id"]
        + "/providers/Microsoft.Web/sites/"
        + inputs["parameters"]["siteName"]
    ).lower()
    if leaf == "identity" and rid != site_id:
        return checked, []
    if leaf == "userMetadata" and not re.fullmatch(
        re.escape(inputs["group_id"].lower())
        + r"/providers/microsoft\.relay/namespaces/kf-[a-z0-9]+/hybridconnections/mcp",
        rid,
    ):
        return checked, []
    if leaf == "sendKeyValue":
        props = change.get("after", {}).get("properties", {})
        if (
            props.get("sendKeyName") != "edge-send"
            or props.get("hostname") != "knownfaces-mcp.invalid"
            or props.get("port") != 8094
        ):
            return checked, []
        relay = props.get("serviceBusNamespace", "")
        expected_id = f"{inputs['group_id']}/providers/Microsoft.Relay/namespaces/{relay}/hybridConnections/mcp"
        if (
            not re.fullmatch(r"kf-[a-z0-9]+", relay)
            or props.get("relayArmUri", "").lower() != expected_id.lower()
            or rid
            != site_id + "/hybridconnectionnamespaces/" + relay.lower() + "/relays/mcp"
        ):
            return checked, []
    if change["changeType"] == "NoChange" and change.get("delta"):
        return checked, []
    if change["changeType"] == "Modify":
        for delta in change.get("delta", []):
            field = delta.get("path", "")
            if (
                not field
                or field == path
                or path.startswith(field + ".")
                or field.startswith(path + ".")
            ):
                return checked, []
        if parent(change.get("before") or {}).get(leaf) != parent(
            change.get("after") or {}
        ).get(leaf):
            return checked, []
    proofs = []
    for side in ("before", "after"):
        props = parent(checked.get(side) or {})
        value = props.get(leaf)
        if isinstance(value, str) and re.fullmatch(r"\*{4,}", value):
            props[leaf] = description
            proofs = [description]
    return checked, proofs


def require_closed_site(kind, change, inputs):
    if (
        not inputs.get("template")
        or inputs["state"] in {"synthetic", "production", "rollback"}
        or change["changeType"] == "NoChange"
    ):
        return
    props = change["after"].get("properties", {})
    if kind == "microsoft.web/sites":
        if (
            props.get("publicNetworkAccess") != "Disabled"
            or props.get("httpsOnly") is not True
        ):
            raise ValueError("Unverified public access on blocked site")
    elif kind == "microsoft.web/sites/config":
        settings = {s["name"]: s["value"] for s in props.get("appSettings", [])}
        if (
            props.get("ipSecurityRestrictionsDefaultAction") != "Deny"
            or props.get("scmIpSecurityRestrictionsDefaultAction") != "Deny"
            or props.get("ftpsState") != "Disabled"
            or props.get("httpLoggingEnabled") is not False
            or settings.get("KF_EDGE_STATE") != "blocked"
            or settings.get("KF_GATEWAY_SHA") != inputs["parameters"]["gatewaySha"]
        ):
            raise ValueError("Unverified blocked gateway configuration")


def inspect_plan(raw, inputs):
    contents = raw.get("properties", raw)
    changes = contents.get("changes")
    if (
        raw.get("status") != "Succeeded"
        or raw.get("error")
        or contents.get("error")
        or raw.get("diagnostics")
        or contents.get("diagnostics")
        or not isinstance(changes, list)
        or not changes
    ):
        raise ValueError("Incomplete what-if or provider diagnostics")
    prefix = inputs["group_id"].lower() + "/providers/"
    active_settings = {}
    reviewed = []
    for change in changes:
        rid = change["resourceId"].lower()
        parts = rid.removeprefix(prefix).split("/")
        kind = "/".join([parts[0], *parts[1::2]])
        effect = change["changeType"]
        # This upgrade only owns the site and its web config. ARM returns equal
        # before/after snapshots for the three existing infrastructure parents.
        if inputs["state"] in {
            "production",
            "production-blocked",
            "rollback-blocked",
            "rollback",
        }:
            site_id = (
                prefix
                + "microsoft.web/sites/"
                + inputs["parameters"]["siteName"].lower()
            )
            if (
                effect == "Ignore"
                and rid.startswith(prefix)
                and not change.get("delta")
                and change.get("before") == change.get("after")
                and not change.get("diagnostics")
                and not change.get("unsupportedReason")
                and (
                    re.fullmatch(
                        r"microsoft\.relay/namespaces/kf-[a-z0-9]{13}",
                        rid.removeprefix(prefix),
                    )
                    or re.fullmatch(
                        r"microsoft\.storage/storageaccounts/kf[a-z0-9]{13}",
                        rid.removeprefix(prefix),
                    )
                    or rid
                    == prefix
                    + "microsoft.web/serverfarms/"
                    + inputs["parameters"]["siteName"].lower()
                    + "-plan"
                )
            ):
                continue
            if rid not in {site_id, site_id + "/config/web"} or effect not in {
                "Modify",
                "NoChange",
            }:
                raise ValueError(
                    "Production review release must update only the existing site and web config"
                )
        if (
            rid.startswith(prefix)
            and effect == "Ignore"
            and not change.get("delta")
            and not change.get("after")
            and not change.get("diagnostics")
            and not change.get("unsupportedReason")
            and (
                re.fullmatch(
                    r"microsoft\.authorization/(roleassignments|roledefinitions)/[a-f0-9-]{36}",
                    rid.rsplit("/providers/", 1)[-1],
                )
                or re.fullmatch(
                    r"microsoft\.relay/namespaces/kf-[a-z0-9]{13}/hybridconnections/mcp/authorizationrules/(edge-send|home-listen)",
                    rid.removeprefix(prefix),
                )
            )
        ):
            # Scoped RBAC and Relay authorization rules belong to the access administrator.
            continue
        if (
            not rid.startswith(prefix)
            or len(parts) % 2 != 1
            or kind not in TYPES
            or effect not in {"Create", "Modify", "NoChange"}
            or change.get("unsupportedReason")
            or change.get("diagnostics")
        ):
            raise ValueError("Unexpected resource, scope or change type")
        if (
            inputs["state"] in {"synthetic", "production", "rollback"}
            and effect != "NoChange"
            and (
                effect != "Modify"
                or kind not in {"microsoft.web/sites", "microsoft.web/sites/config"}
            )
        ):
            raise ValueError(
                "Pilot activation must only modify the already provisioned site"
            )
        if effect in {"Create", "Modify"} and not isinstance(change.get("after"), dict):
            raise ValueError("Missing full predicted resource")
        require_closed_site(kind, change, inputs)
        unchanged_recovery_web = False
        if inputs.get("reopen_settings_sha"):
            allowed_paths = (
                {
                    "properties.publicNetworkAccess",
                    "properties.siteConfig.netFrameworkVersion",
                    "properties.siteConfig.localMySqlEnabled",
                }
                if rid == site_id
                else {"properties.appSettings", "properties.ipSecurityRestrictions"}
            )
            if any(
                field.get("path") not in allowed_paths
                for field in change.get("delta") or []
            ):
                raise ValueError("Unexpected property delta in reclosed site recovery")
            if effect == "NoChange" and (
                change.get("delta") or change.get("before") != change.get("after")
            ):
                raise ValueError("Inconsistent unchanged resource in recovery what-if")
            unchanged_recovery_web = (
                effect == "NoChange" and rid == site_id + "/config/web"
            )
            if unchanged_recovery_web:
                props = (change.get("after") or {}).get("properties") or {}
                if not all(
                    isinstance(props.get(k), list)
                    for k in ("appSettings", "ipSecurityRestrictions")
                ):
                    raise ValueError(
                        "Incomplete unchanged web configuration in recovery what-if"
                    )
        if inputs["state"] in {"synthetic", "production", "rollback"} and (
            effect == "Modify" or unchanged_recovery_web
        ):
            if inputs["state"] == "synthetic":
                activation_only(change)
            else:
                production_activation(
                    change,
                    inputs.get("settings_sha"),
                    inputs["parameters"]["edgeState"]
                    if inputs["state"] == "rollback"
                    else "production",
                    production_site_id=site_id
                    if inputs["state"] == "production"
                    and inputs.get("production_site_id") == site_id
                    else None,
                    reopening=bool(inputs.get("reopen_settings_sha")),
                )
                if inputs["state"] == "production" and rid == site_id + "/config/web":
                    settings = change["after"]["properties"]["appSettings"]
                    active_settings["active_settings_sha"] = digest(
                        {item["name"]: item["value"] for item in settings}
                    )
        inspected, proofs = review_generated_fields(change, kind, inputs)
        if re.search(
            r"\[\s*[a-z][\w.]*\s*\(|\*{4,}|<redacted>", json.dumps(inspected), re.I
        ):
            raise ValueError(
                "Unresolved ARM expression; a reliable preview is required"
            )
        fields = []
        for field in change.get("delta") or []:
            if field.get("propertyChangeType") not in {
                "Create",
                "Modify",
                "Delete",
                "Array",
            }:
                raise ValueError("Unsupported property change")
            path = field.get("path", "")
            prop = next(
                (p for p in reversed(path.split(".")) if p in SAFE_FIELDS), None
            )
            fields.append(prop or ("field-" + digest(path)[:12]))
        if effect == "Modify" and not fields:
            raise ValueError("Missing property delta")
        reviewed.append(
            {
                "type": kind,
                "resource_id_sha": digest(rid),
                "effect": effect,
                "fields": sorted(fields),
                **({"verified_template_inputs": proofs} if proofs else {}),
            }
        )
    changed_types = {item["type"] for item in reviewed if item["effect"] == "Modify"}
    if inputs.get("reopen_settings_sha"):
        if (
            inputs["state"] != "production"
            or inputs.get("production_site_id") != site_id
            or inputs["settings_sha"] != inputs["reopen_settings_sha"]
            or active_settings.get("active_settings_sha") != inputs["settings_sha"]
            or changed_types
            not in (
                {"microsoft.web/sites"},
                {"microsoft.web/sites", "microsoft.web/sites/config"},
            )
            or sorted(c["resource_id_sha"] for c in reviewed)
            != sorted(map(digest, [site_id, site_id + "/config/web"]))
        ):
            raise ValueError(
                "Recovery requires the pinned site, web config and reviewed active settings"
            )
        active_settings["public_access_only"] = True
    elif inputs["state"] in {
        "synthetic",
        "production",
        "rollback",
    } and changed_types != (
        {"microsoft.web/sites", "microsoft.web/sites/config"}
        if inputs.get("template")
        else {"microsoft.web/sites"}
    ):
        raise ValueError("Expected exactly one reviewed site activation")
    if not reviewed:
        raise ValueError("No KnownFaces resource predictions")
    ordered = sorted(changes, key=lambda item: item["resourceId"].lower())
    return {
        "commit": inputs["commit"],
        "state": inputs["state"],
        "template_sha": inputs["template_sha"],
        "target_sha": digest([inputs["group_id"], inputs["parameters"]]),
        "package_sha": inputs["parameters"]["packageSha"],
        "gateway_sha": inputs["parameters"]["gatewaySha"],
        "changes": sorted(reviewed, key=lambda item: item["resource_id_sha"]),
        "plan_sha": digest(ordered),
        **active_settings,
    }


def require_review(manifest, original, seal):
    if manifest != original or digest(manifest) != seal:
        raise SystemExit(
            "Commit, target, parameters or plan changed; obtain a new review"
        )


def publication_ingress(azure, site_id):
    site = arm_properties(azure, site_id)
    web = arm_properties(azure, site_id + "/config/web")
    values = (
        site.get("publicNetworkAccess"),
        web.get("ipSecurityRestrictionsDefaultAction"),
        web.get("scmIpSecurityRestrictionsDefaultAction"),
    )
    if values[0] not in ("Enabled", "Disabled") or any(
        v not in ("Allow", "Deny") for v in values[1:]
    ):
        raise SystemExit("Could not verify App Service ingress properties")
    return values


def reopen_public_access(azure, site_id):
    if publication_ingress(azure, site_id) != ("Disabled", "Allow", "Deny"):
        raise SystemExit("Recovery ingress changed after what-if")
    azure(
        "rest",
        "--method",
        "patch",
        "--url",
        "https://management.azure.com" + site_id + "?api-version=2024-11-01",
        "--body",
        json.dumps({"properties": {"publicNetworkAccess": "Enabled"}}),
        "-o",
        "none",
    )


def blocked_package_account(azure, group, site_id):
    if publication_ingress(azure, site_id) != ("Disabled", "Deny", "Deny"):
        raise SystemExit("Operation requires a verified blocked site")
    return package_account(azure, group)


def package_account(azure, group):
    accounts = json.loads(
        azure(
            "storage",
            "account",
            "list",
            "-g",
            group,
            "--query",
            "[].name",
            "-o",
            "json",
        )
    )
    if len(accounts) != 1:
        raise SystemExit("Expected one release storage account in the dedicated group")
    return accounts[0]


def verify_relay(azure, group, site, subscription):
    """Verify deployed routing and authorization metadata without retrieving either key."""
    identity = json.loads(
        azure(
            "rest",
            "--method",
            "get",
            "--url",
            f"https://management.azure.com/subscriptions/{subscription}/resourceGroups/{group}/providers/Microsoft.Web/sites/{site}?api-version=2024-11-01",
            "--query",
            "identity",
            "-o",
            "json",
        )
    )
    if identity.get("type") != "SystemAssigned" or not identity.get("principalId"):
        raise SystemExit("Unexpected gateway identity")
    names = json.loads(
        azure(
            "relay",
            "namespace",
            "list",
            "-g",
            group,
            "--query",
            "[].name",
            "-o",
            "json",
        )
    )
    if len(names) != 1:
        raise SystemExit("Expected one dedicated Relay namespace")
    ns = names[0]
    entity = json.loads(
        azure(
            "relay",
            "hyco",
            "show",
            "-g",
            group,
            "--namespace-name",
            ns,
            "-n",
            "mcp",
            "-o",
            "json",
        )
    )
    if entity.get("requiresClientAuthorization") is not True or json.loads(
        entity["userMetadata"]
    ) != [{"key": "endpoint", "value": "knownfaces-mcp.invalid:8094"}]:
        raise SystemExit("Unexpected Hybrid Connection target or authorization")
    for name, rights in (("edge-send", ["Send"]), ("home-listen", ["Listen"])):
        rule = json.loads(
            azure(
                "relay",
                "hyco",
                "authorization-rule",
                "show",
                "-g",
                group,
                "--namespace-name",
                ns,
                "--hybrid-connection-name",
                "mcp",
                "-n",
                name,
                "--query",
                "rights",
                "-o",
                "json",
            )
        )
        if rule != rights:
            raise SystemExit("Unexpected entity policy rights")
    uri = (
        f"https://management.azure.com/subscriptions/{subscription}/resourceGroups/{group}"
        f"/providers/Microsoft.Web/sites/{site}/hybridConnectionNamespaces/{ns}/relays/mcp?api-version=2024-11-01"
    )
    binding = json.loads(
        azure(
            "rest",
            "--method",
            "get",
            "--url",
            uri,
            "--query",
            "properties.[hostname,port,sendKeyName,relayArmUri]",
            "-o",
            "json",
        )
    )
    if (
        binding[:3] != ["knownfaces-mcp.invalid", 8094, "edge-send"]
        or binding[3].lower() != entity["id"].lower()
    ):
        raise SystemExit("Unexpected gateway binding")


def arm_properties(azure, resource):
    url = "https://management.azure.com" + resource + "?api-version=2024-11-01"
    return json.loads(azure("rest", "--method", "get", "--url", url, "-o", "json"))[
        "properties"
    ]


def public_site_check(azure, site_id):
    """The two GETs require only Microsoft.Web/sites/read and sites/config/read."""
    site = arm_properties(azure, site_id)
    web = arm_properties(azure, site_id + "/config/web")
    if not site.get("lastModifiedTimeUtc") or any(
        web.get(k) is not False
        for k in (
            "httpLoggingEnabled",
            "requestTracingEnabled",
            "detailedErrorLoggingEnabled",
        )
    ):
        raise SystemExit("Missing site revision or unsafe logging configuration")
    return site["lastModifiedTimeUtc"]


def operator_site_check(azure, site_id, group, site):
    """Privileged reads stay in the operator session. Return only a settings digest."""
    logs = arm_properties(azure, site_id + "/config/logs")
    if (
        not logs.get("httpLogs")
        or any(item.get("enabled") is not False for item in logs["httpLogs"].values())
        or any(
            logs.get(k, {}).get("enabled") is not False
            for k in ("detailedErrorMessages", "failedRequestsTracing")
        )
    ):
        raise SystemExit("Cannot verify HTTP logging and tracing are disabled")
    diagnostics = json.loads(
        azure(
            "monitor",
            "diagnostic-settings",
            "list",
            "--resource",
            site_id,
            "-o",
            "json",
        )
    )
    if isinstance(diagnostics, dict):
        if diagnostics.get("nextLink"):
            raise SystemExit("Incomplete diagnostic export list")
        diagnostics = diagnostics["value"]
    if any(
        log.get("enabled") is not False
        for export in diagnostics
        for log in export["logs"]
    ):
        raise SystemExit("Review site diagnostic exports before production release")
    rows = json.loads(
        azure(
            "webapp",
            "config",
            "appsettings",
            "list",
            "-g",
            group,
            "-n",
            site,
            "-o",
            "json",
        )
    )
    settings = {r["name"]: r["value"] for r in rows}
    if len(rows) != 6 or set(settings) != {
        "KF_PACKAGE_LOADER",
        "KF_EDGE_STATE",
        "KF_GATEWAY_SHA",
        "KF_PACKAGE_URL",
        "KF_PACKAGE_SHA",
        "WEBSITES_ENABLE_APP_SERVICE_STORAGE",
    }:
        raise SystemExit("Unexpected effective site settings")
    return digest(settings)


def checked_settings(binding, evidence):
    try:
        check = json.loads(evidence)
        if (
            check["binding"] == binding
            and re.fullmatch("[a-f0-9]{64}", check["settings_sha"])
            and 0 <= time.time() - check["checked"] <= 1800
        ):
            return check["settings_sha"]
    except (KeyError, ValueError, TypeError):
        pass
    raise SystemExit(
        "Fresh operator check required for this commit, target and live site revision"
    )


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument(
        "operation",
        choices=[
            "preview",
            "operator-check",
            "preflight",
            "provision-foundation",
            "provision-blocked",
            "activate-synthetic",
            "block-production",
            "activate-production",
            "block-rollback",
            "activate-rollback",
        ],
    )
    cli.add_argument(
        "--target",
        choices=[
            "foundation",
            "blocked",
            "synthetic",
            "production-blocked",
            "production",
            "rollback-blocked",
            "rollback",
        ],
        default="blocked",
    )
    cli.add_argument(
        "--baseline",
        type=Path,
        help="Operator-only saved gateway hashes and loader for rollback",
    )
    cli.add_argument(
        "--validate-write-access",
        action="store_true",
        help="Ask ARM to validate deployment permissions without deployment",
    )
    cli.add_argument("--record", type=Path)
    cli.add_argument(
        "--reopen-settings-sha",
        help="Reopen only publicNetworkAccess after verified emergency closure",
    )
    cli.add_argument(
        "--installed-release",
        help="Activate the immutable package of a previously installed revision",
    )
    cli.add_argument(
        "--installed-manifest", type=Path, help="Previously verified publication record"
    )
    cli.add_argument("--approved", type=Path)
    cli.add_argument("--digest")
    args = cli.parse_args()
    if args.validate_write_access and args.operation != "preflight":
        cli.error("Write-access validation is for the post-approval apply preflight")
    applying = args.operation not in {"preview", "operator-check", "preflight"}
    if args.operation == "preflight" and args.target != "production-blocked":
        cli.error("Read-only identity preflight checks the production-blocked target")
    if applying and not (
        args.approved and args.digest and re.fullmatch("[0-9a-f]{64}", args.digest)
    ):
        cli.error(
            "A protected apply requires the independent review record and approved digest"
        )
    sub = str(UUID(os.environ["AZURE_SUBSCRIPTION_ID"]))
    group, site, location = (
        os.environ[k] for k in ("KF_GROUP", "KF_SITE", "KF_LOCATION")
    )
    if not (
        re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", group)
        and re.fullmatch(r"[a-z][a-z0-9-]{1,48}[a-z0-9]", site)
        and re.fullmatch(r"[a-z0-9]+", location)
    ):
        cli.error("Invalid target parameters")
    state = (
        args.target
        if not applying
        else {
            "activate-synthetic": "synthetic",
            "activate-production": "production",
            "block-production": "production-blocked",
            "block-rollback": "rollback-blocked",
            "activate-rollback": "rollback",
            "provision-blocked": "blocked",
            "provision-foundation": "foundation",
        }[args.operation]
    )
    commit = run(["git", "rev-parse", "HEAD"]).decode().strip()
    if args.reopen_settings_sha and (
        not args.installed_release
        or args.operation not in {"preview", "activate-production"}
        or not re.fullmatch("[0-9a-f]{64}", args.reopen_settings_sha)
    ):
        cli.error(
            "Recovery requires a verified production settings digest and installed release"
        )
    run(["git", "diff", "--quiet", "HEAD", "--", "."])
    if args.installed_release:
        if (
            state != "production"
            or args.operation
            not in {"operator-check", "preview", "activate-production"}
            or not re.fullmatch("[0-9a-f]{40}", args.installed_release)
        ):
            cli.error(
                "Installed release selection is restricted to production activation"
            )
        run(["git", "merge-base", "--is-ancestor", args.installed_release, commit])
        run(
            [
                "git",
                "diff",
                "--quiet",
                args.installed_release,
                commit,
                "--",
                "gateway",
                "infra/review-edge.bicep",
            ]
        )
        commit = args.installed_release
    az = azure_cli()

    def azure(*command):
        return run([*az, *command, "--subscription", sub, "--only-show-errors"])

    production_release = state in {
        "production",
        "production-blocked",
        "rollback",
        "rollback-blocked",
    }
    if args.operation == "operator-check" and not production_release:
        cli.error("Select the production or rollback target for the operator check")
    if production_release:
        site_id = f"/subscriptions/{sub}/resourceGroups/{group}/providers/Microsoft.Web/sites/{site}"
        revision = public_site_check(azure, site_id)
        binding = digest([commit, state, site_id.lower(), revision])
        if args.operation == "operator-check":
            settings_sha = operator_site_check(azure, site_id, group, site)
            if public_site_check(azure, site_id) != revision:
                raise SystemExit("Site changed during operator inspection")
            print(
                json.dumps(
                    {
                        "binding": binding,
                        "settings_sha": settings_sha,
                        "checked": int(time.time()),
                    }
                )
            )
            return
        if args.operation != "preflight":
            settings_sha = checked_settings(
                binding, os.environ.get("KF_OPERATOR_CHECK", "")
            )
    if args.installed_manifest:
        if not args.installed_release or not args.reopen_settings_sha:
            cli.error("Installed manifests are restricted to activation-only recovery")
        ref = json.loads(args.installed_manifest.read_bytes())["blocked"]
        package_sha, code_sha = ref["package_sha"], ref["gateway_sha"]
        if (
            ref["commit"] != commit
            or ref["state"] != "production-blocked"
            or not all(re.fullmatch("[0-9a-f]{64}", v) for v in (package_sha, code_sha))
        ):
            cli.error("Invalid installed publication record")
    else:
        _, package_sha, code_sha = (
            package(commit) if args.installed_release else package()
        )
    rollback = state in {"rollback", "rollback-blocked"}
    if bool(args.baseline) != rollback:
        cli.error(
            "Rollback requires its independently reviewed baseline and only rollback accepts one"
        )
    if rollback:
        baseline = json.loads(args.baseline.read_bytes())
        previous_mode = baseline.pop("edgeState", "synthetic")
        if (
            previous_mode not in {"synthetic", "production"}
            or set(baseline)
            != {
                "site",
                "subscription",
                "resourceGroup",
                "packageSha",
                "gatewaySha",
                "loaderBase64",
            }
            or (
                baseline["site"] != site
                or baseline["subscription"] != sub
                or baseline["resourceGroup"] != group
                or not all(
                    re.fullmatch("[a-f0-9]{64}", baseline[k])
                    for k in ("packageSha", "gatewaySha")
                )
            )
        ):
            cli.error("Rollback baseline mismatch")
        package_sha, code_sha = baseline["packageSha"], baseline["gatewaySha"]
    with tempfile.TemporaryDirectory() as temp:
        template = Path(temp) / "template.json"
        run(
            [
                bicep(),
                "build",
                "infra/review-edge.bicep" if production_release else "infra/main.bicep",
                "--outfile",
                str(template),
            ]
        )
        params = release_parameters(state, site, location, package_sha, code_sha)
        if rollback:
            params.update(
                loaderBase64=baseline["loaderBase64"],
                edgeState=previous_mode if state == "rollback" else "blocked",
            )
        inputs = {
            "commit": commit,
            "group_id": f"/subscriptions/{sub}/resourceGroups/{group}",
            "state": state,
            "parameters": params,
            "template_sha": digest(json.loads(template.read_bytes())),
            "template": json.loads(template.read_bytes()),
        }
        if production_release and args.operation != "preflight":
            inputs["settings_sha"] = settings_sha
            pins = json.loads(os.environ.get("KF_PUBLISH_TARGETS") or "{}")
            inputs["production_site_id"] = pins.get("production", "").lower()
            if args.reopen_settings_sha:
                if (
                    site_id.lower() != inputs["production_site_id"]
                    or settings_sha != args.reopen_settings_sha
                    or publication_ingress(azure, site_id)
                    != ("Disabled", "Allow", "Deny")
                ):
                    raise SystemExit(
                        "Expected the pinned, reclosed production site and exact active settings"
                    )
                inputs["reopen_settings_sha"] = args.reopen_settings_sha
        deployment = [
            "-g",
            group,
            "--template-file",
            str(template),
            "--mode",
            "Incremental",
            "--parameters",
            *[
                f"{k}={str(v).lower() if isinstance(v, bool) else v}"
                for k, v in params.items()
            ],
        ]
        if applying and state in {"synthetic", "production", "rollback"}:
            account = (
                package_account(azure, group)
                if args.reopen_settings_sha
                else blocked_package_account(
                    azure,
                    group,
                    inputs["group_id"] + "/providers/Microsoft.Web/sites/" + site,
                )
            )
            verify_relay(azure, group, site, sub)
            blob = Path(temp) / "verified.zip"
            azure(
                "storage",
                "blob",
                "download",
                "--auth-mode",
                "login",
                "--account-name",
                account,
                "-c",
                "gateway",
                "-n",
                package_sha + ".zip",
                "-f",
                str(blob),
                "--no-progress",
                "-o",
                "none",
            )
            if hashlib.sha256(blob.read_bytes()).hexdigest() != package_sha:
                raise SystemExit("Published package differs from reviewed bytes")
        raw = json.loads(
            azure(
                "deployment",
                "group",
                "what-if",
                *deployment,
                "--validation-level",
                "Provider" if args.validate_write_access else "ProviderNoRbac",
                "--result-format",
                "FullResourcePayloads",
                "--no-pretty-print",
                "-o",
                "json",
            )
        )
        manifest = inspect_plan(raw, inputs)
        if production_release:
            if args.operation == "preflight":
                account = json.loads(azure("account", "show", "-o", "json"))["user"]
                if account["type"] != "servicePrincipal" or UUID(
                    account["name"]
                ) != UUID(os.environ["EXPECTED_CLIENT"]):
                    raise SystemExit("Preflight must use its configured OIDC identity")
                manifest["preflight_identity_sha"] = digest(str(UUID(account["name"])))
                manifest["preflight_only"] = True
            else:
                manifest["previous_settings_sha"] = inputs["settings_sha"]
            manifest["site_revision_binding"] = binding
        seal = digest(manifest)
        if applying:
            original = json.loads(args.approved.read_bytes())
            require_review(manifest, original, args.digest)
            if production_release:
                if public_site_check(azure, site_id) != revision:
                    raise SystemExit("Site changed after what-if")
                checked_settings(binding, os.environ["KF_OPERATOR_CHECK"])
            if args.reopen_settings_sha:
                reopen_public_access(azure, site_id)
                print("Applied reviewed publicNetworkAccess switch")
                return
            azure(
                "deployment",
                "group",
                "create",
                *deployment,
                "--name",
                "kf-" + commit[:12] + "-" + state,
                "-o",
                "none",
            )
            print("Reviewed deployment completed")
        else:
            public = json.dumps(manifest, indent=2)
            if args.record:
                args.record.write_text(public, encoding="utf-8")
            print(public)
            if args.operation == "preflight":
                print("Preflight digest (not the release approval digest)", seal)
            else:
                print("Approval digest", seal)


if __name__ == "__main__":
    main()
