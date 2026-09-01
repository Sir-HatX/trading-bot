#!/bin/bash
# End-of-day journal — runs at 2:00 AM Nairobi (23:00 UTC)
# Fully automated — reads trade logs, Bybit API, auto_trader decisions
# Claude is NOT used here; use Claude ad-hoc to review the generated journal

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

set -a; source .env; set +a

TODAY=$(date +%Y-%m-%d)
LOG="logs/run_journal_${TODAY}.log"

echo "=== Journal run started at $(date) ===" | tee -a "$LOG"

python3 scripts/journal_auto.py 2>&1 | tee -a "$LOG"

echo "=== Journal run finished at $(date) ===" | tee -a "$LOG"
echo "JOURNAL COMPLETE" | tee -a "$LOG"
