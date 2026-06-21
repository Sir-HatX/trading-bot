# 🤖 Bybit Trading Bot

An autonomous crypto trading agent for **Bybit spot and USDT-margined perpetual futures**. Scans markets every 30 minutes, scores setups using a 7-point conviction system, and fires Claude to place trades only when high-quality signals are detected.

> **Growth Mode** — $20 → $200 target via high-conviction compounding. Testnet first, mainnet only after 30 days of profitable paper trading.

---

## ✨ Features

- 📊 **Candlestick pattern recognition** — Pin Bar, Engulfing, Doji, Morning/Evening Star, Inside Bar (from The Candlestick Trading Bible)
- 🎯 **7-point conviction scoring** — RSI + MA cross + trend + ADX + pattern + funding rate
- 📈 **ADX filter** — blocks all entries in choppy markets (ADX < 20), no false signals
- 🔔 **Telegram alerts** — real-time notifications for signals, trade opens, closes, and daily summary
- ⚡ **Dynamic leverage** — 5x on STRONG [5-7/7], 3x on VALID [3-4/7], no trade on SKIP
- 🛡️ **ATR-based stop-loss** — 1.2× ATR, capped at 2.5%, floored at 0.4%
- 🕐 **launchd scheduler** — 3 daily sessions + 2-hour news refresh + 2AM journal (macOS native, no cron)
- 📰 **News gate** — skips new entries if regulatory risk is detected in RSS feeds
- 📓 **Auto-journaling** — end-of-day trade review written to `logs/`

---

## 🏗️ Architecture

```
trading-bot/
├── scripts/
│   ├── market_scan.py      # Core scanner — indicators, scoring, signal output
│   ├── trade_perp.py       # Perpetual futures (long/short/close/modify/list)
│   ├── trade_spot.py       # Spot buy/sell
│   ├── research.py         # Account balances, positions, funding rates
│   ├── journal.py          # End-of-day P&L summary
│   ├── fetch_news.py       # RSS news cache (regulatory risk gate)
│   ├── notify.py           # Telegram notifications
│   ├── monitor.py          # Terminal dashboard (live bot state)
│   └── run_market_scan.sh  # Orchestrator: scan → Claude → trade
├── config/
│   └── watchlist.json      # Symbols, allocation limits, reserve %
├── launchd/                # macOS launchd plists for scheduling
├── routines/               # Claude session prompts (research, trading, journal)
├── logs/                   # Trade logs, scan reports, news cache (git-ignored)
├── .env.example            # Environment variable template
├── install_schedules.sh    # One-command scheduler setup
└── uninstall_schedules.sh  # Remove all launchd jobs
```

---

## 🚀 Quick Start

### 1️⃣ Clone and install dependencies

```bash
git clone https://github.com/YOUR_USERNAME/trading-bot.git
cd trading-bot

python3 -m venv tbot
source tbot/bin/activate
pip install -r requirements.txt
```

### 2️⃣ Configure environment

```bash
cp .env.example .env
```

Edit `.env` with your credentials:

```env
BYBIT_API_KEY=your_api_key_here
BYBIT_API_SECRET=your_api_secret_here   # or leave blank if using RSA
BYBIT_PRIVATE_KEY_PATH=bybit_private.pem  # optional RSA key path
BYBIT_DEMO=true                          # start on demo/testnet!
MAX_TRADE_USDT=15                        # hard cap per trade
TELEGRAM_BOT_TOKEN=                      # optional — see Telegram setup below
TELEGRAM_CHAT_ID=                        # optional
```

> 🔑 **Get Demo API keys:** Bybit → Account & Security → API Management → Create New Key → select **Demo Trading**

### 3️⃣ Activate the virtual environment

```bash
source tbot/bin/activate
```

Run this in every new terminal session, or add it to your shell profile.

---

## 📡 Telegram Alerts (optional)

Get real-time trade signals and P&L updates on your phone:

1. Message **@BotFather** on Telegram → `/newbot` → copy the token
2. Message **@userinfobot** → copy your chat ID (a number)
3. Add both to `.env`
4. Test the connection:

```bash
python3 scripts/notify.py
```

You should receive: *"✅ Telegram notifications are working."*

---

## 🔧 Manual Commands

### Research (run first every session)

```bash
python3 scripts/research.py
```

Fetches prices, RSI, moving averages, funding rates, account balances, and open positions. Output saved to `logs/research_YYYY-MM-DD.md`.

### Market scan

```bash
python3 scripts/market_scan.py
```

Scans all watchlist symbols. Saves signals to `logs/market_latest.md`. Exit code `0` = signals found, `2` = no signals.

### Perpetual futures

