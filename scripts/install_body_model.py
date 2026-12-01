"""Install the verified body encoder privately on the existing home gallery volume."""

import argparse
import hashlib
import tempfile
from pathlib import Path

from knownfaces.body_matching import MODEL_SHA
from scripts.production_operator import guest, workstation_ssh


def install(model, connection):
    data = model.read_bytes()
    if hashlib.sha256(data).hexdigest() != MODEL_SHA:
        raise SystemExit("Body model differs from the verified build")
    with tempfile.TemporaryDirectory() as private:
        workstation_ssh(connection, Path(private))
        command = """sudo -n docker exec -i knownfaces-home-mcp-1 sh -ec '
            umask 077
            mkdir -p /data/models
            tmp=$(mktemp /data/models/.cal-XXXXXX)
            cleanup() { rm -f -- "$tmp"; }
            trap cleanup EXIT
            cat > "$tmp"
            echo "EXPECTED  $tmp" | sha256sum -c - >/dev/null
            mv -- "$tmp" /data/models/cal-ltcc.onnx
            sha256sum /data/models/cal-ltcc.onnx
        '"""
        verified = (
            guest(command.replace("EXPECTED", MODEL_SHA), data=data).decode().split()[0]
        )
        if verified != MODEL_SHA:
            raise SystemExit("Home model verification failed")
    print("Home body model verified", MODEL_SHA)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--model", type=Path, required=True)
    cli.add_argument("--connection", type=Path, required=True)
    args = cli.parse_args()
    install(args.model, args.connection)
