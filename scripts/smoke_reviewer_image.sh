#!/usr/bin/env bash
# Smoke-test an image built by scripts/build_reviewer_image.sh.
#
#   scripts/smoke_reviewer_image.sh <image> [--without-cli]
#
# --without-cli is for an image built with REVIEWER_WITHOUT_CLI=1. It skips only
# what runs the bundled kory: its commands in 1, and 2.
#
# 1. Every reviewer command answers --version, the bundled kory CLI has its
#    router, and the router's resource guard is installed.
# 2. The bundled `kory router serve` answers an ACP initialize handshake.
# 3. With no router configuration mounted, the local reviewer does not start
#    and a waiting call stays unclaimed.
# 4. With a router configuration that has no account, the same.
# 5. With a router configuration that has an account, the local reviewer
#    claims one waiting call and answers it from ~/.config/kory. A stand-in
#    router answers the prompt, so no account or model is used. (The fallback
#    to the router's older configuration folder is covered by unit tests.)
#
# All configuration here is synthetic. No real login is mounted or read.
set -euo pipefail

image="${1:?usage: $0 <image> [--without-cli]}"
without_cli=0
if [ "${2:-}" = "--without-cli" ]; then without_cli=1; fi
root="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

echo "== reviewer commands answer --version"
if [ "$without_cli" = "1" ]; then
  docker run --rm -i --entrypoint python "$image" - <<'PY'
from mira.auto_review.reviewer_info import COMMANDS, command_version

versions = {name: command_version(path) for name, path in COMMANDS if name != "kory"}
print(versions)
assert all(versions.values())
PY
else
  docker run --rm --entrypoint python "$image" -m mira.auto_review.reviewer_info --check
  docker run --rm --entrypoint kory "$image" --version
  docker run --rm --entrypoint kory "$image" router --help > /dev/null
  docker run --rm --entrypoint test "$image" -x /usr/local/bin/router-resource-run
fi

echo "== decision review assets and formatter run from the installed package"
docker run --rm -i --entrypoint python "$image" - <<'PY'
from shutil import which

from mira.registry.review_decisions import _load_package, _print

instructions, submit, formatter = _load_package()
assert instructions
assert submit["function"]["name"] == "submit_decisions"
node = which("node")
assert node
payload = {"mode": "review", "registry": "ok", "rows": []}
assert _print(payload, formatter, node) == _print(payload, formatter, None)
assert _print(payload, formatter, node) == "## Decisions\n\nNo decision changes."
PY

mkdir -p "$work/smoke" "$work/empty/accounts" "$work/full/accounts/grok@00000000000000000000000000000000"
cp "$root/tests/smoke/local_reviewer_smoke.py" "$root/tests/smoke/router_handshake.py" \
  "$root/tests/fixtures/local_reviewer/stub_router.py" "$work/smoke/"
printf '#!/bin/sh\nexec python /smoke/stub_router.py "$@"\n' > "$work/smoke/kory"
chmod 0755 "$work/smoke/kory"
printf 'router: auto\n' > "$work/empty/router.yaml"
printf 'router: auto\n' > "$work/full/router.yaml"
chmod -R a+rX "$work"

smoke() {
  local expect="$1"
  shift
  docker run --rm --entrypoint python -e KORY_SOURCE_AUTO_REVIEW=1 \
    -v "$work/smoke:/smoke:ro" "$@" "$image" /smoke/local_reviewer_smoke.py --expect "$expect"
}

if [ "$without_cli" != "1" ]; then
  echo "== the bundled router answers an ACP handshake"
  docker run --rm --entrypoint python -v "$work/smoke:/smoke:ro" -v "$work/empty:/handshake:ro" \
    "$image" /smoke/router_handshake.py /handshake/router.yaml
fi

echo "== no router configuration: the local reviewer stays off"
smoke absent
echo "== router configuration without an account: the local reviewer stays off"
smoke absent -v "$work/empty:/root/.config/kory:ro"
echo "== router configuration with an account: the local reviewer claims one call"
smoke claimed -v "$work/full:/root/.config/kory:ro" -e KORY_BIN=/smoke/kory
echo "reviewer image smoke: ok"
