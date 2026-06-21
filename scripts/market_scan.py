#!/usr/bin/env python3
"""
Fast Bybit-only market scan — runs every 30 min, no news fetching.
Saves to logs/market_latest.md and a timestamped archive.
Exit codes: 0 = signals found (Claude should evaluate), 2 = no signals (skip Claude).

CONVICTION SCORING (0–7):
  +1  RSI in signal direction (oversold → long, overbought → short)
  +1  Price crossed MA20 in signal direction (last 2 candles)
  +1  Trend aligned (price above MA20 → long, below → short)
  +1  ADX > 25 AND dominant DI matches direction (trending, not choppy)
  +1  Single-candle pattern at MA (pin bar or engulfing near MA)
  +2  Multi-candle pattern at MA (morning/evening star, inside bar)
  +1  Funding rate favours direction (perp only)

  STRONG [5-7] → 5x leverage — highest confidence, max size
  VALID  [3-4] → 3x leverage — good setup, standard size
  SKIP   [<3]  → no trade — ADX below 20 forces this regardless of other signals

Telegram alerts fire on STRONG signals and after every confirmed trade.
"""
import os
import sys
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from pybit.unified_trading import HTTP
from dotenv import load_dotenv
from notify import send, signal_alert

load_dotenv()

DEMO = os.getenv("BYBIT_DEMO", "true").lower() == "true"
_key_path = os.getenv("BYBIT_PRIVATE_KEY_PATH")
_use_rsa  = bool(_key_path)
_secret   = Path(_key_path).read_text().strip() if _use_rsa else os.getenv("BYBIT_API_SECRET", "")
session = HTTP(
    demo=DEMO,
    testnet=False,
    api_key=os.getenv("BYBIT_API_KEY", ""),
    api_secret=_secret,
    rsa_authentication=_use_rsa,
)

RSI_OVERSOLD       = 42
RSI_OVERBOUGHT     = 58
FUNDING_WARN       = 0.0005
POSITION_LOSS_WARN = 4
MA_CONFLUENCE_PCT  = 1.5   # within 1.5% of MA = near MA
ADX_TREND_MIN      = 25    # below this = choppy, skip new entries
ADX_STRONG_MIN     = 35    # above this = strong trend, extra confidence


# ── Indicators ────────────────────────────────────────────────────────────────

def load_watchlist():
    with open(Path("config/watchlist.json")) as f:
        return json.load(f)


def get_klines(category, symbol, interval="60", limit=60):
    resp = session.get_kline(category=category, symbol=symbol, interval=interval, limit=limit)
    rows = resp["result"]["list"]
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col])
    return df.sort_values("timestamp").reset_index(drop=True)


def calc_rsi(prices, period=14):
    delta    = prices.diff()
    gain     = delta.clip(lower=0)
    loss     = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs = avg_gain / avg_loss
    return (100 - (100 / (1 + rs))).iloc[-1]


def calc_ma(prices, period=20):
    return prices.rolling(period).mean().iloc[-1]


def calc_atr(df, period=14):
    """Average True Range for dynamic SL sizing."""
    h, l, pc = df["high"], df["low"], df["close"].shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(period).mean().iloc[-1]


def calc_adx(df, period=14):
    """
    Average Directional Index.
    Returns (adx, plus_di, minus_di).
    adx > 25 = trending market (patterns reliable).
    adx < 20 = choppy (patterns unreliable, skip entries).
    plus_di > minus_di = bullish trend dominant.
    minus_di > plus_di = bearish trend dominant.
    """
    h,  l,  pc = df["high"], df["low"], df["close"].shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)

    up   = h.diff()
    down = -l.diff()

    plus_dm  = up.where((up > down) & (up > 0),   0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)

    atr14      = tr.rolling(period).mean()
    plus_di14  = 100 * plus_dm.rolling(period).mean()  / (atr14 + 1e-10)
    minus_di14 = 100 * minus_dm.rolling(period).mean() / (atr14 + 1e-10)

    dx  = 100 * (plus_di14 - minus_di14).abs() / (plus_di14 + minus_di14 + 1e-10)
    adx = dx.rolling(period).mean()

    return round(adx.iloc[-1], 1), round(plus_di14.iloc[-1], 1), round(minus_di14.iloc[-1], 1)


