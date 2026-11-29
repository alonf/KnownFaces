"""Capture the known-good private package for operator-reviewed rollback. No writes to Azure."""

import argparse
import json
import os
from pathlib import Path
from scripts.bootstrap_infra import azure, config


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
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
