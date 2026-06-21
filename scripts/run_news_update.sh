#!/bin/bash
# 2-hour news update — fetches RSS feeds and updates logs/news_latest.md

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

set -a; source .env; set +a

LOG="logs/run_news_$(date +%Y-%m-%d_%H-%M).log"
mkdir -p logs

echo "=== News update started at $(date) ===" | tee -a "$LOG"

python3 scripts/fetch_news.py 2>/dev/null | tee -a "$LOG"

echo "=== News update finished at $(date) ===" | tee -a "$LOG"