def get_wallet():
    resp = session.get_wallet_balance(accountType="UNIFIED")
    return resp["result"]["list"][0]


def get_positions():
    resp = session.get_positions(category="linear", settleCoin="USDT")
    return [p for p in resp["result"]["list"] if float(p.get("size", 0)) > 0]


def get_ticker(category, symbol):
    resp = session.get_tickers(category=category, symbol=symbol)
    return resp["result"]["list"][0]


def recently_crossed_ma(df, period=20):
    if len(df) < period + 3:
        return False
    ma = df["close"].rolling(period).mean()
    prev_above = df["close"].iloc[-3] > ma.iloc[-3]
    curr_above = df["close"].iloc[-1] > ma.iloc[-1]
    return prev_above != curr_above


def signal_label(rsi, price, ma20):
    above = price > ma20
    if rsi < 35 and not above: return "OVERSOLD"
    if rsi > 65 and above:     return "OVERBOUGHT"
    if rsi > 50 and above:     return "BULLISH"
    if rsi < 50 and not above: return "BEARISH"
    return "NEUTRAL"


# ── Candlestick Pattern Detectors ─────────────────────────────────────────────
# iloc[-2] = last completed candle (iloc[-1] may still be forming on hourly chart)

def _near_ma(price, ma):
    return abs(price - ma) / ma * 100 < MA_CONFLUENCE_PCT


def detect_pin_bar(df, ma20):
    if len(df) < 4: return None
    c = df.iloc[-2]
    total = c["high"] - c["low"]
    if total < 1e-10: return None
    body       = abs(c["close"] - c["open"])
    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]
    if lower_wick >= total * 2/3 and body <= total / 3:
        return "BULLISH_PIN_BAR" + (" (near MA)" if _near_ma(c["close"], ma20) else "")
    if upper_wick >= total * 2/3 and body <= total / 3:
        return "BEARISH_PIN_BAR" + (" (near MA)" if _near_ma(c["close"], ma20) else "")
    return None


def detect_engulfing(df, ma20):
    if len(df) < 5: return None
    prev = df.iloc[-3]
    curr = df.iloc[-2]
    prev_bull = prev["close"] > prev["open"]
    curr_bull = curr["close"] > curr["open"]
    if not prev_bull and curr_bull:
        if curr["open"] <= prev["close"] and curr["close"] >= prev["open"]:
            return "BULLISH_ENGULFING" + (" (near MA)" if _near_ma(curr["close"], ma20) else "")
    if prev_bull and not curr_bull:
        if curr["open"] >= prev["close"] and curr["close"] <= prev["open"]:
            return "BEARISH_ENGULFING" + (" (near MA)" if _near_ma(curr["close"], ma20) else "")
    return None


def detect_doji(df):
    if len(df) < 4: return None
    c = df.iloc[-2]
    total = c["high"] - c["low"]
    if total < 1e-10: return None
    body       = abs(c["close"] - c["open"])
    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]
    if body / total > 0.1: return None
    if lower_wick >= total * 0.6 and upper_wick <= total * 0.1: return "DRAGONFLY_DOJI"
    if upper_wick >= total * 0.6 and lower_wick <= total * 0.1: return "GRAVESTONE_DOJI"
    return "DOJI"


def detect_morning_evening_star(df):
    if len(df) < 6: return None
    c0 = df.iloc[-4]
    c1 = df.iloc[-3]
    c2 = df.iloc[-2]
    c0_body  = abs(c0["close"] - c0["open"])
    c1_total = c1["high"] - c1["low"]
    c1_body  = abs(c1["close"] - c1["open"])
    if c1_total < 1e-10 or c0_body < 1e-10: return None
    if c1_body / c1_total > 0.3: return None
    c0_mid = (c0["open"] + c0["close"]) / 2
    if c0["close"] < c0["open"] and c2["close"] > c2["open"] and c2["close"] > c0_mid:
        return "MORNING_STAR"
    if c0["close"] > c0["open"] and c2["close"] < c2["open"] and c2["close"] < c0_mid:
        return "EVENING_STAR"
    return None


