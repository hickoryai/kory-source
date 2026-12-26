#!/usr/bin/env bash
# Build the image with the bundled reviewer at the newest version of everything.
#
#   scripts/build_reviewer_image.sh <tag> [<tag> ...]
#
# Resolves the newest agent CLI commit (which carries the session router),
# agent package versions and base image digests
# (scripts/resolve_reviewer_deps.py), checks the source tree out at that
# commit, and builds the image from it. The image is loaded into the local
# daemon and never pushed. Nothing here is cached between releases except
# Docker's own build cache.
#
# The agent CLI source is a private repository. Git reads it with whatever read
# access it already has on this machine; no credential is passed to the build.
# Where a token is needed, scripts/fetch_agent_cli.sh fetches the source first and
# AGENT_CLI_REPO names the result.
#
# Environment:
#   AGENT_CLI_REPO      Git URL of the agent CLI (default: the Kory App repository)
#   REVIEWER_MANIFEST   write the resolved manifest here (default: reviewer-manifest.json)
#   REVIEWER_OVERRIDES  space-separated NAME=VALUE pins passed to the resolver
#   IMAGE_LABELS        newline-separated extra labels
#   BUILDX_ARGS         extra arguments for `docker buildx build` (cache settings)
#   AGENT_CLI_BUILDX_ARGS
#                       the same for the agent CLI build. Export its cache with
#                       mode=min only: mode=max also exports build steps that
#                       read the private source.
#   REVIEWER_WITHOUT_CLI
#                       1 leaves the agent CLI out, for a check that cannot read
#                       its private source. Never release that image.
#   KORY_SOURCE_VERSION the released version (e.g. 1.2.3); the running image
#                       reports it. Unset, the package metadata version is used.
set -euo pipefail
# Missing read access fails at once. Git would ask on the terminal and wait.
export GIT_TERMINAL_PROMPT=0

if [ "$#" -lt 1 ]; then
  echo "usage: $0 <tag> [<tag> ...]" >&2
  exit 2
fi

root="$(cd "$(dirname "$0")/.." && pwd)"
manifest="${REVIEWER_MANIFEST:-reviewer-manifest.json}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

overrides=()
for pin in ${REVIEWER_OVERRIDES:-}; do
  overrides+=(--override "$pin")
done
without_cli="${REVIEWER_WITHOUT_CLI:-0}"
if [ "$without_cli" = "1" ]; then
  overrides+=(--without-agent-cli)
fi
python3 "$root/scripts/resolve_reviewer_deps.py" --dockerfile "$root/Dockerfile" \
  --output "$manifest" "${overrides[@]}"
python3 "$root/scripts/resolve_reviewer_deps.py" --markdown "$manifest"

# One shallow fetch of exactly the resolved commit. The git metadata is
# removed so the build context is the source tree alone.
checkout() {
  local repo="$1" revision="$2" dest="$3"
  git init --quiet "$dest"
  # Git names the address when it fails, and an address can carry a credential.
  if ! git -C "$dest" fetch --quiet --depth 1 "$repo" "$revision" 2> /dev/null; then
    echo "cannot fetch $revision of the agent CLI (check Git read access)" >&2
    return 1
  fi
  git -C "$dest" checkout --quiet --detach FETCH_HEAD
  test "$(git -C "$dest" rev-parse HEAD)" = "$revision"
  rm -rf "$dest/.git"
}
read_manifest() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$manifest" "$1"; }
if [ "$without_cli" != "1" ]; then
  checkout "${AGENT_CLI_REPO:-https://github.com/hickoryai/kory-app}" "$(read_manifest agent_cli)" "$work/agent-cli"
fi

build_args=()
while IFS= read -r build_arg; do
  build_args+=(--build-arg "$build_arg")
done < <(python3 "$root/scripts/resolve_reviewer_deps.py" --build-args "$manifest")

args=(--load --provenance=false --sbom=false "${build_args[@]}")
if [ "$without_cli" = "1" ]; then
  # An empty context in place of the programs, so no Rust stage is built.
  mkdir "$work/programs"
  args+=(--build-arg REVIEWER_CLI=0 --build-context "agent-cli-programs=$work/programs")
else
  # The programs are built on their own. The source tree reaches only this
  # build, whose one exported layer is the two programs.
  # shellcheck disable=SC2086
  docker buildx build --provenance=false --sbom=false "${build_args[@]}" \
    --build-context "agent-cli-src=$work/agent-cli" --target agent-cli-programs \
    --output "type=local,dest=$work/programs" ${AGENT_CLI_BUILDX_ARGS:-} "$root"
  rm -rf "$work/agent-cli"
  test -x "$work/programs/kory"
  test -x "$work/programs/router-resource-run"
  args+=(--build-context "agent-cli-programs=$work/programs")
fi
if [ -n "${KORY_SOURCE_VERSION:-}" ]; then
  args+=(--build-arg "KORY_SOURCE_VERSION=$KORY_SOURCE_VERSION")
fi
for tag in "$@"; do
  args+=(--tag "$tag")
done
while IFS= read -r label; do
  if [ -n "$label" ]; then args+=(--label "$label"); fi
done <<< "${IMAGE_LABELS:-}"
# shellcheck disable=SC2086
docker buildx build "${args[@]}" ${BUILDX_ARGS:-} "$root"
