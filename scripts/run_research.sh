#!/bin/bash
# Research routine — called by launchd with session arg: s1, s2, or s3
# s1 = Asian session    11:00 AM Nairobi (08:00 UTC)
# s2 = European session  6:00 PM Nairobi (15:00 UTC)
# s3 = US/Night session  1:00 AM Nairobi (22:00 UTC)

set -euo pipefail

SESSION=${1:-s1}
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

set -a; source .env; set +a

LOG="logs/run_research_${SESSION}_$(date +%Y-%m-%d).log"
RESEARCH_FILE="logs/research_$(date +%Y-%m-%d)_${SESSION}.md"

echo "=== Research ${SESSION} started at $(date) ===" >> "$LOG"

/opt/homebrew/bin/claude \
  --print \
  --dangerously-skip-permissions \
  --output-format text \
  "Run the research script for trading session ${SESSION} and summarize findings.

1. Run: python3 scripts/research.py --session ${SESSION}
2. Read the output carefully.
3. Write a concise summary (3-5 sentences) at the TOP of ${RESEARCH_FILE} covering:
   - Overall market conditions (bullish / bearish / mixed)
   - Any symbols showing actionable setups (oversold, overbought, strong trend)
   - Key news themes: any regulatory risk or positive catalysts from the news section
   - Current portfolio health: USDT reserve % and any open positions
   - Whether conditions are favorable for trading in this session or if staying flat is prudent
4. Print 'RESEARCH COMPLETE' when done." \
  2>&1 | tee -a "$LOG"

echo "=== Research ${SESSION} finished at $(date) ===" >> "$LOG"
