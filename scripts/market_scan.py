#!/usr/bin/env python3
"""
Multi-timeframe market scanner — runs every 30 min via monitor.py.

Analyzes Weekly + Daily + 1H for each symbol. Outputs:
  logs/market_latest.md        — human-readable report
  logs/market_signals.json     — machine-readable for auto_trader.py
  logs/indicators/HH-MM.log   — per-indicator PASS/FAIL detail

CONVICTION SCORING (0–9):
  HTF (+2):
    +1  Weekly trend aligned (price above/below weekly MA20)
    +1  Daily trend aligned  (price above/below daily MA50)

  1H entry signals (+5):
    +1  RSI in signal direction (oversold → long, overbought → short)
    +1  Price crossed MA20 in signal direction (last 2 candles)
    +1  Trend aligned (price above/below MA20)
    +1  ADX > 25 AND dominant DI matches direction

  Candlestick patterns (+1 or +2):
    +1  Single-candle pattern (pin bar, engulfing — without MA confluence)
    +2  Pattern at MA confluence OR multi-candle pattern (morning/evening star, inside bar)
    +1  Funding rate favours direction (perp only, replaces one base slot)

  STRONG [≥6/9] → 5x leverage — highest confidence
  VALID  [≥4/9] → 3x leverage — good setup
  SKIP   [<4/9] → no trade  (ADX < 20 forces SKIP regardless)

Telegram → Slack: see notify.py for webhook setup.
"""
import json
import os
import sys
import warnings
warnings.filterwarnings("ignore", module=r"urllib3")
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from pybit.unified_trading import HTTP
from dotenv import load_dotenv
from notify import send

load_dotenv()

PROJECT_DIR = Path(__file__).parent.parent

DEMO     = os.getenv("BYBIT_DEMO", "true").lower() == "true"
_kp      = os.getenv("BYBIT_PRIVATE_KEY_PATH")
_use_rsa = bool(_kp)
_secret  = Path(_kp).read_text().strip() if _use_rsa else os.getenv("BYBIT_API_SECRET", "")
session  = HTTP(
    demo=DEMO, testnet=False,
    api_key=os.getenv("BYBIT_API_KEY", ""),
    api_secret=_secret,
    rsa_authentication=_use_rsa,
)

RSI_OVERSOLD      = 42
RSI_OVERBOUGHT    = 58
FUNDING_WARN      = 0.0005
POSITION_LOSS_WARN = 4
MA_CONFLUENCE_PCT = 1.5
ADX_TREND_MIN     = 25
SCORE_STRONG      = 7
SCORE_VALID       = 4


# ── Data fetching ─────────────────────────────────────────────────────────

def load_watchlist():
    with open(PROJECT_DIR / "config" / "watchlist.json") as f:
        return json.load(f)


def get_klines(category, symbol, interval="60", limit=200):
    resp = session.get_kline(
        category=category, symbol=symbol, interval=interval, limit=limit)
    rows = resp["result"]["list"]
    df = pd.DataFrame(rows,
        columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col])
    return df.sort_values("timestamp").reset_index(drop=True)


def get_htf_data(category, symbol):
    """Fetch weekly (52 bars = 1 year) and daily (200 bars) data."""
    try:
        df_w = get_klines(category, symbol, interval="W", limit=52)
        weekly_ma  = df_w["close"].rolling(20).mean().iloc[-1]
        weekly_rsi = _calc_rsi(df_w["close"])
        weekly_px  = df_w["close"].iloc[-1]

        df_d = get_klines(category, symbol, interval="D", limit=200)
        daily_ma50  = df_d["close"].rolling(50).mean().iloc[-1]
        daily_ma200 = df_d["close"].rolling(200).mean().iloc[-1]
        daily_rsi   = _calc_rsi(df_d["close"])
        daily_px    = df_d["close"].iloc[-1]

        return {
            "weekly_bias": "bullish" if weekly_px > weekly_ma  else "bearish",
            "weekly_px":   weekly_px,  "weekly_ma": weekly_ma,
            "weekly_rsi":  weekly_rsi,
            "daily_bias":  "bullish" if daily_px  > daily_ma50 else "bearish",
            "daily_px":    daily_px,   "daily_ma50": daily_ma50,
            "daily_ma200": daily_ma200 if not pd.isna(daily_ma200) else None,
            "daily_rsi":   daily_rsi,
        }
    except Exception as e:
        return None


