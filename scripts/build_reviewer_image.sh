#!/usr/bin/env bash
# Build the image with the bundled reviewer at the newest version of everything.
#
#   scripts/build_reviewer_image.sh <tag> [<tag> ...]
#
# Resolves the newest agent package versions and base image digests
# (scripts/resolve_reviewer_deps.py) and builds the image from them. The agent
# CLI, which carries the session router, is the copy in bundled/kory. The image
# is loaded into the local daemon and never pushed. Nothing here is cached
# between releases except Docker's own build cache.
#
# Environment:
#   REVIEWER_MANIFEST   write the resolved manifest here (default: reviewer-manifest.json)
#   REVIEWER_OVERRIDES  space-separated NAME=VALUE pins passed to the resolver
#   IMAGE_LABELS        newline-separated extra labels
#   BUILDX_ARGS         extra arguments for `docker buildx build` (cache settings)
#   KORY_SOURCE_VERSION the released version (e.g. 1.2.3); the running image
#                       reports it. Unset, the package metadata version is used.
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "usage: $0 <tag> [<tag> ...]" >&2
  exit 2
fi

root="$(cd "$(dirname "$0")/.." && pwd)"
manifest="${REVIEWER_MANIFEST:-reviewer-manifest.json}"

overrides=()
for pin in ${REVIEWER_OVERRIDES:-}; do
  overrides+=(--override "$pin")
done
python3 "$root/scripts/resolve_reviewer_deps.py" --dockerfile "$root/Dockerfile" \
  --output "$manifest" "${overrides[@]}"
python3 "$root/scripts/resolve_reviewer_deps.py" --markdown "$manifest"

args=(--load --provenance=false --sbom=false)
while IFS= read -r build_arg; do
  args+=(--build-arg "$build_arg")
done < <(python3 "$root/scripts/resolve_reviewer_deps.py" --build-args "$manifest")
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
