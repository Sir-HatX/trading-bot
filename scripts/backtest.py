#!/usr/bin/env python3
"""
Backtest simulator — replays the current strategy on real Bybit historical data.
No trades are placed. Shows what would have happened trade-by-trade.

Usage:
  python3 scripts/backtest.py              # all perp symbols, last 30 days
  python3 scripts/backtest.py --days 60
  python3 scripts/backtest.py --symbol ETHUSDT --days 45

Output:
  logs/backtest_YYYY-MM-DD_HH-MM.md
"""
import argparse
import math
import os
import sys
import warnings
warnings.filterwarnings("ignore", module=r"urllib3")

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from pybit.unified_trading import HTTP
from dotenv import load_dotenv

load_dotenv()
PROJECT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_DIR / "scripts"))

# Re-use scoring logic from market_scan — avoids duplicating indicator code
from market_scan import (
    score_setup, calc_sl_tp,
    _calc_rsi, _calc_ma, _calc_atr, _recently_crossed_ma,
)

# ── Bybit session ──────────────────────────────────────────────────────────
_kp      = os.getenv("BYBIT_PRIVATE_KEY_PATH")
_use_rsa = bool(_kp)
_secret  = Path(_kp).read_text().strip() if _use_rsa else os.getenv("BYBIT_API_SECRET", "")
session  = HTTP(
    demo=False, testnet=False,          # always use real data endpoint for backtests
    api_key=os.getenv("BYBIT_API_KEY", ""),
    api_secret=_secret,
    rsa_authentication=_use_rsa,
)

# ── Config — mirrors auto_trader.py rules ─────────────────────────────────
STARTING_EQUITY  = 20.0
TRADE_USDT       = 15.0
SCORE_STRONG     = 8
SCORE_VALID      = 8        # data-validated: 8/9 minimum
LEV_STRONG       = 5
LEV_VALID        = 3
MAX_SL_PCT       = 2.5
MIN_RR           = 2.9
TP_TRAIL_PCT     = 0.50     # trail SL to BE at 50%
TP_CLOSE_PCT     = 0.70     # close at 70%
TAKER_FEE        = 0.00055  # 0.055% per side (Bybit linear taker)

PERP_SYMBOLS = ["ETHUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT"]
WARMUP       = 200          # candles needed before first signal is valid


# ── Data fetching ─────────────────────────────────────────────────────────

def fetch_klines(symbol, interval, days_back, extra_days=0):
    """Fetch historical klines with backward pagination. Returns sorted DataFrame."""
    now_ms   = int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = now_ms - (days_back + extra_days) * 86_400_000
    cursor   = now_ms
    rows     = []

    while cursor > start_ms:
        resp  = session.get_kline(
            category="linear", symbol=symbol,
            interval=str(interval), limit=1000, end=cursor,
        )
        batch = resp["result"]["list"]
        if not batch:
            break
        for r in batch:
            if int(r[0]) >= start_ms:
                rows.append(r)
        oldest = int(batch[-1][0])
        if oldest <= start_ms:
            break
        cursor = oldest - 1

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows, columns=["timestamp","open","high","low","close","volume","turnover"])
    for c in ["open","high","low","close","volume"]:
        df[c] = pd.to_numeric(df[c])
    df["timestamp"] = pd.to_numeric(df["timestamp"])
    return df.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)


def htf_at(df_daily, df_weekly, ts_ms):
    """Return HTF bias dict for a point in time, or None if insufficient data."""
    d = df_daily[df_daily["timestamp"] <= ts_ms]
    w = df_weekly[df_weekly["timestamp"] <= ts_ms]
    if len(d) < 51 or len(w) < 21:
        return None
    daily_ma50   = d["close"].rolling(50).mean().iloc[-1]
    weekly_ma20  = w["close"].rolling(20).mean().iloc[-1]
    return {
        "weekly_bias":  "bullish" if w["close"].iloc[-1] > weekly_ma20 else "bearish",
        "weekly_px":     w["close"].iloc[-1],
        "weekly_ma":     weekly_ma20,
        "weekly_rsi":    50,
        "daily_bias":   "bullish" if d["close"].iloc[-1] > daily_ma50 else "bearish",
        "daily_px":      d["close"].iloc[-1],
        "daily_ma50":    daily_ma50,
        "daily_ma200":   None,
        "daily_rsi":     50,
    }


# ── Position simulation ───────────────────────────────────────────────────