def get_wallet():
    resp = session.get_wallet_balance(accountType="UNIFIED")
    return resp["result"]["list"][0]


def get_positions():
    resp = session.get_positions(category="linear", settleCoin="USDT")
    return [p for p in resp["result"]["list"] if float(p.get("size", 0)) > 0]


def get_ticker(category, symbol):
    resp = session.get_tickers(category=category, symbol=symbol)
    return resp["result"]["list"][0]


# ── Indicators ────────────────────────────────────────────────────────────

def _calc_rsi(prices, period=14):
    delta    = prices.diff()
    gain     = delta.clip(lower=0)
    loss     = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs = avg_gain / avg_loss
    return (100 - (100 / (1 + rs))).iloc[-1]


def _calc_ma(prices, period=20):
    return prices.rolling(period).mean().iloc[-1]


def _calc_atr(df, period=14):
    h, l, pc = df["high"], df["low"], df["close"].shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(period).mean().iloc[-1]


def _calc_adx(df, period=14):
    """Returns (adx, plus_di, minus_di)."""
    h, l, pc = df["high"], df["low"], df["close"].shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    up   = h.diff()
    down = -l.diff()
    plus_dm  = up.where((up > down)   & (up > 0),   0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    atr14      = tr.rolling(period).mean()
    plus_di14  = 100 * plus_dm.rolling(period).mean()  / (atr14 + 1e-10)
    minus_di14 = 100 * minus_dm.rolling(period).mean() / (atr14 + 1e-10)
    dx  = 100 * (plus_di14 - minus_di14).abs() / (plus_di14 + minus_di14 + 1e-10)
    adx = dx.rolling(period).mean()
    return round(adx.iloc[-1], 1), round(plus_di14.iloc[-1], 1), round(minus_di14.iloc[-1], 1)


def _recently_crossed_ma(df, period=20):
    if len(df) < period + 3:
        return False
    ma = df["close"].rolling(period).mean()
    prev_above = df["close"].iloc[-3] > ma.iloc[-3]
    curr_above = df["close"].iloc[-1] > ma.iloc[-1]
    return prev_above != curr_above


def _near_ma(price, ma):
    return abs(price - ma) / ma * 100 < MA_CONFLUENCE_PCT


# ── Candlestick patterns ──────────────────────────────────────────────────

def detect_pin_bar(df, ma20):
    if len(df) < 4: return None
    c = df.iloc[-2]
    total = c["high"] - c["low"]
    if total < 1e-10: return None
    body  = abs(c["close"] - c["open"])
    upper = c["high"] - max(c["open"], c["close"])
    lower = min(c["open"], c["close"]) - c["low"]
    if lower >= total * 2/3 and body <= total / 3:
        return "BULLISH_PIN_BAR" + (" (near MA)" if _near_ma(c["close"], ma20) else "")
    if upper >= total * 2/3 and body <= total / 3:
        return "BEARISH_PIN_BAR" + (" (near MA)" if _near_ma(c["close"], ma20) else "")
    return None


def detect_engulfing(df, ma20):
    if len(df) < 5: return None
    prev = df.iloc[-3]; curr = df.iloc[-2]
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
    body  = abs(c["close"] - c["open"])
    upper = c["high"] - max(c["open"], c["close"])
    lower = min(c["open"], c["close"]) - c["low"]
    if body / total > 0.1: return None
    if lower >= total * 0.6 and upper <= total * 0.1: return "DRAGONFLY_DOJI"
    if upper >= total * 0.6 and lower <= total * 0.1: return "GRAVESTONE_DOJI"
    return "DOJI"


def detect_morning_evening_star(df):
    if len(df) < 6: return None
    c0 = df.iloc[-4]; c1 = df.iloc[-3]; c2 = df.iloc[-2]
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
    mother = df.iloc[-3]; inside = df.iloc[-2]
    if inside["high"] <= mother["high"] and inside["low"] >= mother["low"]:
        return "BULLISH_INSIDE_BAR" if mother["close"] < mother["open"] else "BEARISH_INSIDE_BAR"
    return None


# ── Conviction scoring ────────────────────────────────────────────────────

def score_setup(rsi, price, ma20, crossed_ma, funding, df, category, htf=None):
    """
    Returns (long_score, short_score, long_reasons, short_reasons, patterns,
             adx_data, indicator_details).

    indicator_details is a list of dicts:
      {"label": str, "value": str, "long_pts": int, "short_pts": int, "note": str}
    """
    lp, sp = 0, 0
    lw, sw = [], []
    details = []

    # ── ADX gate (computed first, vetoes everything if choppy) ───────────
    adx, plus_di, minus_di = _calc_adx(df)
    adx_data = (adx, plus_di, minus_di)

    if adx < 20:
        details.append({
            "label": "ADX (1H)", "value": f"{adx:.1f}",
            "long_pts": 0, "short_pts": 0,
            "note": "CHOPPY (<20) → ALL SCORES ZEROED", "gate_fail": True,
        })
        return 0, 0, ["ADX choppy"], ["ADX choppy"], {}, adx_data, details

    details.append({
        "label": "ADX (1H)",
        "value": f"{adx:.1f} (+DI {plus_di:.1f} / -DI {minus_di:.1f})",
        "long_pts": 0, "short_pts": 0,
        "note": "gate PASS — trending market",
    })

    # ── HTF Weekly (+1) ───────────────────────────────────────────────────
    if htf:
        wb = htf["weekly_bias"]
        wpts_l = 1 if wb == "bullish" else 0
        wpts_s = 1 if wb == "bearish" else 0
        lp += wpts_l; sp += wpts_s
        if wb == "bullish": lw.append("weekly bullish (above weekly MA20)")
        else:               sw.append("weekly bearish (below weekly MA20)")
        details.append({
            "label": "Weekly trend",
            "value": f"px ${htf['weekly_px']:,.2f} vs MA20 ${htf['weekly_ma']:,.2f}",
            "long_pts": wpts_l, "short_pts": wpts_s,
            "note": f"{'BULLISH' if wb == 'bullish' else 'BEARISH'} (weekly MA20)",
        })

        # ── HTF Daily (+1) ────────────────────────────────────────────────
        db = htf["daily_bias"]
        dpts_l = 1 if db == "bullish" else 0
        dpts_s = 1 if db == "bearish" else 0
        lp += dpts_l; sp += dpts_s
        if db == "bullish": lw.append("daily bullish (above daily MA50)")
        else:               sw.append("daily bearish (below daily MA50)")
        details.append({
            "label": "Daily trend",
            "value": f"px ${htf['daily_px']:,.2f} vs MA50 ${htf['daily_ma50']:,.2f}",
            "long_pts": dpts_l, "short_pts": dpts_s,
            "note": f"{'BULLISH' if db == 'bullish' else 'BEARISH'} (daily MA50)",
        })

    # ── RSI direction (+1) ────────────────────────────────────────────────
    rsi_l = 1 if rsi < RSI_OVERSOLD  else 0
    rsi_s = 1 if rsi > RSI_OVERBOUGHT else 0
    lp += rsi_l; sp += rsi_s
    rsi_note = ("OVERSOLD" if rsi < RSI_OVERSOLD
                else "OVERBOUGHT" if rsi > RSI_OVERBOUGHT else "neutral")
    if rsi_l: lw.append(f"RSI {rsi:.1f} oversold")
    if rsi_s: sw.append(f"RSI {rsi:.1f} overbought")
    details.append({
        "label": "RSI (1H)",
        "value": f"{rsi:.1f}",
        "long_pts": rsi_l, "short_pts": rsi_s,
        "note": f"{rsi_note} (threshold {RSI_OVERSOLD}/{RSI_OVERBOUGHT})",
    })

    # ── MA cross (+1) ─────────────────────────────────────────────────────
    cross_l = 1 if (crossed_ma and price > ma20) else 0
    cross_s = 1 if (crossed_ma and price <= ma20) else 0
    lp += cross_l; sp += cross_s
    cross_dir = ("upward" if price > ma20 else "downward") if crossed_ma else "none"
    if cross_l: lw.append("crossed MA20 upward")
    if cross_s: sw.append("crossed MA20 downward")
    details.append({
        "label": "MA20 Cross (1H)",
        "value": f"{'YES — ' + cross_dir if crossed_ma else 'NO cross'}",
        "long_pts": cross_l, "short_pts": cross_s,
        "note": f"crossed {cross_dir}" if crossed_ma else "no recent cross",
    })

    # ── MA trend (+1) ─────────────────────────────────────────────────────
    trend_l = 1 if price > ma20 else 0
    trend_s = 1 if price <= ma20 else 0
    lp += trend_l; sp += trend_s
    if trend_l: lw.append("above MA20")
    if trend_s: sw.append("below MA20")
    details.append({
        "label": "MA Trend (1H)",
        "value": f"px ${price:,.4f} vs MA20 ${ma20:,.4f}",
        "long_pts": trend_l, "short_pts": trend_s,
        "note": "ABOVE MA20" if price > ma20 else "BELOW MA20",
    })

    # ── ADX DI alignment (+1) ─────────────────────────────────────────────
    di_l = 1 if (adx >= ADX_TREND_MIN and plus_di > minus_di)  else 0
    di_s = 1 if (adx >= ADX_TREND_MIN and minus_di > plus_di) else 0
    lp += di_l; sp += di_s
    di_note = ("+DI dominant (bullish)" if plus_di > minus_di else "-DI dominant (bearish)")
    if di_l: lw.append(f"ADX {adx} trending (+DI dominant)")
    if di_s: sw.append(f"ADX {adx} trending (-DI dominant)")
    details.append({
        "label": "DI Alignment (1H)",
        "value": f"+DI {plus_di:.1f} / -DI {minus_di:.1f}",
        "long_pts": di_l, "short_pts": di_s,
        "note": di_note,
    })

    # ── Funding rate (perp only, +1) ──────────────────────────────────────
    fund_l = fund_s = 0
    fund_note = f"{funding*100:+.4f}%"
    if category == "linear" and abs(funding) > FUNDING_WARN:
        if funding > 0:
            sp += 1; fund_s = 1
            sw.append(f"funding {funding*100:+.4f}% favours short")
            fund_note += " — favours SHORT"
        else:
            lp += 1; fund_l = 1
            lw.append(f"funding {funding*100:+.4f}% favours long")
            fund_note += " — favours LONG"
    else:
        fund_note += " — neutral"
    details.append({
        "label": "Funding (1H)",
        "value": f"{funding*100:+.4f}%",
        "long_pts": fund_l, "short_pts": fund_s,
        "note": fund_note,
    })

    # ── Candlestick patterns ──────────────────────────────────────────────
    patterns = {}
    for name, pat in [
        ("pin_bar",   detect_pin_bar(df, ma20)),
        ("engulfing", detect_engulfing(df, ma20)),
        ("doji",      detect_doji(df)),
        ("star",      detect_morning_evening_star(df)),
        ("inside_bar", detect_inside_bar(df)),
    ]:
        if not pat:
            continue
        patterns[name] = pat
        at_ma    = "near MA" in pat
        is_multi = name in ("star", "inside_bar")
        pts = 2 if (is_multi or at_ma) else 1

        pat_l = pat_s = 0
        if "BULLISH" in pat or pat in ("MORNING_STAR", "DRAGONFLY_DOJI"):
            lp += pts; pat_l = pts; lw.append(pat)
        elif "BEARISH" in pat or pat in ("EVENING_STAR", "GRAVESTONE_DOJI"):
            sp += pts; pat_s = pts; sw.append(pat)
        details.append({
            "label": f"Pattern ({name})",
            "value": pat,
            "long_pts": pat_l, "short_pts": pat_s,
            "note": f"+{pts} pts" + (" (at MA confluence)" if at_ma else ""),
        })

    return lp, sp, lw, sw, patterns, adx_data, details


def conviction_label(score):
    if score >= SCORE_STRONG: return f"STRONG [{score}/9]"
    if score >= SCORE_VALID:  return f"VALID [{score}/9]"
    return f"SKIP [{score}/9]"


def recommended_leverage(score):
    if score >= SCORE_STRONG: return 5
    if score >= SCORE_VALID:  return 3
    return 1


# ── SL / TP calculator ────────────────────────────────────────────────────

def calc_sl_tp(price, bias, atr):
    """
    SL = 2.0× ATR, capped at 2.5% and floored at 0.8%.
    TP = SL_distance × 3 (minimum 3:1 R:R).
    """
    sl_dist = atr * 2.0
    sl_dist = min(sl_dist, price * 0.025)
    sl_dist = max(sl_dist, price * 0.008)
    sl_pct  = sl_dist / price * 100
    if bias == "long":
        sl = price - sl_dist
        tp = price + sl_dist * 3
    else:
        sl = price + sl_dist
        tp = price - sl_dist * 3
    return round(sl, 4), round(tp, 4), round(sl_pct, 2)


# ── Indicator log writer ──────────────────────────────────────────────────

def _indicator_row(label, value, long_pts, short_pts, note, gate_fail=False):
    """Format a single indicator row for the log."""
    if gate_fail:
        tag = "[GATE FAIL]"
    elif long_pts > 0:
        tag = f"[PASS +{long_pts} LONG ]"
    elif short_pts > 0:
        tag = f"[PASS +{short_pts} SHORT]"
    else:
        tag = "[  --      ]"
    return f"  {tag}  {label:<22}: {value:<38}  {note}"


def write_indicator_log(all_symbol_results, ts_str):
    """Write detailed indicator pass/fail log to logs/indicators/."""
    log_dir = PROJECT_DIR / "logs" / "indicators"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{datetime.now().strftime('%Y-%m-%d_%H-%M')}.log"

    lines = [
        f"{'━'*90}",
        f"  INDICATOR ANALYSIS — {ts_str}",
        f"{'━'*90}",
        "",
    ]

    for result in all_symbol_results:
        sym      = result["symbol"]
        cat      = result["category"]
        ls       = result["long_score"]
        ss       = result["short_score"]
        details  = result["details"]
        sig      = result.get("signal")

        lines.append(f"═══ {sym} — {cat.upper()} {'═'*(70 - len(sym) - len(cat))}")

        for d in details:
            lines.append(_indicator_row(
                d["label"], d["value"],
                d.get("long_pts", 0), d.get("short_pts", 0),
                d.get("note", ""),
                d.get("gate_fail", False),
            ))

        lines.append(f"  {'─'*86}")
        long_label  = conviction_label(ls)
        short_label = conviction_label(ss)
        lines.append(f"  LONG  score: {ls}/9 → {long_label}")
        lines.append(f"  SHORT score: {ss}/9 → {short_label}")

        if sig:
            lines.append(
                f"  ► Signal: {sig['bias'].upper()}  "
                f"entry=${sig['entry']:,.4f}  "
                f"SL=${sig['sl']:,.4f} (-{sig['sl_pct']:.2f}%)  "
                f"TP=${sig['tp']:,.4f}  "
                f"leverage={sig['leverage']}x"
            )
        else:
            lines.append("  ► No signal (below VALID threshold or ADX choppy)")
        lines.append("")

    path.write_text("\n".join(lines))
    return path


# ── Main ──────────────────────────────────────────────────────────────────

def main():
    watchlist = load_watchlist()
    now       = datetime.now(timezone.utc)
    now_str   = now.strftime("%Y-%m-%d %H:%M UTC")
    ts_file   = now.strftime("%Y-%m-%d_%H-%M")

    md_lines  = []   # human-readable .md
    signals   = []   # tradeable signals list (for auto_trader)
    alerts    = []   # position alerts
    all_indicator_results = []

    md_lines.append(f"# Market Scan — {now_str}\n")

    # ── Account ───────────────────────────────────────────────────────────
    wallet       = get_wallet()
    total_equity = float(wallet.get("totalEquity", 0))
    available    = float(wallet.get("totalAvailableBalance", 0))
    usdt_bal     = next((float(c["walletBalance"]) for c in wallet["coin"]
                         if c["coin"] == "USDT"), 0.0)
    usdt_pct     = (usdt_bal / total_equity * 100) if total_equity > 0 else 0

    account_data = {
        "equity": total_equity, "available": available,
        "usdt": usdt_bal, "usdt_pct": usdt_pct,
    }

    md_lines.append("## Account\n")
    md_lines.append(f"- Equity: ${total_equity:,.2f} | Available: ${available:,.2f} | USDT: {usdt_pct:.1f}%")
    if usdt_pct < 10:
        alerts.append("RISK: USDT reserve below 10%")
        md_lines.append("- ALERT: USDT below 10% reserve — no new positions")
    md_lines.append("")

    # ── Open positions ────────────────────────────────────────────────────
    positions = get_positions()
    md_lines.append("## Open Positions\n")
    position_data = []
    if positions:
        for p in positions:
            symbol   = p["symbol"]
            side     = p["side"]
            entry    = float(p["avgPrice"])
            mark     = float(p["markPrice"])
            pnl      = float(p.get("unrealisedPnl", 0))
            size     = float(p["size"])
            sl_str   = p.get("stopLoss", "")
            tp_str   = p.get("takeProfit", "")
            lev      = p.get("leverage", "1")
            notional = entry * size
            direction = "Long" if side == "Buy" else "Short"
            pnl_pct  = pnl / notional * 100 if notional > 0 else 0

            md_lines.append(
                f"- {symbol} {direction} ×{lev}: "
                f"entry=${entry:,.4f} mark=${mark:,.4f} "
                f"PnL=${pnl:+.2f} ({pnl_pct:+.2f}%)")

            sl = float(sl_str) if sl_str and sl_str != "0" else None
            tp = float(tp_str) if tp_str and tp_str != "0" else None

            if sl:
                sl_dist_pct = abs(mark - sl) / mark * 100
                sl_side = "below" if side == "Buy" else "above"
                md_lines.append(f"  SL: ${sl:,.4f} ({sl_dist_pct:.2f}% {sl_side} mark)")
                if sl_dist_pct < 0.5:
                    alerts.append(f"POSITION ALERT: {symbol} SL only {sl_dist_pct:.2f}% away")
            else:
                md_lines.append("  SL: NOT SET ← MISSING")
                alerts.append(f"POSITION ALERT: {symbol} no stop-loss — auto_trader will close")

            if tp:
                total_move   = abs(tp - entry)
                toward_tp    = (mark - entry) if side == "Buy" else (entry - mark)
                progress_pct = max(0, toward_tp) / total_move * 100 if total_move > 0 else 0
                remaining_pct = abs(tp - mark) / mark * 100
                if progress_pct >= 100:
                    md_lines.append(f"  TP: ${tp:,.4f} — HIT ({progress_pct:.0f}%) ← CLOSE")
                    alerts.append(f"POSITION {symbol}: TP HIT — auto_trader will close")
                elif progress_pct >= 70:
                    md_lines.append(f"  TP: ${tp:,.4f} ({remaining_pct:.2f}% away | {progress_pct:.0f}%) ← LOCK PROFIT")
                    alerts.append(f"POSITION {symbol}: {progress_pct:.0f}% to TP — auto_trader will close")
                elif progress_pct >= 50:
                    md_lines.append(f"  TP: ${tp:,.4f} ({remaining_pct:.2f}% away | {progress_pct:.0f}%) ← TRAIL SL")
                    alerts.append(f"POSITION {symbol}: {progress_pct:.0f}% to TP — auto_trader will trail SL")
                else:
                    md_lines.append(f"  TP: ${tp:,.4f} ({remaining_pct:.2f}% away | {progress_pct:.0f}%)")
            else:
                md_lines.append("  TP: NOT SET ← MISSING")
                alerts.append(f"POSITION ALERT: {symbol} no take-profit")

            if pnl < 0 and abs(pnl_pct) > POSITION_LOSS_WARN:
                alerts.append(f"POSITION ALERT: {symbol} down {abs(pnl_pct):.1f}% — review SL")

            position_data.append({
                "symbol": symbol, "side": direction,
                "entry": entry, "mark": mark, "pnl": pnl,
            })
    else:
        md_lines.append("No open positions.\n")
    md_lines.append("")

    # ── Symbol scan ───────────────────────────────────────────────────────
    def scan_symbols(category, symbols_key, section_title):
        md_lines.append(f"## {section_title}\n")
        for symbol in watchlist.get(symbols_key, []):
            try:
                t       = get_ticker(category, symbol)
                price   = float(t["lastPrice"])
                change  = float(t["price24hPcnt"]) * 100
                funding = float(t.get("fundingRate", 0)) if category == "linear" else 0
                df      = get_klines(category, symbol)
                rsi     = _calc_rsi(df["close"])
                ma20    = _calc_ma(df["close"])
                atr     = _calc_atr(df)
                crossed = _recently_crossed_ma(df)
                htf     = get_htf_data(category, symbol)

                ls, ss, lw, sw, pats, (adx, pdi, mdi), ind_details = score_setup(
                    rsi, price, ma20, crossed, funding, df, category, htf)

                best_score = max(ls, ss)
                best_bias  = "long" if ls >= ss else "short"
                best_why   = lw if ls >= ss else sw
                conv = conviction_label(best_score)
                lev  = recommended_leverage(best_score)

                # HTF alignment: both weekly AND daily must agree with signal direction
                htf_aligned = False
                if htf:
                    htf_aligned = (
                        (best_bias == "long"  and htf["weekly_bias"] == "bullish"
                                               and htf["daily_bias"]  == "bullish") or
                        (best_bias == "short" and htf["weekly_bias"] == "bearish"
                                               and htf["daily_bias"]  == "bearish")
                    )

                signal_data = None
                flag = ""
                if best_score >= SCORE_VALID:
                    sl, tp, sl_pct = calc_sl_tp(price, best_bias, atr)
                    signal_data = {
                        "category":    category,
                        "symbol":      symbol,
                        "bias":        best_bias,
                        "score":       best_score,
                        "label":       conv,
                        "leverage":    lev,
                        "entry":       price,
                        "sl":          sl,
                        "tp":          tp,
                        "sl_pct":      sl_pct,
                        "funding":     funding,
                        "reasons":     best_why,
                        "patterns":    pats,
                        "adx":         round(adx, 1),
                        "htf_weekly":  htf["weekly_bias"] if htf else None,
                        "htf_daily":   htf["daily_bias"]  if htf else None,
                        "htf_aligned": htf_aligned,
                    }
                    signals.append(signal_data)
                    flag = (f" ← {conv} {best_bias.upper()} ×{lev} "
                            f"SL={sl} TP={tp}")


                pat_str = " | ".join(pats.values()) if pats else ""
                htf_str = ""
                if htf:
                    htf_str = (f" | W:{htf['weekly_bias'][0].upper()}"
                               f" D:{htf['daily_bias'][0].upper()}")
                md_lines.append(
                    f"- {symbol}: ${price:,.4f} ({change:+.2f}%)"
                    f" | RSI {rsi:.1f}"
                    + (f" | funding {funding*100:+.4f}%" if category == "linear" else "")
                    + f" | ADX {adx:.0f} (+DI {pdi:.0f}/-DI {mdi:.0f})"
                    + f" | ATR {atr:.4f}"
                    + f" | {'above' if price > ma20 else 'below'} MA20"
                    + htf_str
                    + (f" | {pat_str}" if pat_str else "")
                    + flag
                )

                all_indicator_results.append({
                    "symbol":      symbol,
                    "category":    category,
                    "long_score":  ls,
                    "short_score": ss,
                    "details":     ind_details,
                    "signal":      signal_data,
                })

            except Exception as e:
                md_lines.append(f"- {symbol}: ERROR — {e}")
        md_lines.append("")

    scan_symbols("spot",   "spot",  "Spot Signals")
    scan_symbols("linear", "perp",  "Perp Signals")

    # ── Signal summary ────────────────────────────────────────────────────
    strong = [s for s in signals if s["score"] >= SCORE_STRONG]
    valid  = [s for s in signals if SCORE_VALID <= s["score"] < SCORE_STRONG]

    md_lines.append("## Signal Summary\n")
    if strong:
        md_lines.append(f"**{len(strong)} STRONG [≥6/9] — 5× leverage, $15 margin:**\n")
        for s in strong:
            md_lines.append(
                f"- {s['category'].upper()} {s['symbol']}: {s['label']} {s['bias'].upper()} "
                f"entry≈{s['entry']:.4f} SL={s['sl']} TP={s['tp']} "
                f"({s['sl_pct']:.2f}% risk) ×{s['leverage']} | "
                f"{', '.join(s['reasons'])}"
            )
        md_lines.append("")
    if valid:
        md_lines.append(f"**{len(valid)} VALID [4-5/9] — 3× leverage, $15 margin:**\n")
        for s in valid:
            md_lines.append(
                f"- {s['category'].upper()} {s['symbol']}: {s['label']} {s['bias'].upper()} "
                f"entry≈{s['entry']:.4f} SL={s['sl']} TP={s['tp']} "
                f"({s['sl_pct']:.2f}% risk) ×{s['leverage']} | "
                f"{', '.join(s['reasons'])}"
            )
        md_lines.append("")
    if alerts:
        md_lines.append("**Alerts:**\n")
        for a in alerts:
            md_lines.append(f"- {a}")
        md_lines.append("")
    if not signals and not positions:
        md_lines.append("**No tradeable signals. Auto-trader will hold.**")
    md_lines.append("")

    md_lines.append("## Rules — Growth Mode\n")
    md_lines.append("- STRONG [≥6/9]: $15 margin, 5× leverage → $75 notional")
    md_lines.append("- VALID  [≥4/9]: $15 margin, 3× leverage → $45 notional")
    md_lines.append("- SKIP   [<4/9]: no trade — auto_trader enforces this")
    md_lines.append("- SL = ATR-based. TP = 3:1 minimum. Max hold: 4 hours.")
    md_lines.append("- USDT reserve: minimum 10% of equity at all times.")
    md_lines.append("- Daily loss limit: 15% of equity → auto-halt.\n")

    # ── Write outputs ─────────────────────────────────────────────────────
    (PROJECT_DIR / "logs").mkdir(exist_ok=True)

    report = "\n".join(md_lines)
    (PROJECT_DIR / "logs" / "market_latest.md").write_text(report)
    (PROJECT_DIR / "logs" / f"market_{ts_file}.md").write_text(report)

    signals_payload = {
        "timestamp":          now.isoformat().replace("+00:00", "Z"),
        "account":            account_data,
        "signals":            signals,
        "position_alerts":    alerts,
        "positions":          position_data,
    }
    (PROJECT_DIR / "logs" / "market_signals.json").write_text(
        json.dumps(signals_payload, indent=2))

    ind_log = write_indicator_log(all_indicator_results, now_str)

    print(report)
    print(f"\nScan complete: {len(strong)} STRONG | {len(valid)} VALID | "
          f"{len(positions)} open positions | indicator log → {ind_log.name}")


if __name__ == "__main__":
    main()