def detect_inside_bar(df):
    if len(df) < 5: return None
    mother = df.iloc[-3]
    inside = df.iloc[-2]
    if inside["high"] <= mother["high"] and inside["low"] >= mother["low"]:
        return "BULLISH_INSIDE_BAR" if mother["close"] < mother["open"] else "BEARISH_INSIDE_BAR"
    return None


# ── Conviction Scoring ────────────────────────────────────────────────────────

def score_setup(rsi, price, ma20, crossed_ma, funding, df, category):
    """
    Returns (long_score, short_score, long_reasons, short_reasons, patterns, adx_data).
    Max score is 7. STRONG=5-7, VALID=3-4, SKIP=<3.
    ADX < 20 forces score to 0 (choppy market, no entries).
    """
    lp, sp = 0, 0
    lw, sw = [], []

    # ADX filter — computed first, can veto everything
    adx, plus_di, minus_di = calc_adx(df)
    adx_data = (adx, plus_di, minus_di)

    if adx < 20:
        # Choppy market: patterns are noise, force skip
        return 0, 0, ["ADX choppy"], ["ADX choppy"], {}, adx_data

    # RSI direction (+1)
    if rsi < RSI_OVERSOLD:
        lp += 1; lw.append(f"RSI {rsi:.1f} oversold")
    if rsi > RSI_OVERBOUGHT:
        sp += 1; sw.append(f"RSI {rsi:.1f} overbought")

    # MA cross direction (+1)
    if crossed_ma:
        if price > ma20:
            lp += 1; lw.append("crossed MA20 upward")
        else:
            sp += 1; sw.append("crossed MA20 downward")

    # Trend alignment (+1)
    if price > ma20:
        lp += 1; lw.append("above MA20")
    else:
        sp += 1; sw.append("below MA20")

    # ADX trend confirmation (+1)
    # ADX > 25 = trending. Bonus point when DI direction matches signal direction.
    if adx >= ADX_TREND_MIN:
        if plus_di > minus_di:
            lp += 1; lw.append(f"ADX {adx} trending (+DI dominant)")
        else:
            sp += 1; sw.append(f"ADX {adx} trending (-DI dominant)")

    # Funding (perp only, +1)
    if category == "linear" and abs(funding) > FUNDING_WARN:
        if funding > 0:
            sp += 1; sw.append(f"funding {funding*100:+.4f}% favours short")
        else:
            lp += 1; lw.append(f"funding {funding*100:+.4f}% favours long")

    # Candlestick patterns
    patterns = {}
    for name, pat in [
        ("pin_bar",    detect_pin_bar(df, ma20)),
        ("engulfing",  detect_engulfing(df, ma20)),
        ("doji",       detect_doji(df)),
        ("star",       detect_morning_evening_star(df)),
        ("inside_bar", detect_inside_bar(df)),
    ]:
        if not pat:
            continue
        patterns[name] = pat
        at_ma    = "near MA" in pat
        is_multi = name in ("star", "inside_bar")
        pts = (2 if is_multi else (2 if at_ma else 1))

        if "BULLISH" in pat or pat == "MORNING_STAR" or pat == "DRAGONFLY_DOJI":
            lp += pts; lw.append(pat)
        elif "BEARISH" in pat or pat == "EVENING_STAR" or pat == "GRAVESTONE_DOJI":
            sp += pts; sw.append(pat)
        # Plain DOJI: no points, just noted

    return lp, sp, lw, sw, patterns, adx_data


def conviction_label(score):
    if score >= 5: return f"STRONG [{score}/7]"
    if score >= 3: return f"VALID [{score}/7]"
    return f"SKIP [{score}/7]"


def recommended_leverage(score):
    """Growth mode: STRONG=5x, VALID=3x. Hard cap in trade_perp.py."""
    if score >= 5: return 5
    if score >= 3: return 3
    return 1


# ── ATR-Based SL/TP Calculator ────────────────────────────────────────────────

