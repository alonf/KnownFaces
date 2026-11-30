#!/usr/bin/env bash
set -euo pipefail
umask 077
stage=$1 old=$2 sha=$3 image=$4 archive=$5
base=/opt/knownfaces-home
exec 9>"$base/deploy.lock"
flock -x 9
[[ $(cat "$base/current/commit") == "$old" ]]
previous=$(readlink -f "$base/current")
[[ $previous == "$base/releases/"* ]]
volume() { docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "knownfaces-home-$1-1"; }
gallery=$(volume local)
[[ -n $gallery && $(volume mcp) == "$gallery" ]]
policy=$(sha256sum /etc/knownfaces/policy.json)
printf '%s  %s\n' "$archive" "$stage/home.tar.gz" | sha256sum --check --status
docker load -i "$stage/home.tar.gz" >/dev/null
loaded=$(docker image inspect -f '{{.Id}}' knownfaces-ci:local)
if [[ $loaded != "$image" ]]; then
  # Docker image stores can report either the OCI manifest or its config as
  # the image ID. Prove their relationship from the digest-verified archive.
  python3 - "$stage/home.tar.gz" "$image" "$loaded" <<'PY'
import hashlib, json, re, sys, tarfile
archive, expected, actual = sys.argv[1:]
with tarfile.open(archive, "r:gz") as source:
    descriptor, = json.load(source.extractfile("index.json"))["manifests"]
    manifest = descriptor["digest"]
    if not re.fullmatch("sha256:[0-9a-f]{64}", manifest):
        sys.exit("Invalid OCI manifest digest")
    payload = source.extractfile("blobs/sha256/" + manifest[7:]).read()
    if (manifest != "sha256:" + hashlib.sha256(payload).hexdigest()
            or {expected, actual} != {manifest, json.loads(payload)["config"]["digest"]}):
        sys.exit("Loaded image differs from CI artifact")
PY
fi
[[ $(docker inspect --type image -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$loaded") == "$sha" ]]
tag="knownfaces-home-ci:${loaded#sha256:}"
docker tag "$loaded" "$tag"
next=$(mktemp -d "$base/releases/image-$sha.XXXXXXXX")
mkdir -p "$next/infra/home"
cp "$previous/infra/home/compose.yaml" "$next/infra/home/compose.yaml"
grep -E '^KF_HCM_IMAGE=knownfaces-home-hcm:[a-f0-9]{40}$' "$previous/images.env" > "$next/images.env"
printf 'KF_IMAGE=%s\n' "$tag" >> "$next/images.env"
printf '%s\n' "$sha" > "$next/commit"
switch_to() { ln -sfn "$1" "$base/next"; mv -Tf "$base/next" "$base/current"; }
up() { docker compose --project-name knownfaces-home --env-file "$base/current/images.env" -f "$base/current/infra/home/compose.yaml" up -d --no-deps --wait --wait-timeout 180 local mcp; }
verify() {
  for service in local mcp; do
    [[ $(docker inspect -f '{{.Image}} {{.State.Health.Status}}' "knownfaces-home-$service-1") == "$loaded healthy" ]] || return 1
    [[ $(volume "$service") == "$gallery" ]] || return 1
  done
  [[ $(sha256sum /etc/knownfaces/policy.json) == "$policy" ]] && curl -fsS --max-time 5 http://127.0.0.1:8093/health >/dev/null
}
recover() { switch_to "$previous"; up; }
trap 'recover' ERR
trap 'trap - ERR HUP INT TERM; recover; exit 1' HUP INT TERM
switch_to "$next"
up
verify
docker exec -i knownfaces-home-mcp-1 python - < "$stage/check_home_review.py"
trap - ERR HUP INT TERM
