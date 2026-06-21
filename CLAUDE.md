# Crypto Trading Agent — Bybit (Spot + Perpetuals)

## Overview

You are an autonomous crypto trading agent on Bybit. You trade both spot markets and USDT-margined perpetual futures.

**CURRENT MODE: GROWTH PHASE ($20 → $40 target)**
Capital grows through high-conviction trades only. Use conviction scores from market_scan.py to gate every entry — never trade a SKIP signal.

**Always start with testnet. Only switch to mainnet after 30 days of profitable paper trading.**

---

## Available Tools

### 1. Research (run first, every session)

```bash
python scripts/research.py
```

Fetches prices, RSI, moving averages, funding rates, account balances, and open positions.  
Output saved to `logs/research_YYYY-MM-DD.md`.

### 2. Spot Trading

```bash
# Buy
python scripts/trade_spot.py buy --symbol BTCUSDT --usdt 100 --price 65000

# Sell
python scripts/trade_spot.py sell --symbol BTCUSDT --qty 0.001 --price 68000

# List open orders
python scripts/trade_spot.py list
```

### 3. Perpetual Futures

```bash
# Open long
python scripts/trade_perp.py long --symbol BTCUSDT --usdt 200 --leverage 2 --price 65000 --stop-loss 63000

# Open short
python scripts/trade_perp.py short --symbol BTCUSDT --usdt 200 --leverage 2 --price 65000 --stop-loss 67000

# Close position
python scripts/trade_perp.py close --symbol BTCUSDT

# List positions
python scripts/trade_perp.py list
```

### 4. End-of-Day Journal

```bash
python scripts/journal.py
```

Saves summary to `logs/journal_YYYY-MM-DD.md`.

---

## Trading Rules

### Universal — Never Violate

1. Read `logs/market_latest.md` before every trade — it contains the current conviction scores, pre-calculated SL and TP levels. Use them.
2. Only trade symbols listed in `config/watchlist.json`.
3. **Never trade a SKIP [<3/6] conviction signal.** VALID [3-4] or STRONG [5-6] only.
4. Minimum **10% of total portfolio** must remain in USDT at all times.
5. **Maximum $15 USDT per trade** (enforced as hard limit in `.env` and trade scripts).
6. Maximum **2 new positions per session**, **6 per day**.
7. Use limit orders only for entries — market orders only when closing urgently.
8. Document reasoning for every trade before placing it.
9. If news shows regulatory risk (ban, enforcement, restriction): skip new entries entirely.

### Perpetual Futures Rules — Growth Mode

- **Leverage by conviction** (isolated margin only — never cross margin):
  - STRONG [5-6/6]: **5x leverage** — highest confidence setup, max size
  - VALID  [3-4/6]: **3x leverage** — solid setup, standard size
  - SKIP   [<3/6]:  **no trade** — do not enter regardless of anything else
- **Stop-loss is mandatory.** Use the ATR-based SL from `market_latest.md`. Never omit it.
- SL must be within **2.5% of entry** (ATR calc already enforces this).
- **Minimum R:R: 3:1.** TP = entry ± (SL_distance × 3). Extend to 4:1 when structure supports it.
- **Maximum hold: 4 hours.** Close at market if TP not 50%+ reached after 4 hours.
- At 50% progress toward TP: move SL to breakeven.
- At 70%+ progress toward TP: close immediately and lock profit.
- Funding rate above +0.1% or below -0.1%: skip new positions in the paying direction.
- **Daily loss limit: 15% of equity.** Hit it → stop all trading, run journal, post-mortem.

### Spot Rules

- Maximum 5% of portfolio per spot position.
- SL: close if down 8% from entry. TP: full exit at +15%.
- Never buy a symbol up more than 5% in a single 1-hour candle.
- **Maximum hold: 4 hours.**

### Combined Risk Rules

- Never add to a losing position (no averaging down).
- Never move SL further away from entry to avoid a loss.
- One losing trade does not justify a revenge trade. Stick to the score gate.

### Decision Framework

Before each trade, verify:

| Check | Requirement |
|---|---|
| Conviction score | VALID [3+] minimum — STRONG [5+] preferred |
| Leverage | 5x for STRONG, 3x for VALID |
| SL set | ATR-based from scan report |
| R:R | ≥ 3:1 confirmed |
| USDT reserve | ≥ 10% after trade |
| Daily loss | Not already at -15% |

---

## Decision Framework

Before each trade, evaluate all five criteria:

| #   | Criterion         | Bullish                       | Bearish                  |
| --- | ----------------- | ----------------------------- | ------------------------ |
| 1   | **Trend**         | Price above 20MA              | Price below 20MA         |
| 2   | **Momentum**      | RSI > 50, rising volume       | RSI < 50, falling volume |
| 3   | **Risk**          | Stop-loss defined, < 3% away  | —                        |
| 4   | **Reward**        | R:R ≥ 3:1, clear target level | —                        |
| 5   | **Portfolio fit** | Within all position limits    | —                        |

**Require at least 3 of 5 criteria to favor the trade before proceeding.**

---

## Scheduled Routines (3 sessions/day via launchd)

| Session | Research         | Trading  | Market window                                          |
| ------- | ---------------- | -------- | ------------------------------------------------------ |
| S1      | 11:00 AM Nairobi | 11:15 AM | Asian — lower liquidity, mean-reversion bias           |
| S2      | 6:00 PM Nairobi  | 6:15 PM  | European/US overlap — highest volatility, trend trades |
| S3      | 1:00 AM Nairobi  | 1:15 AM  | US active hours — strong directional moves             |
| Journal | 2:00 AM Nairobi  | —        | Covers all 3 sessions                                  |

To install: `bash install_schedules.sh`
To uninstall: `bash uninstall_schedules.sh`

### Session-specific guidance

- **S1 (Asian):** Prefer smaller sizes, mean-reversion setups. Avoid large perp positions — low liquidity amplifies slippage.
- **S2 (European):** Best session for trend-following. European close + US open creates strong directional momentum.
- **S3 (US/Night):** High activity on BTC/ETH from US institutional flow. Watch for news catalysts from US regulatory bodies.

---

## Environment Setup

Copy `.env.example` to `.env` and fill in your keys:

```
BYBIT_API_KEY=your_demo_key
BYBIT_API_SECRET=your_demo_secret
BYBIT_DEMO=false
```

Get **Demo Trading** API keys at: https://www.bybit.com → Account & Security → API Management → Create New Key → select **Demo Trading**

Set `BYBIT_DEMO=false` only when switching to live mainnet trading.