class SimPosition:
    def __init__(self, symbol, bias, score, leverage, entry, sl, tp, idx, ts):
        self.symbol   = symbol
        self.bias     = bias
        self.score    = score
        self.leverage = leverage
        self.entry    = entry
        self.sl       = sl
        self.tp       = tp
        self.idx      = idx        # entry candle index
        self.ts       = ts         # entry timestamp ms
        self.sl_moved = False      # has SL been trailed to breakeven?
        notional      = TRADE_USDT * leverage
        self.qty      = notional / entry

    def update(self, candle, cidx):
        """Apply position management rules, then check for exit.
        Returns (exit_price, reason) or (None, None) if still open."""
        high  = candle["high"]
        low   = candle["low"]
        close = candle["close"]
        mark  = close      # use close as mark price approximation

        # Progress toward TP
        total_dist = abs(self.tp - self.entry)
        toward_tp  = (mark - self.entry) if self.bias == "long" else (self.entry - mark)
        progress   = max(0.0, toward_tp) / total_dist if total_dist > 0 else 0.0

        # Trail SL to breakeven at 50%
        if progress >= TP_TRAIL_PCT and not self.sl_moved:
            self.sl       = self.entry
            self.sl_moved = True

        # Close at 70%+ toward TP
        if progress >= TP_CLOSE_PCT:
            exit_px = mark
            return exit_px, f"profit lock ({progress*100:.0f}% TP)"

        # Check SL/TP on this candle
        if self.bias == "long":
            sl_hit = low  <= self.sl
            tp_hit = high >= self.tp
        else:
            sl_hit = high >= self.sl
            tp_hit = low  <= self.tp

        if sl_hit and tp_hit:       # both in same candle — assume SL (worst case)
            return self.sl, "SL (same-candle)"
        if tp_hit:
            return self.tp, "TP"
        if sl_hit:
            return self.sl, "SL"

        return None, None   # no time exit — hold until SL or TP

    def pnl(self, exit_price):
        notional = self.qty * self.entry
        gross = ((exit_price - self.entry) if self.bias == "long"
                 else (self.entry - exit_price)) * self.qty
        fees  = notional * TAKER_FEE * 2   # entry + exit taker
        return round(gross - fees, 4)


# ── Core backtest loop (global 1-position limit — mirrors Phase 1 rules) ──

