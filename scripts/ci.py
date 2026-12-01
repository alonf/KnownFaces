"""Run credential-free checks from the repository root with the CI Python environment."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from scripts.azure_release import bicep, run
from scripts.package_gateway import package


def check(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def check_standalone_review_policy():
    command = [
        "docker",
        "compose",
        "-f",
        "compose.yaml",
        "-f",
        "deploy/remote.compose.yaml",
        "--profile",
        "remote-mcp",
        "config",
        "--format",
        "json",
    ]
    source = Path("deploy/policy.example.json").resolve()
    config = json.loads(
        subprocess.check_output(
            command, env={**os.environ, "KF_REMOTE_POLICY_FILE": str(source)}
        )
    )
    for service, variable in (
        ("knownfaces", "KF_REVIEW_POLICY"),
        ("remote-mcp", "KF_REMOTE_POLICY"),
    ):
        settings = config["services"][service]
        path = settings["environment"][variable]
        (mount,) = (v for v in settings["volumes"] if v["target"] == path)
        assert mount["type"] == "bind" and Path(mount["source"]) == source
        assert mount["read_only"]
        # Compose versions may omit false defaults in normalized JSON.
        assert not mount.get("bind", {}).get("create_host_path", False)


def check_mixed_release(root, baseline, selection):
    with tempfile.TemporaryDirectory() as prior:
        archive = subprocess.check_output(
            [
                "git",
                "archive",
                "--format=zip",
                baseline,
                "knownfaces",
                "gateway/gateway.cjs",
            ]
        )
        with ZipFile(BytesIO(archive)) as old:
            old.extractall(prior)
        for home, edge, wire in (
            (Path(prior), root, "legacy-anchor"),
            (root, Path(prior), "signed-handle"),
        ):
            check(
                sys.executable,
                "-m",
                "pytest",
                "-q",
                str(root / "tests/test_mixed.py"),
                "-k",
                selection,
                cwd=home,
                env={
                    **os.environ,
                    "PYTHONPATH": os.pathsep.join([str(home), str(root)]),
                    "KF_TEST_MARKERS": "1",
                    "KF_TEST_HOME": str(home),
                    "KF_TEST_CURSOR_WIRE": wire,
                    "KF_TEST_GATEWAY": str(edge / "gateway/gateway.cjs"),
                },
            )


def main():
    check(sys.executable, "-m", "scripts.source_review")
    check(
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "tests",
        env={**os.environ, "KF_TEST_MARKERS": "1"},
    )
    check(
        shutil.which("openspec.cmd") or shutil.which("openspec"),
        "validate",
        "--all",
        "--strict",
        "--no-interactive",
    )
    with tempfile.TemporaryDirectory() as directory:
        for source in sorted(Path("infra").rglob("*.bicep")):
            run([bicep(), "lint", str(source)])
            run(
                [
                    bicep(),
                    "build",
                    str(source),
                    "--outfile",
                    str(Path(directory) / (source.stem + ".json")),
                ]
            )
        artifact = os.environ.get("KF_CI_OUTPUT")
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip()
        payload, zip_sha, code_sha = package(revision)
        if artifact:
            output = Path(artifact)
            output.mkdir(parents=True, exist_ok=True)
            (output / "gateway.zip").write_bytes(payload)
        site_root = Path(directory) / "wwwroot"
        with ZipFile(BytesIO(payload)) as archive:
            archive.extractall(site_root)
        check(
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--env",
            "KF_GATEWAY_SHA=" + code_sha,
            "--mount",
            f"type=bind,source={directory},target=/fixture,readonly",
            "--mount",
            f"type=bind,source={site_root},target=/home/site/wwwroot,readonly",
            "--mount",
            f"type=bind,source={Path('gateway/check-package.cjs').resolve()},target=/check.cjs,readonly",
            "node:22-alpine",
            "node",
            "/check.cjs",
        )
    check(
        "node",
        "--test",
        "gateway/gateway.test.cjs",
        "gateway/review-ui.test.cjs",
        "gateway/routine.test.cjs",
    )
    # de2ab93 is the production UUID-paging protocol. Always exercise both
    # pairings even if the configurable detail/preview baseline predates lists.
    root = Path.cwd()
    paging_base = "de2ab939691cee1f9660abf7cf607cfa0e4e0a55"
    baseline = (
        os.environ.get("KF_COMPAT_BASE") or "437a8a6bd89cad27df6f0d8eb6ff0a47aa798718"
    )
    if baseline != paging_base:
        check_mixed_release(root=root, baseline=baseline, selection="test_mixed_review")
    check_mixed_release(root=root, baseline=paging_base, selection="test_mixed")
    check_standalone_review_policy()
    check(
        "docker",
        "compose",
        "-f",
        "infra/home/compose.yaml",
        "--profile",
        "listener",
        "config",
        "--quiet",
        env={
            **os.environ,
            "KF_IMAGE": "knownfaces:ci",
            "KF_HCM_IMAGE": "knownfaces-hcm:ci",
        },
    )
    check(
        "docker",
        "build",
        "-t",
        "knownfaces-hcm:ci",
        "-f",
        "infra/home/Dockerfile.hcm",
        "infra/home",
    )
    check(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--entrypoint",
        "hcm",
        "knownfaces-hcm:ci",
        "add-from-file",
        "--help",
    )
    check(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{Path('infra/home').resolve()}:/home-src:ro",
        "--entrypoint",
        "bash",
        "knownfaces-hcm:ci",
        "-n",
        "/home-src/install.sh",
    )
    check(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--mount",
        f"type=bind,source={Path('deploy/Caddyfile.example').resolve()},target=/etc/caddy/Caddyfile,readonly",
        "--mount",
        f"type=bind,source={Path('tests/check-remote-edge.sh').resolve()},target=/check,readonly",
        "caddy:2-alpine",
        "sh",
        "/check",
    )
    tag = "knownfaces-ci:local"
    # Reproduce the guest installer's private extraction modes on the Linux
    # runner. Use a separate context so local CI never chmods the checkout.
    with tempfile.TemporaryDirectory() as tmp:
        context = Path(tmp)
        for name in Path("source-files.txt").read_text().splitlines():
            dest = context / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(name, dest)
        (context / "knownfaces/static").chmod(0o700)
        check(
            "docker",
            "build",
            "--label",
            "org.opencontainers.image.revision=" + revision,
            "-t",
            tag,
            str(context),
        )
    check(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        tag,
        "python",
        "-c",
        "import cv2,numpy as np; from knownfaces.vision import Vision; from knownfaces.remote import create_remote; "
        "assert not create_remote().routes; assert not Vision().inspect(cv2.imencode('.png',np.zeros((64,64,3),np.uint8))[1].tobytes())[1]",
    )
    check(
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        tag,
        "python",
        "-",
        "--image",
        input=Path("scripts/check_home_review.py").read_bytes(),
    )
    check(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--env",
        "PYTHONPATH=/app",
        "--mount",
        f"type=bind,source={Path('tests/native_reference_check.py').resolve()},target=/tmp/native_reference_check.py,readonly",
        tag,
        "python",
        "/tmp/native_reference_check.py",
    )
    if artifact:
        import hashlib
        import gzip

        home = output.parent / "home-image"
        home.mkdir()
        image = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.Id}}", tag], text=True
        ).strip()
        with gzip.open(home / "home.tar.gz", "wb", compresslevel=1) as compressed:
            with subprocess.Popen(
                ["docker", "save", tag], stdout=subprocess.PIPE
            ) as exporter:
                shutil.copyfileobj(exporter.stdout, compressed)
                if exporter.wait():
                    raise RuntimeError("Cannot export tested image")
        with (home / "home.tar.gz").open("rb") as stream:
            tar_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        (output / "release.json").write_text(
            json.dumps(
                dict(
                    commit=revision,
                    zip=zip_sha,
                    code=code_sha,
                    image=image,
                    archive=tar_sha,
                )
            )
        )
    print("Local CI passed")


if __name__ == "__main__":
    main()
