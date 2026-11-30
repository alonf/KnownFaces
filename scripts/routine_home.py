"""Install the main CI image from this trusted checkout on the private guest."""

import argparse
import os
import re
import subprocess
import tempfile
from pathlib import Path

from scripts.bootstrap_infra import config
from scripts.production_operator import workstation_ssh, guest, check_production_policy
from scripts.routine import (
    require,
    eligible,
    tested_edge,
    download,
    github_api,
    file_hash,
)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("sha")
    cli.add_argument(
        "--connection", type=Path, default=Path("C:/Temp/knownfaces-connection.json")
    )
    args = cli.parse_args()
    sha = args.sha
    require(re.fullmatch("[a-f0-9]{40}", sha), "Expected full CI-tested commit")
    cfg = config(Path(os.environ["LOCALAPPDATA"]) / "KnownFaces-Operator/operator.json")
    repo = cfg["repository"]
    branch = github_api(f"repos/{repo}/branches/main")
    require(branch["protected"], "Main protection missing")
    subprocess.run(["git", "fetch", "origin", "main"], check=True)
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, branch["commit"]["sha"]], check=True
    )
    require(
        not subprocess.check_output(["git", "status", "--porcelain"]),
        "Use a clean trusted checkout",
    )
    base = github_api(
        f"repos/{repo}/environments/knownfaces-routine/variables/KF_ROUTINE_BASE"
    )["value"]
    variables = github_api(f"repos/{repo}/environments/knownfaces-routine/variables?per_page=100")
    pins = {v["name"]: v["value"] for v in variables["variables"]}
    controls = pins.get("KF_ROUTINE_POLICY_BASE", base)
    if sha != base:
        eligible(controls, sha)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        workstation_ssh(args.connection, folder)
        old = guest("sudo -n cat /opt/knownfaces-home/current/commit").decode().strip()
        if old != base:
            eligible(controls, old)
        policy = folder / "policy.json"
        policy.write_bytes(guest("sudo -n cat /etc/knownfaces/policy.json"))
        check_production_policy(policy, cfg)
        run, ref = tested_edge(repo, sha, folder)
        download(repo, run, "tested-home", ["home.tar.gz"], folder)
        archive = folder / "home.tar.gz"
        require(
            file_hash(archive) == ref["archive"]
            and re.fullmatch("sha256:[0-9a-f]{64}", ref["image"]),
            "Wrong tested image",
        )
        stage = guest("mktemp -d /tmp/kf-image.XXXXXXXX").decode().strip()
        require(
            re.fullmatch(r"/tmp/kf-image\.[a-zA-Z0-9]{8}", stage),
            "Invalid private staging path",
        )
        try:
            subprocess.run(
                [
                    "scp",
                    "-F",
                    os.environ["KF_RELEASE_SSH_CONFIG"],
                    str(archive),
                    str(Path(__file__).with_name("check_home_review.py")),
                    "knownfaces-release:" + stage + "/",
                ],
                check=True,
            )
            script = (
                Path("infra/home/update-image.sh").read_bytes().replace(b"\r\n", b"\n")
            )
            guest(
                f"sudo -n bash -s -- {stage} {old} {sha} {ref['image']} {ref['archive']}",
                data=script,
            )
        finally:
            guest(
                f"rm -f {stage}/home.tar.gz {stage}/check_home_review.py && rmdir {stage}"
            )
        print("Verified healthy home image", ref["image"], "at", sha)


if __name__ == "__main__":
    main()
