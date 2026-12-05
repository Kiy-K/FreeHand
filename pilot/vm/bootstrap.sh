#!/usr/bin/env bash
# Prepare a throwaway machine to run the pilot, and nothing else.
#
# This is a runbook, not an integration: no Maritime.sh API client lives in this repository and no
# MARITIME_API_KEY is ever read here. Create the sandbox with the maritime CLI, then run this inside it.
#
# Transfer a trusted copy of this script and use the exact commit and Git source described in pilot/README.md.
# Score inside the sandbox and copy the selected artifacts out before it expires. Do not export its run homes.
set -euo pipefail

REPO_URL=${REPO_URL:-https://github.com/Kiy-K/FreeHand}
REVISION=${REVISION:-}
if [[ ! "$REVISION" =~ ^[0-9a-f]{40}$ ]]; then
    printf '%s\n' 'Set REVISION to the full commit SHA of the pilot harness.' >&2
    exit 2
fi

command -v git >/dev/null || { apt-get update -qq && apt-get install -y -qq git curl ca-certificates; }
command -v uv >/dev/null || curl -fsSL https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"

git clone --quiet "$REPO_URL" "$HOME/FreeHand"
cd "$HOME/FreeHand"
git checkout --quiet --detach "$REVISION"
uv sync --extra dev

printf '\nReady at %s. See pilot/README.md for offline checks, live-run gates, and artifact export.\n' "$REVISION"
