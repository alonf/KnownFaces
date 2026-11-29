"""Capture the known-good private package for operator-reviewed rollback. No writes to Azure."""

import argparse
import json
import os
import re
import tempfile
from urllib.parse import urlsplit
from pathlib import Path
from scripts.azure_release import digest
from scripts.bootstrap_infra import azure, config, command
from scripts.release_identity_gate import github_api


def verify_blocked(c, run_id, settings, prior):
    target = f"/subscriptions/{c['subscription']}/resourceGroups/{c['resourceGroup']}/providers/Microsoft.Web/sites/{c['siteName']}".lower()
    if (
        prior["run"] != run_id
        or prior["target"] != target
        or prior["blocked"]["state"] != "production-blocked"
    ):
        raise SystemExit("Prior release targeted another site or stage")
    url = urlsplit(settings["KF_PACKAGE_URL"])
    blocked = prior["blocked"]
    if (
        settings["KF_EDGE_STATE"] != "blocked"
        or settings["KF_PACKAGE_SHA"] != blocked["package_sha"]
        or settings["KF_GATEWAY_SHA"] != blocked["gateway_sha"]
        or url.scheme != "https"
        or not re.fullmatch(r"kf[a-z0-9]{13}\.blob\.core\.windows\.net", url.netloc)
        or url.path != "/gateway/" + blocked["package_sha"] + ".zip"
        or url.query
        or url.fragment
    ):
        raise SystemExit("Live blocked site differs from prior release")


def with_package(settings, mode, package, gateway, loader):
    url = urlsplit(settings["KF_PACKAGE_URL"])
    return dict(
        settings,
        KF_EDGE_STATE=mode,
        KF_PACKAGE_SHA=package,
        KF_GATEWAY_SHA=gateway,
        KF_PACKAGE_LOADER=loader,
        KF_PACKAGE_URL=url._replace(path="/gateway/" + package + ".zip").geturl(),
    )


def recovery_record(c, run_id, settings, record, prior):
    verify_blocked(c, run_id, settings, prior)
    if (record["site"], record["subscription"], record["resourceGroup"]) != (
        c["siteName"],
        c["subscription"],
        c["resourceGroup"],
    ) or record["edgeState"] not in {"synthetic", "production"}:
        raise SystemExit("Invalid active rollback record")
    original = with_package(
        settings,
        record["edgeState"],
        record["packageSha"],
        record["gatewaySha"],
        record["loaderBase64"],
    )
    if digest(original) != prior["blocked"]["previous_settings_sha"]:
        raise SystemExit(
            "Saved active gateway differs from the previously approved baseline"
        )
    return record


def approved_bundle(c, rid, directory):
    if not re.fullmatch("[0-9]+", rid):
        raise SystemExit("Expected a prior run ID")
    saved = directory / ("release-" + rid) / "release.json"
    if saved.is_file():
        prior = json.loads(saved.read_bytes())
    else:
        with tempfile.TemporaryDirectory() as download:
            command(
                [
                    "gh",
                    "run",
                    "download",
                    rid,
                    "--repo",
                    c["repository"],
                    "-n",
                    "reviewed-release",
                    "-D",
                    download,
                ]
            )
            prior = json.loads((Path(download) / "release.json").read_bytes())
    owner = github_api("users/" + c["reviewer"])["id"]
    reviews = github_api(f"repos/{c['repository']}/actions/runs/{rid}/approvals")
    if not any(
        r["state"] == "approved"
        and r["user"]["id"] == owner
        and r.get("comment") == "approve " + digest(prior)
        and any(e["name"] == "knownfaces-production" for e in r["environments"])
        for r in reviews
    ):
        raise SystemExit("Could not verify the approval for the prior recovery record")
    if not saved.exists():
        with saved.open("x", encoding="utf8") as handle:
            json.dump(prior, handle)
    return prior


def recover_chain(c, rid, settings, directory, fetch):
    seen = set()
    prior = None
    while True:
        if not isinstance(rid, str) or not re.fullmatch("[0-9]+", rid) or rid in seen:
            raise SystemExit("Invalid gateway recovery history")
        seen.add(rid)
        if prior is None:
            prior = fetch(c, rid, directory)
        verify_blocked(c, rid, settings, prior)
        folder = directory / ("release-" + rid)
        provenance = folder / "gateway-recovery.json"
        if not provenance.exists():
            record = json.loads((folder / "gateway-before.json").read_bytes())
            return recovery_record(c, rid, settings, record, prior)
        link = json.loads(provenance.read_bytes())
        rid = link["run"]
        if not isinstance(rid, str) or not re.fullmatch("[0-9]+", rid) or rid in seen:
            raise SystemExit("Invalid gateway recovery history")
        predecessor = fetch(c, rid, directory)
        previous = predecessor["blocked"]
        settings = with_package(
            settings,
            "blocked",
            previous["package_sha"],
            previous["gateway_sha"],
            link["loader"],
        )
        if digest(settings) != prior["blocked"]["previous_settings_sha"]:
            raise SystemExit(
                "Gateway recovery history does not match the approved settings"
            )
        prior = predecessor


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--recover-from", help="Prior approved run that blocked this site")
    args = cli.parse_args()
    if args.output.resolve().is_relative_to(Path.cwd().resolve()):
        cli.error("Use a private location outside the checkout")
    c = config(args.config)
    settings = {
        s["name"]: s["value"]
        for s in azure(
            "webapp",
            "config",
            "appsettings",
            "list",
            "--subscription",
            c["subscription"],
            "-g",
            c["resourceGroup"],
            "-n",
            c["siteName"],
        )
    }
    if args.recover_from:
        directory = args.config.resolve().parent
        record = recover_chain(
            c, args.recover_from, settings, directory, approved_bundle
        )
        # Keep the rollback file compatible with the existing rollback command.
        # A later recovery can reconstruct this exact pre-block state without saving all settings.
        provenance = dict(run=args.recover_from, loader=settings["KF_PACKAGE_LOADER"])
        with args.output.with_name("gateway-recovery.json").open(
            "x", encoding="utf8"
        ) as handle:
            json.dump(provenance, handle)
    else:
        if settings.get("KF_EDGE_STATE") not in {"synthetic", "production"}:
            cli.error("Capture the active gateway baseline before blocking ingress")
        record = dict(
            site=c["siteName"],
            subscription=c["subscription"],
            resourceGroup=c["resourceGroup"],
            packageSha=settings["KF_PACKAGE_SHA"],
            gatewaySha=settings["KF_GATEWAY_SHA"],
            edgeState=settings["KF_EDGE_STATE"],
            loaderBase64=settings["KF_PACKAGE_LOADER"],
        )
    with os.fdopen(
        os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as f:
        json.dump(record, f)
    print("Saved the current gateway rollback inputs privately")


if __name__ == "__main__":
    main()
