#!/bin/bash
# Install trading bot schedules: 30-min market scan + 2-hr news + 2AM journal
# Run: bash install_schedules.sh

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLIST_DIR="$HOME/Library/LaunchAgents"

# ── Unload old 3-session plists if present ─────────────────────────────────
OLD_PLISTS=(
  "com.tradingbot.research"
  "com.tradingbot.trading"
  "com.tradingbot.research.s2"
  "com.tradingbot.trading.s2"
  "com.tradingbot.research.s3"
  "com.tradingbot.trading.s3"
)
for label in "${OLD_PLISTS[@]}"; do
  dst="$PLIST_DIR/$label.plist"
  if [ -f "$dst" ]; then
    launchctl unload "$dst" 2>/dev/null || true
    rm -f "$dst"
    echo "  removed old: $label"
  fi
done

# ── Load new continuous plists ─────────────────────────────────────────────
NEW_PLISTS=(
  "com.tradingbot.market_scan"   # every 30 min  — Bybit scan + conditional Claude
  "com.tradingbot.news_update"   # every 2 hrs   — RSS news cache
  "com.tradingbot.journal"       # 2:00 AM daily — end-of-day journal
)

echo "Installing schedules..."
for label in "${NEW_PLISTS[@]}"; do
  src="$PROJECT_DIR/launchd/$label.plist"
  dst="$PLIST_DIR/$label.plist"
  launchctl unload "$dst" 2>/dev/null || true
  cp "$src" "$dst"
  launchctl load "$dst"
  echo "  ✓ $label"
done

echo ""
echo "Active schedules:"
echo "  Market scan  — every 30 min  (first run: NOW via RunAtLoad)"
echo "  News update  — every 2 hrs   (first run: NOW via RunAtLoad)"
echo "  Journal      — 2:00 AM daily (Nairobi)"
echo ""
echo "Claude fires only when market_scan.py detects signals (RSI/funding thresholds)."
echo "Max trades: 4/5 criteria required · 2 per scan · 6 per day · 1hr cooldown per symbol"
echo ""
echo "Verify: launchctl list | grep tradingbot"
echo "Watch:  tail -f logs/launchd_scan.log"
