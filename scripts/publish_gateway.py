"""Operator-only, create-only publication during the approved blocked maintenance window."""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from uuid import UUID

from scripts.azure_release import (
    azure_cli,
    blocked_package_account,
    digest,
    release_parameters,
    run,
    publication_ingress,
)
from scripts.package_gateway import package
from scripts.release_identity_gate import check, github_api


def publish(manifest, approved, azure, group, site_id, directory):
    payload, sha, code_sha = package()
    if (
        digest(manifest) != approved
        or manifest["state"] not in {"blocked", "production-blocked"}
        or manifest["package_sha"] != sha
        or manifest["gateway_sha"] != code_sha
    ):
        raise SystemExit("Package or reviewed blocked manifest mismatch")
    account = blocked_package_account(azure, group, site_id)
    blob = [
        "--auth-mode",
        "login",
        "--account-name",
        account,
        "-c",
        "gateway",
        "-n",
        sha + ".zip",
    ]
    file = directory / "reviewed.zip"
    file.write_bytes(payload)
    try:
        exists = json.loads(
            azure("storage", "blob", "exists", *blob, "--query", "exists", "-o", "json")
        )
        if exists is False:
            azure(
                "storage",
                "blob",
                "upload",
                *blob,
                "-f",
                str(file),
                "--if-none-match",
                "*",
                "--overwrite",
                "false",
                "--no-progress",
                "-o",
                "none",
            )
        elif exists is not True:
            raise SystemExit("Could not verify package existence")
        check = directory / "download.zip"
        azure(
            "storage",
            "blob",
            "download",
            *blob,
            "-f",
            str(check),
            "--no-progress",
            "-o",
            "none",
        )
        if hashlib.sha256(check.read_bytes()).hexdigest() != sha:
            raise SystemExit("Published blob differs from reviewed bytes")
    finally:
        blocked_package_account(azure, group, site_id)
    print("Verified gateway ZIP and blocked site settings")


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--check-ingress-read", action="store_true")
    cli.add_argument("--approved", type=Path)
    cli.add_argument("--digest")
    args = cli.parse_args()
    sub = str(UUID(os.environ["AZURE_SUBSCRIPTION_ID"]))
    group = os.environ["KF_GROUP"]
    site = os.environ["KF_SITE"]
    site_id = f"/subscriptions/{sub}/resourceGroups/{group}/providers/Microsoft.Web/sites/{site}"

    def azure(*command):
        # Log operation names only; Azure errors may contain private request details.
        label = (
            "ARM GET web configuration"
            if command[0] == "rest" and "/config/web?" in command[4]
            else ("ARM GET site" if command[0] == "rest" else " ".join(command[:3]))
        )
        try:
            return run(
                [*azure_cli(), *command, "--subscription", sub, "--only-show-errors"]
            )
        except SystemExit:
            raise SystemExit(f"Gateway publisher failed during {label}") from None

    if args.check_ingress_read:
        if args.approved or args.digest:
            cli.error("Select either publisher preflight or publication")
        publication_ingress(azure, site_id)
        print("Publisher verified both ARM ingress reads")
        return
    if not args.approved or not args.digest:
        cli.error("Publication requires the reviewed manifest and digest")
    manifest = json.loads(args.approved.read_bytes())
    if (
        digest(manifest) != args.digest
        or run(["git", "rev-parse", "HEAD"]).decode().strip() != manifest["commit"]
    ):
        cli.error("Expected approved manifest for this exact checkout")
    run(["git", "diff", "--quiet", "HEAD", "--", "."])
    _, package_sha, gateway_sha = package()
    if manifest["state"] not in {"blocked", "production-blocked"}:
        cli.error("Publication requires a reviewed blocked state")
    parameters = release_parameters(
        manifest["state"], site, os.environ["KF_LOCATION"], package_sha, gateway_sha
    )
    if (
        digest([f"/subscriptions/{sub}/resourceGroups/{group}", parameters])
        != manifest["target_sha"]
    ):
        cli.error("Operator environment differs from the approved deployment target")

    check(
        manifest,
        dict(
            os.environ,
            OPERATION="publish-gateway",
            GITHUB_SHA=manifest["commit"],
            APPROVED_DIGEST=args.digest,
        ),
        github_api,
    )

    with tempfile.TemporaryDirectory() as directory:
        publish(
            manifest,
            args.digest,
            azure,
            group,
            site_id,
            Path(directory),
        )


if __name__ == "__main__":
    main()
