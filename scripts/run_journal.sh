#!/bin/bash
# End-of-day journal — runs at 2:00 AM Nairobi (23:00 UTC)
# Covers all three sessions from the past 24 hours

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

set -a; source .env; set +a

TODAY=$(date +%Y-%m-%d)
YESTERDAY=$(date -v-1d +%Y-%m-%d 2>/dev/null || date -d "yesterday" +%Y-%m-%d)
LOG="logs/run_journal_${TODAY}.log"

# Collect all research files from the last 24 hours (s1/s2 from yesterday, s3 from today)
RESEARCH_FILES=""
for DATE in "$YESTERDAY" "$TODAY"; do
  for SESSION in s1 s2 s3; do
    F="logs/research_${DATE}_${SESSION}.md"
    [ -f "$F" ] && RESEARCH_FILES="${RESEARCH_FILES} ${F}"
  done
done

echo "=== Journal run started at $(date) ===" >> "$LOG"
echo "Research files found:${RESEARCH_FILES}" >> "$LOG"

/opt/homebrew/bin/claude \
  --print \
  --dangerously-skip-permissions \
  --output-format text \
  "Generate the end-of-day trading journal covering all sessions from the past 24 hours.

Step 1 — Run the journal script:
  python3 scripts/journal.py

Step 2 — Read all available session research files from the last 24 hours:$(echo "$RESEARCH_FILES" | tr ' ' '\n' | sed 's/^/  /')

Step 3 — Review all open perp positions:
  python3 scripts/trade_perp.py list
  For any position in profit with remaining R:R below 1:1, flag it for review.

Step 4 — Read today's trade reasoning logs if they exist:
  logs/trades/reasoning_${TODAY}_s1.md
  logs/trades/reasoning_${TODAY}_s2.md
  logs/trades/reasoning_${TODAY}_s3.md
  logs/trades/reasoning_${YESTERDAY}_s3.md

Step 5 — Append a 'Reflections' section to logs/journal_${TODAY}.md answering:
  - How many sessions ran today, and what did each one decide?
  - What trades were placed and what was the outcome (PnL, filled/pending)?
  - Did every session follow all rules in CLAUDE.md? Flag any violations.
  - What worked? What should change?
  - Which symbols are worth watching tomorrow and why?
  - Was news a factor in any decisions today?

Step 6 — Print 'JOURNAL COMPLETE' when done." \
  2>&1 | tee -a "$LOG"

echo "=== Journal run finished at $(date) ===" >> "$LOG"
