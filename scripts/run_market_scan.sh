#!/bin/bash
# 30-minute market scan + autonomous trading session
# market_scan.py  → logs/market_signals.json (multi-timeframe, 1 year of weekly data)
# auto_trader.py  → reads signals, manages positions, places trades — no Claude needed

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

set -a; source .env; set +a

TS=$(date +%Y-%m-%d_%H-%M)
LOG="logs/run_scan_${TS}.log"
mkdir -p logs/trades logs/indicators

write_step() {
  local step="$1" phase="$2"
  printf '{"step":"%s","phase":"%s","ts":"%s","epoch":%d}\n' \
    "$step" "$phase" "$(date '+%H:%M:%S')" "$(date +%s)" \
    > logs/bot_state.json
}

# ── Step 1: Multi-timeframe market scan ──────────────────────────────────
write_step "scanning" "Fetching market data (weekly/daily/1H)"
echo "=== Market scan started at $(date) ===" | tee -a "$LOG"

set +e
python3 scripts/market_scan.py 2>&1 | tee -a "$LOG"
SCAN_EXIT=${PIPESTATUS[0]}
set -e

if [ "$SCAN_EXIT" -ne 0 ]; then
  write_step "error" "market_scan.py failed (exit $SCAN_EXIT)"
  echo "Market scan failed (exit $SCAN_EXIT)" | tee -a "$LOG"
  echo "=== Run finished at $(date) (SCAN ERROR) ===" | tee -a "$LOG"
  exit 1
fi

echo "─── Scan complete ───" | tee -a "$LOG"

# ── Step 2: Autonomous trading engine ────────────────────────────────────
write_step "trading" "Running autonomous trader"
echo "" | tee -a "$LOG"
echo "=== Auto-trader started at $(date) ===" | tee -a "$LOG"
echo "─── Trading session starting ───" | tee -a "$LOG"

set +e
# BOT_SIM=true in .env → dry-run (simulate only, no real orders)
if [ "${BOT_SIM:-false}" = "true" ]; then
  echo "[SIM MODE] Dry-run — no real orders will be placed" | tee -a "$LOG"
  python3 scripts/auto_trader.py --dry-run 2>&1 | tee -a "$LOG"
else
  python3 scripts/auto_trader.py --live 2>&1 | tee -a "$LOG"
fi
TRADER_EXIT=${PIPESTATUS[0]}
set -e

echo "─── Trading session ended ───" | tee -a "$LOG"

if [ "$TRADER_EXIT" -ne 0 ]; then
  write_step "error" "auto_trader.py failed (exit $TRADER_EXIT)"
  echo "Auto-trader exited with error $TRADER_EXIT" | tee -a "$LOG"
else
  write_step "idle" "Cycle complete"
fi

echo "=== Run finished at $(date) ===" | tee -a "$LOG"
