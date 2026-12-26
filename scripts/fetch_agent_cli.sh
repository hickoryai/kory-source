#!/usr/bin/env bash
# Fetch the agent CLI source for scripts/build_reviewer_image.sh.
#
#   scripts/fetch_agent_cli.sh <directory>
#
# Writes a bare repository that holds the newest main commit, plus the commit
# an `agent_cli=<sha>` override names. Build from it with
# `AGENT_CLI_REPO=<directory>`. A workflow runs this as a step of its own, so
# the read token is never in the environment of a step that builds code.
#
# Environment:
#   AGENT_CLI_TOKEN     read token for the source repository. Unset, Git uses
#                       the access it already has.
#   AGENT_CLI_REPO      Git URL to fetch (default: the Kory App repository)
#   REVIEWER_OVERRIDES  the overrides the build will get
set -euo pipefail
# Missing read access fails at once. Git would ask on the terminal and wait.
export GIT_TERMINAL_PROMPT=0

dest="${1:?usage: $0 <directory>}"
repo="${AGENT_CLI_REPO:-https://github.com/hickoryai/kory-app}"

# As in the resolver, the last pin wins and must be a full commit hash.
revision=""
for pin in ${REVIEWER_OVERRIDES:-}; do
  case "$pin" in
    agent_cli=) echo "override agent_cli is empty" >&2; exit 1 ;;
    agent_cli=*) revision="${pin#agent_cli=}" ;;
  esac
done
refs=("+refs/heads/main:refs/heads/main")
if [ -n "$revision" ]; then
  if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    echo "override agent_cli needs a full commit hash" >&2
    exit 1
  fi
  refs+=("$revision")
fi

git init --quiet --bare "$dest"
# The build fetches one commit by its hash, which may not be the tip of main.
git -C "$dest" config uploadpack.allowAnySHA1InWant true
if [ -n "${AGENT_CLI_TOKEN:-}" ]; then
  # Through the environment of this process alone: not in an argument, a URL
  # or a file.
  GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$AGENT_CLI_TOKEN" | base64 --wrap=0)"
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraheader GIT_CONFIG_VALUE_0
fi
# Git names the address when it fails, and an address can carry a credential.
if ! git -C "$dest" fetch --quiet --depth 1 "$repo" "${refs[@]}" 2> /dev/null; then
  echo "cannot fetch the agent CLI source (check Git read access)" >&2
  exit 1
fi
echo "agent CLI source: $(git -C "$dest" rev-parse refs/heads/main)"
