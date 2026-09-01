# Crypto Trading Bot — Bybit (Spot + Perpetuals)

## Architecture

**The bot is fully autonomous. Claude is NOT part of the automated trading loop.**

```
monitor.py (always running)
  └── every 30 min → run_market_scan.sh
        ├── market_scan.py   — multi-timeframe scan (Weekly/Daily/1H), writes signals JSON
        └── auto_trader.py   — reads signals, manages positions, places trades

  └── every 2 hrs  → run_news_update.sh → fetch_news.py
  └── daily 2 AM   → run_journal.sh     → journal_auto.py
```

**Claude's role:** Ad-hoc review only. Run `python monitor.py`, let it trade, then ask Claude to evaluate `logs/auto_trader_*.log`, `logs/journal_*.md`, or open positions as needed.

---

## Starting the Bot

```bash
python3 scripts/monitor.py
```

That's it. Everything else is automatic.

---

## Conviction Scoring (0–9)

`market_scan.py` scores each symbol on **9 criteria** across three timeframes:

| # | Criterion | Source |
|---|-----------|--------|
| 1 | Weekly trend (price vs weekly MA20) | Weekly candles (52 bars = 1 year) |
| 2 | Daily trend (price vs daily MA50) | Daily candles (200 bars) |
| 3 | RSI direction (oversold/overbought) | 1H |
| 4 | MA20 cross direction | 1H |
| 5 | MA trend alignment | 1H |
| 6 | ADX DI direction (when ADX ≥ 25) | 1H |
| 7 | Funding rate direction | Perp only |
| 8-9 | Candlestick pattern (+1 or +2) | 1H |

**ADX < 20 → ADX gate FAIL → all scores zeroed (choppy market, skip)**

| Score | Label | Leverage | Action |
|-------|-------|----------|--------|
| ≥7/9 | STRONG | 5× | auto_trader enters |
| 4-6/9 | VALID | 3× | auto_trader enters |
| <4/9 | SKIP | — | no trade |

---

## Automated Rules (implemented in auto_trader.py)

### Position Management (every 30 min scan)

| Check | Condition | Action |
|-------|-----------|--------|
| A | No SL set | Emergency close at market |
| B | ≥70% toward TP | Close and lock profit |
| C | ≥50% toward TP | Trail SL to breakeven |
| D | >24h open AND <50% to TP | If profitable: close and lock it in. If negative: bracket SL+TP tightly around entry (breakeven trap) instead of closing at a loss |

### Entry Gates (all must pass)

| Gate | Requirement |
|------|-------------|
| Conviction | ≥4/9 (VALID minimum) |
| Funding rate | <0.1% in paying direction |
| No duplicate | Symbol not already open |
| SL distance | ≤2.5% from entry |
| R:R | ≥3:1 |
| USDT reserve | ≥10% of equity remaining after trade |
| Daily loss | Not at −15% of equity |
| Daily count | <6 trades today |
| Session count | <2 trades this scan cycle |
| Phase 1 | <$50 equity → max 2 concurrent positions (still gated by USDT reserve ≥10%) |
| Regulatory risk | No ban/enforcement keywords in news |

### Trade Sizing

- **Always $15 USDT margin per trade**
- STRONG → 5× = $75 notional
- VALID  → 3× = $45 notional
- Limit orders for entries, market orders for closes

---

## Logs

| File | Contents |
|------|----------|
| `logs/market_latest.md` | Human-readable scan report |
| `logs/market_signals.json` | Machine-readable signals (for auto_trader) |
| `logs/indicators/HH-MM.log` | Per-symbol indicator PASS/FAIL detail |
| `logs/auto_trader_*.log` | Full trade decision log with gate checks |
| `logs/trades/perp_*.md` | Trade entries |
| `logs/journal_*.md` | Daily journal (auto-generated) |
| `logs/bot_state.json` | Current bot phase (read by monitor.py) |

---

## Manual Commands (ad-hoc use only)

```bash
# Review what the bot decided in the last scan
cat logs/auto_trader_$(date +%Y-%m-%d)_*.log | tail -50

# Check indicator details for last scan
cat logs/indicators/$(ls logs/indicators/ | tail -1)

# List open positions
python3 scripts/trade_perp.py list

# Manual close (override)
python3 scripts/trade_perp.py --yes close --symbol ETHUSDT

# Manual SL/TP update
python3 scripts/trade_perp.py --yes modify --symbol ETHUSDT --stop-loss 3100 --take-profit 3400
```

---

## Scheduled Routines

| Time (Nairobi) | Task |
|----------------|------|
| Every 30 min | Market scan + auto trading |
| Every 2 hours | News update |
| 2:00 AM | Daily journal |

---

## Environment Setup

```bash
cp .env.example .env
# Fill in BYBIT_API_KEY, BYBIT_API_SECRET
# Set SLACK_WEBHOOK_URL for trade alerts
# Set BYBIT_DEMO=true for paper trading (default)
```

Get Demo API keys: Bybit → Account & Security → API Management → Create New Key → Demo Trading

Set `BYBIT_DEMO=false` only after 30 days of profitable demo trading.
