#!/usr/bin/env bash
# Scheduled red-team run — call from OpenClaw cron, launchd, or CI.
#
#   TRANCHI_PRODUCT_REPO=/path/to/bun-tranchi-product ./scripts/redteam.sh
#
# Clones a scratch worktree of the product repo, runs the adversarial probe,
# validates findings, and appends them to TICKETS.md (+ findings/<id>.json).
# Exit code 1 when the probe itself fails; findings are never pushed anywhere.
set -euo pipefail

LOOP_REPO="$(cd "$(dirname "$0")/.." && pwd)"
PRODUCT_REPO="${TRANCHI_PRODUCT_REPO:-$LOOP_REPO/../bun-tranchi-product}"
REDTEAM_CLI="${REDTEAM_CLI:-codex}"

echo "==> red-team probe against $PRODUCT_REPO"
cd "$LOOP_REPO"
REDTEAM_CLI="$REDTEAM_CLI" python3 reference/redteam.py --repo "$PRODUCT_REPO" --commit "$@"

echo "==> findings appended to $LOOP_REPO/TICKETS.md"