def backtest_all(symbols, data):
    """
    Walk a unified 1H timeline across all symbols.
    At each candle: manage any open position, then scan all symbols for the
    best signal and take the top-scored one (1 position at a time, like Phase 1).

    data: dict of sym → {"1h": df, "daily": df, "weekly": df}
    """
    # Build unified sorted timeline from the intersection of all symbol timestamps
    ts_sets = [set(data[s]["1h"]["timestamp"].tolist()) for s in symbols]
    timeline = sorted(set.intersection(*ts_sets))

    # Build per-symbol index maps for O(1) row lookup
    idx_map = {}   # sym → {ts_ms: iloc_index}
    for sym in symbols:
        df = data[sym]["1h"]
        idx_map[sym] = {int(row["timestamp"]): i
                        for i, row in df.iterrows()}

    trades   = []
    position = None  # ONE global position across all symbols

    for step, ts_ms in enumerate(timeline):
        if step < WARMUP:
            continue

        # ── Manage open position ──────────────────────────────────────────
        if position:
            sym  = position.symbol
            cidx = idx_map[sym].get(ts_ms)
            if cidx is None:
                continue
            candle  = data[sym]["1h"].iloc[cidx]
            exit_px, reason = position.update(candle, cidx)
            if exit_px:
                trades.append({
                    "symbol":   sym,
                    "bias":     position.bias,
                    "score":    position.score,
                    "leverage": position.leverage,
                    "entry":    position.entry,
                    "exit":     round(exit_px, 6),
                    "sl":       position.sl,
                    "tp":       position.tp,
                    "pnl":      position.pnl(exit_px),
                    "reason":   reason,
                    "entry_ts": position.ts,
                    "exit_ts":  ts_ms,
                    "hold_h":   cidx - position.idx,
                })
                position = None
            continue   # don't look for new entries while one is open

        # ── Scan all symbols, pick best signal ────────────────────────────
        best_signal = None

        for sym in symbols:
            cidx = idx_map[sym].get(ts_ms)
            if cidx is None or cidx < WARMUP or cidx + 1 >= len(data[sym]["1h"]):
                continue

            df_1h = data[sym]["1h"]
            window = df_1h.iloc[cidx - WARMUP:cidx].copy().reset_index(drop=True)

            price   = float(window["close"].iloc[-1])
            rsi     = _calc_rsi(window["close"])
            ma20    = _calc_ma(window["close"])
            atr     = _calc_atr(window)
            crossed = _recently_crossed_ma(window)
            htf     = htf_at(data[sym]["daily"], data[sym]["weekly"], ts_ms)

            ls, ss, lw, sw, pats, adx_data, _ = score_setup(
                rsi, price, ma20, crossed, 0, window, "linear", htf)

            score = max(ls, ss)
            if score < SCORE_VALID:
                continue

            bias = "long" if ls >= ss else "short"

            # HTF alignment gate: both weekly AND daily must agree with direction
            if htf is None:
                continue
            htf_ok = (
                (bias == "long"  and htf["weekly_bias"] == "bullish"
                                 and htf["daily_bias"]  == "bullish") or
                (bias == "short" and htf["weekly_bias"] == "bearish"
                                 and htf["daily_bias"]  == "bearish")
            )
            if not htf_ok:
                continue

            sl, tp, sl_pct = calc_sl_tp(price, bias, atr)

            if sl_pct > MAX_SL_PCT:
                continue
            sl_dist = abs(price - sl)
            rr_dist = abs(tp - price)
            if sl_dist == 0 or rr_dist / sl_dist < MIN_RR:
                continue

            if best_signal is None or score > best_signal["score"]:
                next_candle = df_1h.iloc[cidx + 1]
                best_signal = {
                    "sym":      sym,
                    "score":    score,
                    "bias":     bias,
                    "leverage": LEV_STRONG if score >= SCORE_STRONG else LEV_VALID,
                    "entry":    float(next_candle["open"]),
                    "sl":       sl,
                    "tp":       tp,
                    "entry_ts": int(next_candle["timestamp"]),
                    "entry_idx": cidx + 1,
                }

        if best_signal:
            b = best_signal
            position = SimPosition(
                b["sym"], b["bias"], b["score"], b["leverage"],
                b["entry"], b["sl"], b["tp"], b["entry_idx"], b["entry_ts"],
            )

    # Force-close anything still open at end of data
    if position:
        sym  = position.symbol
        last = data[sym]["1h"].iloc[-1]
        pnl  = position.pnl(float(last["close"]))
        trades.append({
            "symbol":   sym, "bias": position.bias,
            "score":    position.score, "leverage": position.leverage,
            "entry":    position.entry, "exit": float(last["close"]),
            "sl":       position.sl,    "tp":   position.tp,
            "pnl":      pnl, "reason": "end of data",
            "entry_ts": position.ts,
            "exit_ts":  int(last["timestamp"]),
            "hold_h":   len(data[sym]["1h"]) - 1 - position.idx,
        })

    return trades


# ── Report ────────────────────────────────────────────────────────────────

def fmt_ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%m-%d %H:%M")