def calc_sl_tp(price, bias, atr):
    """
    SL = 1.2× ATR, capped at 2.5% and floored at 0.4%.
    TP = 3:1 on SL distance (minimum — Claude may extend to 4:1 if structure supports).
    """
    sl_dist = atr * 1.2
    sl_dist = min(sl_dist, price * 0.025)
    sl_dist = max(sl_dist, price * 0.004)
    sl_pct  = sl_dist / price * 100

    if bias == "long":
        sl = price - sl_dist
        tp = price + sl_dist * 3
    else:
        sl = price + sl_dist
        tp = price - sl_dist * 3

    return round(sl, 4), round(tp, 4), round(sl_pct, 2)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    watchlist = load_watchlist()
    now       = datetime.now(timezone.utc)
    now_str   = now.strftime("%Y-%m-%d %H:%M UTC")
    signals   = []
    lines     = []

    lines.append(f"# Market Scan — {now_str}\n")

    # ── Account ───────────────────────────────────────────────────────────────
    wallet       = get_wallet()
    total_equity = float(wallet.get("totalEquity", 0))
    available    = float(wallet.get("totalAvailableBalance", 0))
    usdt_bal     = next((float(c["walletBalance"]) for c in wallet["coin"] if c["coin"] == "USDT"), 0.0)
    usdt_pct     = (usdt_bal / total_equity * 100) if total_equity > 0 else 0

    lines.append("## Account\n")
    lines.append(f"- Equity: ${total_equity:,.2f} | Available: ${available:,.2f} | USDT: {usdt_pct:.1f}%")
    if usdt_pct < 10:
        signals.append("RISK: USDT reserve below 10%")
        lines.append("- ALERT: USDT below 10% reserve — no new positions")
    lines.append("")

    # ── Open Positions ────────────────────────────────────────────────────────
    positions = get_positions()
    lines.append("## Open Positions\n")
    if positions:
        for p in positions:
            symbol    = p["symbol"]
            side      = p["side"]
            entry     = float(p["avgPrice"])
            mark      = float(p["markPrice"])
            pnl       = float(p.get("unrealisedPnl", 0))
            size      = float(p["size"])
            sl_str    = p.get("stopLoss", "")
            tp_str    = p.get("takeProfit", "")
            lev       = p.get("leverage", "1")
            notional  = entry * size
            direction = "Long" if side == "Buy" else "Short"
            pnl_pct   = pnl / notional * 100 if notional > 0 else 0

            lines.append(f"- {symbol} {direction} x{lev}: "
                         f"entry=${entry:,.4f} mark=${mark:,.4f} "
                         f"PnL=${pnl:+.2f} ({pnl_pct:+.2f}%)")

            if sl_str and sl_str != "0":
                sl = float(sl_str)
                sl_dist_pct = abs(mark - sl) / mark * 100
                sl_side = "below" if side == "Buy" else "above"
                lines.append(f"  SL: ${sl:,.4f} ({sl_dist_pct:.2f}% {sl_side} mark)")
                if sl_dist_pct < 0.5:
                    signals.append(f"POSITION ALERT: {symbol} SL only {sl_dist_pct:.2f}% away")
            else:
                lines.append("  SL: NOT SET ← MISSING STOP-LOSS")
                signals.append(f"POSITION ALERT: {symbol} no stop-loss — close or set SL immediately")

            if tp_str and tp_str != "0":
                tp = float(tp_str)
                total_move    = abs(tp - entry)
                current_move  = abs(mark - entry)
                progress_pct  = (current_move / total_move * 100) if total_move > 0 else 0
                remaining_pct = abs(tp - mark) / mark * 100
                if progress_pct >= 100:
                    lines.append(f"  TP: ${tp:,.4f} — HIT ({progress_pct:.0f}%) ← CLOSE NOW")
                    signals.append(f"POSITION {symbol}: TP HIT — close immediately")
                elif progress_pct >= 70:
                    lines.append(f"  TP: ${tp:,.4f} ({remaining_pct:.2f}% away | {progress_pct:.0f}%) ← CLOSE NOW (lock profit)")
                    signals.append(f"POSITION {symbol}: {progress_pct:.0f}% to TP — lock profit now")
                elif progress_pct >= 50:
                    lines.append(f"  TP: ${tp:,.4f} ({remaining_pct:.2f}% away | {progress_pct:.0f}%) ← TRAIL SL to breakeven")
                    signals.append(f"POSITION {symbol}: {progress_pct:.0f}% to TP — move SL to breakeven")
                else:
                    lines.append(f"  TP: ${tp:,.4f} ({remaining_pct:.2f}% away | {progress_pct:.0f}%)")
            else:
                lines.append("  TP: NOT SET ← MISSING TAKE-PROFIT")
                signals.append(f"POSITION ALERT: {symbol} no take-profit — set one now")

            if pnl < 0 and abs(pnl_pct) > POSITION_LOSS_WARN:
                signals.append(f"POSITION ALERT: {symbol} down {abs(pnl_pct):.1f}% — review SL")
                lines.append(f"  ALERT: losing {abs(pnl_pct):.1f}%")
    else:
        lines.append("No open positions.\n")
    lines.append("")

    # ── Spot Scan ─────────────────────────────────────────────────────────────
    lines.append("## Spot Signals\n")
    for symbol in watchlist.get("spot", []):
        try:
            t       = get_ticker("spot", symbol)
            price   = float(t["lastPrice"])
            change  = float(t["price24hPcnt"]) * 100
            df      = get_klines("spot", symbol)
            rsi     = calc_rsi(df["close"])
            ma20    = calc_ma(df["close"])
            atr     = calc_atr(df)
            label   = signal_label(rsi, price, ma20)
            crossed = recently_crossed_ma(df)

            ls, ss, lw, sw, pats, (adx, pdi, mdi) = score_setup(
                rsi, price, ma20, crossed, 0, df, "spot")
            best_score = max(ls, ss)
            best_bias  = "long" if ls >= ss else "short"
            best_why   = lw if ls >= ss else sw
            conv = conviction_label(best_score)
            lev  = recommended_leverage(best_score)
            adx_str = f"ADX {adx:.0f} (+DI {pdi:.0f}/-DI {mdi:.0f})"

            flag = ""
            if best_score >= 3:
                sl, tp, sl_pct = calc_sl_tp(price, best_bias, atr)
                signals.append(
                    f"SPOT {symbol}: {conv} {best_bias.upper()} "
                    f"entry≈{price:.4f} SL={sl} TP={tp} ({sl_pct:.2f}% risk) x{lev} | "
                    f"{', '.join(best_why)}"
                )
                flag = f" ← {conv} {best_bias.upper()} x{lev} SL={sl} TP={tp}"

            pat_str = " | ".join(pats.values()) if pats else ""
            lines.append(
                f"- {symbol}: ${price:,.4f} ({change:+.2f}%) | RSI {rsi:.1f} | "
                f"{adx_str} | ATR {atr:.4f} | {'above' if price > ma20 else 'below'} MA20 | {label}"
                + (f" | {pat_str}" if pat_str else "")
                + flag
            )
        except Exception as e:
            lines.append(f"- {symbol}: ERROR — {e}")
    lines.append("")

    # ── Perp Scan ─────────────────────────────────────────────────────────────
    lines.append("## Perp Signals\n")
    for symbol in watchlist.get("perp", []):
        try:
            t       = get_ticker("linear", symbol)
            price   = float(t["lastPrice"])
            change  = float(t["price24hPcnt"]) * 100
            funding = float(t.get("fundingRate", 0))
            df      = get_klines("linear", symbol)
            rsi     = calc_rsi(df["close"])
            ma20    = calc_ma(df["close"])
            atr     = calc_atr(df)
            label   = signal_label(rsi, price, ma20)
            crossed = recently_crossed_ma(df)

            ls, ss, lw, sw, pats, (adx, pdi, mdi) = score_setup(
                rsi, price, ma20, crossed, funding, df, "linear")
            best_score = max(ls, ss)
            best_bias  = "long" if ls >= ss else "short"
            best_why   = lw if ls >= ss else sw
            conv = conviction_label(best_score)
            lev  = recommended_leverage(best_score)
            adx_str = f"ADX {adx:.0f} (+DI {pdi:.0f}/-DI {mdi:.0f})"

            flag = ""
            if best_score >= 3:
                sl, tp, sl_pct = calc_sl_tp(price, best_bias, atr)
                signals.append(
                    f"PERP {symbol}: {conv} {best_bias.upper()} "
                    f"entry≈{price:.4f} SL={sl} TP={tp} ({sl_pct:.2f}% risk) x{lev} | "
                    f"{', '.join(best_why)}"
                )
                flag = f" ← {conv} {best_bias.upper()} x{lev} | SL={sl} TP={tp}"

            if abs(funding) > FUNDING_WARN:
                flag += f" ← FUNDING {funding*100:+.4f}%"

            pat_str = " | ".join(pats.values()) if pats else ""
            lines.append(
                f"- {symbol}: ${price:,.4f} ({change:+.2f}%) | RSI {rsi:.1f} | "
                f"funding {funding*100:+.4f}% | {adx_str} | ATR {atr:.4f} | {label}"
                + (f" | {pat_str}" if pat_str else "")
                + flag
            )
        except Exception as e:
            lines.append(f"- {symbol}: ERROR — {e}")
    lines.append("")

    # ── Signal Summary ────────────────────────────────────────────────────────
    invoke  = bool(signals) or bool(positions)
    strong  = [s for s in signals if "STRONG" in s]
    valid   = [s for s in signals if "VALID"  in s and "STRONG" not in s]
    alerts  = [s for s in signals if "STRONG" not in s and "VALID" not in s]

    lines.append("## Signal Summary\n")
    if strong:
        lines.append(f"**{len(strong)} STRONG [5-7/7] — 5x leverage, $15 margin:**\n")
        for s in strong: lines.append(f"- {s}")
        lines.append("")
    if valid:
        lines.append(f"**{len(valid)} VALID [3-4/7] — 3x leverage, $15 margin:**\n")
        for s in valid: lines.append(f"- {s}")
        lines.append("")
    if alerts:
        lines.append("**Position alerts:**\n")
        for s in alerts: lines.append(f"- {s}")
        lines.append("")
    if not signals and not positions:
        lines.append("**No signals. No open positions. Skipping Claude.**")

    # ── Rules reminder ────────────────────────────────────────────────────────
    lines.append("## Active Rules — Growth Mode\n")
    lines.append("- STRONG [5-6]: $15 margin, 5x leverage → $75 notional")
    lines.append("- VALID  [3-4]: $15 margin, 3x leverage → $45 notional")
    lines.append("- SKIP   [<3]:  no trade regardless of other indicators")
    lines.append("- SL = ATR-based (shown above). TP = 3:1 minimum.")
    lines.append("- Max hold: 4 hours. Trail SL to breakeven at 50% progress.")
    lines.append("- USDT reserve: minimum 10% of equity at all times.")
    lines.append("- Inside bar: limit entry at mother candle breakout, not market.")
    lines.append("- Daily loss limit: 15% of equity. Hit it → stop, run journal.\n")

    # ── Telegram alerts on STRONG signals ────────────────────────────────────
    for sig in strong:
        # Parse pre-formatted signal string to extract fields for the alert
        try:
            parts  = sig.split("|")
            header = parts[0].strip()           # "PERP BNBUSDT: STRONG [5/7] SHORT ..."
            tokens = header.split()
            sym    = tokens[1].rstrip(":")
            bias   = "short" if "SHORT" in header else "long"
            # Extract SL/TP from signal string
            sl_val = float(next(p for p in tokens if p.startswith("SL=")).split("=")[1])
            tp_val = float(next(p for p in tokens if p.startswith("TP=")).split("=")[1])
            entry  = float(next(p for p in tokens if p.startswith("entry≈")).split("≈")[1])
            sl_pct = float(sig.split("(")[1].split("%")[0])
            score  = next(p for p in tokens if "/7]" in p).strip("]").lstrip("[")
            lev    = recommended_leverage(int(score.split("/")[0]))
            signal_alert(sym, bias, score + "/7", entry, sl_val, tp_val, lev, sl_pct)
        except Exception:
            send(f"🔔 STRONG signal: {sig[:200]}")

    report = "\n".join(lines)
    Path("logs").mkdir(exist_ok=True)
    Path("logs/market_latest.md").write_text(report)
    ts = now.strftime("%Y-%m-%d_%H-%M")
    Path(f"logs/market_{ts}.md").write_text(report)

    print(report)
    print(f"\nSignals: {len(signals)} (STRONG: {len(strong)}, VALID: {len(valid)}) | "
          f"Positions: {len(positions)} | Invoke Claude: {invoke}")

    sys.exit(0 if invoke else 2)


if __name__ == "__main__":
    main()
