#!/bin/bash
# Trading session routine — called by launchd with session arg: s1, s2, or s3
# s1 = Asian session    11:15 AM Nairobi (08:15 UTC)
# s2 = European session  6:15 PM Nairobi (15:15 UTC)
# s3 = US/Night session  1:15 AM Nairobi (22:15 UTC)

set -euo pipefail

SESSION=${1:-s1}
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

set -a; source .env; set +a

SESSION_LABELS=([s1]="Asian (11:15 AM)" [s2]="European (6:15 PM)" [s3]="US/Night (1:15 AM)")
SESSION_LABEL="${SESSION_LABELS[$SESSION]:-$SESSION}"

LOG="logs/run_trading_${SESSION}_$(date +%Y-%m-%d).log"
RESEARCH_FILE="logs/research_$(date +%Y-%m-%d)_${SESSION}.md"

echo "=== Trading session ${SESSION} [${SESSION_LABEL} Nairobi] started at $(date) ===" >> "$LOG"

# If research file is missing or stale (> 45 min), run research first
if [ ! -f "$RESEARCH_FILE" ]; then
  echo "Research file not found — running research now..." | tee -a "$LOG"
  bash scripts/run_research.sh "$SESSION" 2>&1 | tee -a "$LOG"
elif [ $(( $(date +%s) - $(stat -f %m "$RESEARCH_FILE") )) -gt 2700 ]; then
  AGE_MIN=$(( ( $(date +%s) - $(stat -f %m "$RESEARCH_FILE") ) / 60 ))
  echo "Research file is ${AGE_MIN} min old (> 45 min) — refreshing..." | tee -a "$LOG"
  bash scripts/run_research.sh "$SESSION" 2>&1 | tee -a "$LOG"
fi

/opt/homebrew/bin/claude \
  --print \
  --dangerously-skip-permissions \
  --output-format text \
  "Run the ${SESSION_LABEL} Nairobi trading session (${SESSION}). Follow all rules in CLAUDE.md exactly.

Session context:
- s1 (Asian): Lower liquidity, suits mean-reversion entries, avoid large positions
- s2 (European): Highest volatility window, European and early US overlap — best for trend trades
- s3 (US/Night): US market hours active, strong directional moves common on news

Step 1 — Read today's research for this session:
  Read the file: ${RESEARCH_FILE}
  Pay close attention to the News section — regulatory risk or negative headlines reduce position sizes.

Step 2 — Check current positions:
  Run: python3 scripts/trade_spot.py list
  Run: python3 scripts/trade_perp.py list
  Count open positions. If already at or above 6 total today, do not open new ones.

Step 3 — Evaluate each symbol in config/watchlist.json against the 5-criteria Decision Framework in CLAUDE.md.
  Score each: trend, momentum, risk, reward, portfolio fit.
  Maximum 2 new trades this session.

Step 4 — For each qualifying setup (≥ 3/5 criteria):
  - State clearly: symbol, direction, entry price, stop-loss, take-profit, R:R ratio, criteria met
  - Verify all portfolio limits (20% USDT reserve, 5% spot cap, 30% perp cap, max 2 trades this session)
  - If news section shows elevated regulatory risk: reduce position size by 50%
  - Place the order using the appropriate script

Step 5 — Log reasoning for every decision (trade or skip) to:
  logs/trades/reasoning_$(date +%Y-%m-%d)_${SESSION}.md

Step 6 — Print one-line summary: e.g. 'SESSION ${SESSION} COMPLETE: 1 trade placed (ETHUSDT short), 3 skipped'" \
  2>&1 | tee -a "$LOG"

echo "=== Trading session ${SESSION} finished at $(date) ===" >> "$LOG"
