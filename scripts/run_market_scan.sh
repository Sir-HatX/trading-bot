#!/bin/bash
# 30-minute market scan + conditional trading session
# Claude is only invoked when market_scan.py detects actual signals

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

set -a; source .env; set +a

TS=$(date +%Y-%m-%d_%H-%M)
LOG="logs/run_scan_${TS}.log"
mkdir -p logs/trades

# ── Step state writer — monitor.py reads logs/bot_state.json ─────────────
write_step() {
  local step="$1" phase="$2"
  printf '{"step":"%s","phase":"%s","ts":"%s","epoch":%d}\n' \
    "$step" "$phase" "$(date '+%H:%M:%S')" "$(date +%s)" \
    > logs/bot_state.json
}

# ── Step 1: Bybit market scan ─────────────────────────────────────────────
write_step "scanning" "Fetching Bybit market data"
echo "=== Market scan started at $(date) ===" | tee -a "$LOG"

set +e
python3 scripts/market_scan.py 2>/dev/null | tee -a "$LOG"
SCAN_EXIT=${PIPESTATUS[0]}
set -e

if [ "$SCAN_EXIT" -eq 2 ]; then
  write_step "idle" "No signals — Claude skipped"
  echo "No signals detected — skipping Claude session." | tee -a "$LOG"
  echo "=== Scan finished at $(date) (no signals) ===" | tee -a "$LOG"
  exit 0
fi

if [ "$SCAN_EXIT" -ne 0 ]; then
  write_step "error" "market_scan.py failed (exit $SCAN_EXIT)"
  echo "Market scan failed (exit $SCAN_EXIT)" | tee -a "$LOG"
  exit 1
fi

# ── Step 2: News freshness check ──────────────────────────────────────────
NEWS_FILE="logs/news_latest.md"
NEWS_NOTE=""
if [ ! -f "$NEWS_FILE" ]; then
  NEWS_NOTE="(no news cache yet — run fetch_news.py to initialise)"
elif [ $(( $(date +%s) - $(stat -f %m "$NEWS_FILE") )) -gt 7200 ]; then
  AGE=$(( ( $(date +%s) - $(stat -f %m "$NEWS_FILE") ) / 60 ))
  NEWS_NOTE="(cache is ${AGE} min old — next auto-refresh in the 2-hr news cycle)"
fi

# ── Step 3: Claude trading decision ──────────────────────────────────────
write_step "claude_active" "Signals found — starting Claude session"
echo "Signals found — invoking Claude trading session..." | tee -a "$LOG"
echo "─── Claude session starting ───" | tee -a "$LOG"

/opt/homebrew/bin/claude \
  --print \
  --dangerously-skip-permissions \
  --output-format text \
  "You are the trading bot running in GROWTH MODE (target: double equity).
Follow CLAUDE.md exactly. MAX TRADE SIZE: \$15 USDT.

Print these EXACT markers so the monitor dashboard tracks progress:
  '[STEP] PHASE 1 — Position Management'
  '[STEP] PHASE 2 — Entry Analysis'
  '[STEP] PHASE 3 — Logging'
  '[STEP] TRADING — SYMBOL DIRECTION'

═══ PHASE 1 — POSITION MANAGEMENT ═══

Read logs/market_latest.md — focus on '## Open Positions'.

For EVERY open position, run these checks:

  CHECK A — Lock profit (≥ 70% to TP or scan shows ← CLOSE NOW):
    python3 scripts/trade_perp.py --yes close --symbol SYMBOL
    Print: 'CLOSED SYMBOL — locked profit at X%'

  CHECK B — Trail SL to breakeven (≥ 50% to TP):
    python3 scripts/trade_perp.py --yes modify --symbol SYMBOL --stop-loss ENTRY_PRICE
    Print: 'TRAILED SYMBOL — SL moved to breakeven ENTRY_PRICE'

  CHECK C — Time exit (open > 4h AND < 50% to TP):
    Check logs/trades/perp_$(date +%Y-%m-%d).md for entry timestamp.
    python3 scripts/trade_perp.py --yes close --symbol SYMBOL
    Print: 'STALE SYMBOL — Xh open, Y% to TP — time exit'

  CHECK D — Missing SL: close immediately.
  CHECK E — Missing TP: set 3:1 TP using entry price from trade log.

Print: 'POSITION REVIEW: X closed, Y trailed, Z no action'

═══ PHASE 2 — NEW ENTRIES ═══

Read logs/market_latest.md — '## Signal Summary' section.

ENTRY GATE — only trade if conviction score is VALID [3+/6] or STRONG [5+/6]:
  STRONG [5-6/6]: use 5x leverage, \$15 margin → \$75 notional
  VALID  [3-4/6]: use 3x leverage, \$15 margin → \$45 notional
  SKIP   [<3/6]:  print 'Skipped SYMBOL — conviction too low' and move on

Count today's trades in logs/trades/. If ≥ 6: stop new entries.

For each STRONG or VALID signal in the scan report:
  Print: 'Evaluating SYMBOL [SCORE/6]: trend=[✓/✗] momentum=[✓/✗] pattern=[✓/✗] risk=[✓/✗] fit=[✓/✗]'

  USE THE PRE-CALCULATED SL AND TP FROM THE SCAN REPORT — do not recalculate.
  The scan already computed ATR-based SL and 3:1 TP for each signal.

  PATTERN ENTRY TIMING:
    PIN BAR / ENGULFING / STAR: enter at current market price (limit at last close).
    INSIDE BAR: place limit order at mother candle breakout level only.
    PLAIN DOJI: skip this session, wait for next candle confirmation.

  Print: 'Decision: SYMBOL DIRECTION entry=PRICE sl=SL tp=TP RR=3:1 conviction=SCORE/6 leverage=Xx'
  Place: python3 scripts/trade_perp.py --yes DIRECTION --symbol SYMBOL --usdt 15 --leverage LEV --price ENTRY --stop-loss SL --take-profit TP

  Max 2 new trades this cycle. After each win, print running equity impact.
  For skips: 'Skipped: SYMBOL — reason (score/6)'

Check news: logs/news_latest.md ${NEWS_NOTE}
If regulatory risk flagged: skip all new entries this session.

═══ PHASE 3 — LOG AND SUMMARY ═══

Save full reasoning to: logs/trades/reasoning_$(date +%Y-%m-%d)_${TS}.md
Include: signals evaluated, conviction scores, entry decisions, expected PnL per trade.
Print exactly: 'SCAN COMPLETE [${TS}]: positions_closed=X new_trades=Y equity_change=\$Z'" \
  2>&1 | tee -a "$LOG"

echo "─── Claude session ended ───" | tee -a "$LOG"
write_step "idle" "Scan cycle complete"
echo "=== Scan finished at $(date) ===" | tee -a "$LOG"