```bash
# Open long — STRONG signal (5x leverage)
python3 scripts/trade_perp.py long --symbol ETHUSDT --usdt 15 --leverage 5 --price 3500 --stop-loss 3430 --take-profit 3710

# Open short — VALID signal (3x leverage)
python3 scripts/trade_perp.py short --symbol SOLUSDT --usdt 15 --leverage 3 --price 145 --stop-loss 148.50 --take-profit 134.50

# Move stop-loss to breakeven (when 50% to TP)
python3 scripts/trade_perp.py modify --symbol ETHUSDT --stop-loss 3500

# Close position at market
python3 scripts/trade_perp.py close --symbol ETHUSDT

# List open positions
python3 scripts/trade_perp.py list
```

### Spot trading

```bash
# Buy
python3 scripts/trade_spot.py buy --symbol BTCUSDT --usdt 10 --price 65000

# Sell
python3 scripts/trade_spot.py sell --symbol BTCUSDT --qty 0.00015 --price 68000

# List open orders
python3 scripts/trade_spot.py list
```

### End-of-day journal

```bash
python3 scripts/journal.py
```

---

## 🕐 Automated Scheduling (macOS launchd)

The bot runs fully automated via macOS launchd — no cron, no manual intervention.

### Install

```bash
bash install_schedules.sh
```

### What runs automatically

| Schedule | What it does |
|---|---|
| Every 30 min | Market scan → Claude fires only if VALID/STRONG signals found |
| Every 2 hours | News RSS cache refresh (regulatory risk gate) |
| 2:00 AM daily | End-of-day journal (P&L, trade review) |

### Verify it's running

```bash
launchctl list | grep tradingbot
```

### Watch live logs

```bash
tail -f logs/run_scan_*.log
```

### Live dashboard

```bash
python3 scripts/monitor.py
```

### Uninstall

```bash
bash uninstall_schedules.sh
```

---

## 🎯 Conviction Scoring System

Every symbol is scored 0–7 before a trade decision is made:

| Points | Source |
|---|---|
| +1 | RSI in signal direction (oversold for long, overbought for short) |
| +1 | Price crossed MA20 in signal direction (last 2 candles) |
| +1 | Trend aligned (price above MA20 → long; below → short) |
| +1 | ADX > 25 AND dominant DI matches direction |
| +1 | Single-candle pattern at MA (pin bar or engulfing) |
| +2 | Multi-candle pattern at MA (morning/evening star, inside bar) |
| +1 | Funding rate favours direction (perp only) |

| Rating | Score | Leverage | Action |
|---|---|---|---|
| 🟢 STRONG | 5–7/7 | **5x** | Trade with max size |
| 🟡 VALID | 3–4/7 | **3x** | Trade with standard size |
| 🔴 SKIP | < 3/7 | — | No trade, ever |

> ⚠️ ADX < 20 (choppy market) forces SKIP regardless of any other signals.

---

## 🛡️ Risk Management

| Rule | Value |
|---|---|
| Max trade size | **$15 USDT** (hard-coded in `.env`) |
| Max positions | 2 new per scan cycle, 6 per day |
| USDT reserve | Minimum **10%** of portfolio at all times |
| Daily loss limit | **15%** of equity — hit it → stop all trading |
| Stop-loss | ATR-based, 1.2× ATR, max 2.5% from entry — **mandatory** |
| Minimum R:R | **3:1** (TP = entry ± SL distance × 3) |
| Max hold time | **4 hours** — close at market if TP not 50%+ reached |
| Breakeven trail | Move SL to entry when 50% toward TP |
| Profit lock | Close immediately when 70%+ toward TP |
| Funding gate | Skip if funding rate > 0.1% in paying direction |
| Leverage | Isolated margin only — never cross margin |

---

## 👁️ Watchlist

```json
Spot:  BTCUSDT  ETHUSDT  SOLUSDT  XRPUSDT
Perp:  ETHUSDT  SOLUSDT  XRPUSDT  BNBUSDT
```

Edit `config/watchlist.json` to add or remove symbols.

> 📝 BTC excluded from perps at Phase 1 — minimum notional too high for sub-$50 accounts.

---

## 🔐 Security

- **Never commit `.env`** — it's in `.gitignore`
- **Never commit `*.pem`** — RSA private key, also git-ignored
- API key should have **Trade permissions only** — no withdrawal permissions
- `logs/` is git-ignored — contains personal financial data
- Start with `BYBIT_DEMO=true` and only set `false` after 30 days of profitable paper trading

---

## 📦 Dependencies

| Package | Purpose |
|---|---|
| `pybit >= 5.8.0` | Bybit Unified Trading API v5 |
| `pandas >= 2.0.0` | OHLCV data, indicator calculations |
| `python-dotenv >= 1.0.0` | `.env` loading |
| `feedparser >= 6.0.0` | RSS news parsing |
| `requests >= 2.31.0` | Telegram API calls |
| `rich >= 13.0.0` | Terminal dashboard formatting |

---

## 📄 License

Personal use only. Not financial advice. Trade at your own risk.