def build_report(all_trades, symbols, days):
    if not all_trades:
        return "No trades generated in this period.", 0.0

    all_trades = sorted(all_trades, key=lambda t: t["entry_ts"])

    equity = STARTING_EQUITY
    peak   = equity
    max_dd = 0.0
    wins   = losses = 0
    best   = worst  = 0.0

    lines = [
        f"# Backtest — last {days} days  ({', '.join(symbols)})",
        f"Start equity ${STARTING_EQUITY:.2f} | $15 margin per trade | "
        f"{TAKER_FEE*100:.3f}% taker fee × 2\n",
        f"{'#':<4} {'Date/Time':<14} {'Sym':<10} {'Dir':<6} {'Sc':<5} {'Lev':<5} "
        f"{'Entry':>10} {'Exit':>10} {'Hold':<6} {'PnL':>8}  {'Reason':<22} {'Equity':>8}",
        "─" * 104,
    ]

    by_symbol = {}
    for i, t in enumerate(all_trades, 1):
        equity += t["pnl"]
        peak    = max(peak, equity)
        dd      = (peak - equity) / peak * 100 if peak > 0 else 0
        max_dd  = max(max_dd, dd)

        if t["pnl"] > 0: wins  += 1
        else:             losses += 1
        best  = max(best,  t["pnl"])
        worst = min(worst, t["pnl"])

        sym = t["symbol"]
        by_symbol.setdefault(sym, {"trades": 0, "pnl": 0.0, "wins": 0})
        by_symbol[sym]["trades"] += 1
        by_symbol[sym]["pnl"]    += t["pnl"]
        by_symbol[sym]["wins"]   += 1 if t["pnl"] > 0 else 0

        pnl_tag = f"+${t['pnl']:.2f}" if t["pnl"] >= 0 else f"-${abs(t['pnl']):.2f}"
        lines.append(
            f"{i:<4} {fmt_ts(t['entry_ts']):<14} {sym:<10} {t['bias'].upper():<6} "
            f"{t['score']}/9{'':<2} {t['leverage']}x{'':<3} "
            f"${t['entry']:>9,.3f} ${t['exit']:>9,.3f} "
            f"{t['hold_h']}h{'':<4} {pnl_tag:>8}  {t['reason']:<22} ${equity:>7.2f}"
        )

    total_pnl = equity - STARTING_EQUITY
    wr = wins / (wins + losses) * 100 if (wins + losses) > 0 else 0
    avg = total_pnl / len(all_trades) if all_trades else 0

    lines += [
        "─" * 104,
        "",
        "## Summary",
        "",
        f"| Metric          | Value |",
        f"|-----------------|-------|",
        f"| Trades          | {len(all_trades)} ({wins}W / {losses}L) |",
        f"| Win rate        | {wr:.0f}% |",
        f"| Net PnL         | ${total_pnl:+.2f} |",
        f"| Return on equity| {total_pnl/STARTING_EQUITY*100:+.1f}% |",
        f"| End equity      | ${equity:.2f} (started ${STARTING_EQUITY:.2f}) |",
        f"| Best trade      | ${best:+.2f} |",
        f"| Worst trade     | ${worst:+.2f} |",
        f"| Avg per trade   | ${avg:+.2f} |",
        f"| Max drawdown    | {max_dd:.1f}% |",
        "",
        "## By Symbol",
        "",
        f"| Symbol | Trades | Wins | PnL |",
        f"|--------|--------|------|-----|",
    ]
    for sym, s in by_symbol.items():
        lines.append(f"| {sym} | {s['trades']} | {s['wins']} | ${s['pnl']:+.2f} |")

    lines += [
        "",
        "## Notes",
        "- Entry at open of candle AFTER signal fires (no look-ahead bias)",
        "- SL/TP checked on high/low of each 1H candle",
        "- If SL and TP both in same candle, SL assumed (conservative)",
        "- Fees: 0.055% taker × 2 (entry + exit), charged against equity",
        "- Funding rate impact NOT included",
        "- Phase 1 rule applied GLOBALLY: only 1 position at a time across all symbols",
        "- At each candle, all symbols are scanned and the highest-scored signal wins",
    ]

    return "\n".join(lines), total_pnl


# ── Main ──────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--days",   type=int,   default=30,   help="Days of history (default 30)")
    p.add_argument("--symbol", type=str,   default=None, help="Single symbol (default: all perp)")
    args = p.parse_args()

    symbols = [args.symbol.upper()] if args.symbol else PERP_SYMBOLS
    days    = args.days

    print(f"Backtest: {days} days | 1 global position | symbols: {', '.join(symbols)}")
    print(f"Equity: ${STARTING_EQUITY} | Margin: ${TRADE_USDT}/trade | "
          f"Fee: {TAKER_FEE*200:.3f}% round-trip\n")

    data = {}
    for sym in symbols:
        print(f"  {sym}: fetching...", end=" ", flush=True)
        df_1h    = fetch_klines(sym, "60", days, extra_days=WARMUP // 24 + 2)
        df_daily = fetch_klines(sym, "D",  days, extra_days=55)
        df_weekly= fetch_klines(sym, "W",  days, extra_days=150)
        print(f"{len(df_1h)} 1H  {len(df_daily)} D  {len(df_weekly)} W")
        if len(df_1h) < WARMUP + 10:
            print(f"    insufficient data — skipping {sym}")
            continue
        data[sym] = {"1h": df_1h, "daily": df_daily, "weekly": df_weekly}

    if not data:
        print("No usable data.")
        return

    print(f"\nRunning unified backtest across {len(data)} symbol(s)...")
    all_trades = backtest_all(list(data.keys()), data)

    report, total_pnl = build_report(all_trades, list(data.keys()), days)
    print("\n" + report)

    ts       = datetime.now().strftime("%Y-%m-%d_%H-%M")
    out_path = PROJECT_DIR / "logs" / f"backtest_{ts}.md"
    out_path.write_text(report)
    print(f"\nSaved → {out_path}")


if __name__ == "__main__":
    main()
