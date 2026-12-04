#!/usr/bin/env bash
# Prepare a throwaway machine to run the pilot, and nothing else.
#
# This is a runbook, not an integration: no Maritime.sh API client lives in this repository and no
# MARITIME_API_KEY is ever read here. Create the sandbox with the maritime CLI, then run this inside it.
#
#   maritime sandbox create --name freehand-pilot --idle-minutes 30 --time-limit-minutes 240
#   maritime sandbox exec freehand-pilot -- bash -lc 'curl -fsSL <this-file> | bash'
#
# An ephemeral sandbox ends with its disk after its idle window or its time limit, so nothing of the run
# survives it. The pilot signs in inside the sandbox; no credential is written into the repository.
set -euo pipefail

REPO_URL=${REPO_URL:-https://github.com/microsoft/FreeHand}
REVISION=${REVISION:-main}

command -v git >/dev/null || { apt-get update -qq && apt-get install -y -qq git curl ca-certificates; }
command -v uv >/dev/null || curl -fsSL https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"

git clone --quiet "$REPO_URL" "$HOME/FreeHand"
cd "$HOME/FreeHand"
git checkout --quiet "$REVISION"
uv sync --extra dev

echo
echo "Ready. Next, inside this machine only:"
echo "  uv run freehand login          # the runs need a model; the pilot refuses without a credential"
echo "  uv run python pilot/run.py --cases 01 05 09 --variants A B --dry   # build the fixtures, call nobody"
echo "  uv run python pilot/run.py                                        # all 24 runs"
echo "  uv run python pilot/score.py pilot/runs/<stamp>"
echo
echo "Copy pilot/runs/<stamp> back out before the sandbox ends: it holds every event, cost and transcript."
