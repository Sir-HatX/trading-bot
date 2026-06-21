#!/bin/bash
# Uninstall all trading bot launchd schedules

set -euo pipefail

PLIST_DIR="$HOME/Library/LaunchAgents"

ALL_PLISTS=(
  "com.tradingbot.market_scan"
  "com.tradingbot.news_update"
  "com.tradingbot.journal"
  "com.tradingbot.research"
  "com.tradingbot.trading"
  "com.tradingbot.research.s2"
  "com.tradingbot.trading.s2"
  "com.tradingbot.research.s3"
  "com.tradingbot.trading.s3"
)

echo "Removing all trading bot schedules..."
for label in "${ALL_PLISTS[@]}"; do
  dst="$PLIST_DIR/$label.plist"
  [ -f "$dst" ] && launchctl unload "$dst" 2>/dev/null && rm -f "$dst" && echo "  removed: $label" || true
done
echo "Done."
