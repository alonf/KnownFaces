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


def recovery_record(c, run_id, settings, record, prior):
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
    if (record["site"], record["subscription"], record["resourceGroup"]) != (
        c["siteName"],
        c["subscription"],
        c["resourceGroup"],
    ) or record["edgeState"] not in {"synthetic", "production"}:
        raise SystemExit("Invalid active rollback record")
    original = dict(
        settings,
        KF_EDGE_STATE=record["edgeState"],
        KF_PACKAGE_SHA=record["packageSha"],
        KF_GATEWAY_SHA=record["gatewaySha"],
        KF_PACKAGE_LOADER=record["loaderBase64"],
        KF_PACKAGE_URL=url._replace(
            path="/gateway/" + record["packageSha"] + ".zip"
        ).geturl(),
    )
    if digest(original) != blocked["previous_settings_sha"]:
        raise SystemExit(
            "Saved active gateway differs from the previously approved baseline"
        )
    return record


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
        rid = args.recover_from
        if not re.fullmatch("[0-9]+", rid):
            cli.error("Expected a prior run ID")
        with tempfile.TemporaryDirectory() as directory:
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
                    directory,
                ]
            )
            prior = json.loads((Path(directory) / "release.json").read_bytes())
        owner = github_api("users/" + c["reviewer"])["id"]
        reviews = github_api(f"repos/{c['repository']}/actions/runs/{rid}/approvals")
        if not any(
            r["state"] == "approved"
            and r["user"]["id"] == owner
            and r.get("comment") == "approve " + digest(prior)
            and any(e["name"] == "knownfaces-production" for e in r["environments"])
            for r in reviews
        ):
            cli.error("Could not verify the approval for the prior recovery record")
        local = (
            args.config.resolve().parent / ("release-" + rid) / "gateway-before.json"
        )
        record = recovery_record(
            c, rid, settings, json.loads(local.read_bytes()), prior
        )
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
