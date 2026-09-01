#!/usr/bin/env python3
"""
Automated end-of-day journal — runs at 2 AM, no Claude required.

Reads:
  logs/trades/perp_YYYY-MM-DD.md   — trade entries for today/yesterday
  logs/trades/spot_YYYY-MM-DD.md   — spot entries
  logs/auto_trader_*.log            — decision logs with PASS/FAIL detail
  logs/market_signals.json          — latest signal snapshot
  Bybit API                         — closed PnL, open positions

Writes:
  logs/journal_YYYY-MM-DD.md
"""
import json
import os
import re
import warnings
warnings.filterwarnings("ignore", module=r"urllib3")
from datetime import datetime, timezone, timedelta
from pathlib import Path

from pybit.unified_trading import HTTP
from dotenv import load_dotenv
from notify import send as _notify_send  # noqa — kept for future use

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


def _safe_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def get_account():
    try:
        r = session.get_wallet_balance(accountType="UNIFIED")
        w = r["result"]["list"][0]
        equity = float(w.get("totalEquity", 0))
        usdt   = next((float(c["walletBalance"]) for c in w["coin"]
                       if c["coin"] == "USDT"), 0.0)
        return equity, usdt
    except Exception:
        return 0.0, 0.0


def get_open_positions():
    try:
        r = session.get_positions(category="linear", settleCoin="USDT")
        return [p for p in r["result"]["list"] if float(p.get("size", 0)) > 0]
    except Exception:
        return []


def get_closed_pnl_today():
    try:
        today_ms = int(datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        r = session.get_closed_pnl(category="linear", limit=50)
        trades = [t for t in r["result"]["list"]
                  if int(t.get("updatedTime", 0)) >= today_ms]
        return trades
    except Exception:
        return []


def read_trade_log(date_str):
    """Parse perp and spot trade markdown logs for a given date."""
    trades = []
    for prefix in ("perp", "spot"):
        path = PROJECT_DIR / "logs" / "trades" / f"{prefix}_{date_str}.md"
        if not path.exists():
            continue
        text = path.read_text()
        for block in text.split("\n## ")[1:]:
            lines = block.strip().splitlines()
            header = lines[0] if lines else ""
            entry  = {"type": prefix, "header": header, "raw": block}
            # Extract key fields
            for line in lines[1:]:
                if line.startswith("- Qty:"):
                    m = re.search(r"Qty: ([^\|]+)\| Entry: \$([0-9,.]+)", line)
                    if m:
                        entry["qty"]   = m.group(1).strip()
                        entry["entry"] = m.group(2).replace(",", "")
                m2 = re.search(r"Stop-loss: \$([0-9,.]+)", line)
                if m2: entry["sl"] = m2.group(1).replace(",", "")
                m3 = re.search(r"Take-profit: \$([0-9,.]+)", line)
                if m3: entry["tp"] = m3.group(1).replace(",", "")
                m4 = re.search(r"Order ID: (\S+)", line)
                if m4: entry["order_id"] = m4.group(1)
            trades.append(entry)
    return trades


def read_auto_trader_logs(date_str):
    """Collect all auto_trader decision summaries for a date."""
    log_dir = PROJECT_DIR / "logs"
    pattern = f"auto_trader_{date_str}_*.log"
    summaries = []
    for f in sorted(log_dir.glob(pattern)):
        text = f.read_text()
        # Extract the DONE line
        for line in text.splitlines():
            if "DONE [" in line or "COMPLETE [" in line:
                summaries.append(f"{f.stem}: {line.strip()}")
        summaries.append(f"  (full log: {f.name})")
    return summaries


def count_rule_violations(date_str):
    """Scan auto_trader logs for any HALT or EMERGENCY entries."""
    violations = []
    log_dir = PROJECT_DIR / "logs"
    for f in sorted(log_dir.glob(f"auto_trader_{date_str}_*.log")):
        text = f.read_text()
        for i, line in enumerate(text.splitlines()):
            low = line.lower()
            if any(k in low for k in ("halt", "emergency", "violation", "rejected")):
                violations.append(f"  {f.name}:{i+1}: {line.strip()}")
    return violations


def get_watchlist_worth_watching(date_str):
    """Find symbols that had VALID/STRONG signals but weren't traded."""
    sig_file = PROJECT_DIR / "logs" / "market_signals.json"
    if not sig_file.exists():
        return []
    try:
        data = json.loads(sig_file.read_text())
        sigs = data.get("signals", [])
        traded = set()
        # Read what was actually traded today
        for prefix in ("perp", "spot"):
            p = PROJECT_DIR / "logs" / "trades" / f"{prefix}_{date_str}.md"
            if p.exists():
                for sym in re.findall(r"— [A-Z]+ (\w+USDT)", p.read_text()):
                    traded.add(sym)
        return [
            f"{s['symbol']} {s['bias'].upper()} [{s['score']}/9] "
            f"entry≈{s['entry']:.4f} SL={s['sl']} TP={s['tp']}"
            for s in sigs
            if s["score"] >= 4 and s["symbol"] not in traded
        ]
    except Exception:
        return []


def main():
    now      = datetime.now(timezone.utc)
    today    = now.strftime("%Y-%m-%d")
    yester   = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    ts_label = now.strftime("%Y-%m-%d %H:%M UTC")

    equity, usdt = get_account()
    open_pos     = get_open_positions()
    closed_today = get_closed_pnl_today()

    total_pnl = sum(_safe_float(t.get("closedPnl")) for t in closed_today)
    wins  = sum(1 for t in closed_today if _safe_float(t.get("closedPnl")) > 0)
    losses = len(closed_today) - wins

    trades_today = read_trade_log(today)
    trades_yest  = read_trade_log(yester)
    all_trades   = trades_today + trades_yest  # s3 session may be yesterday date

    trader_summaries = (read_auto_trader_logs(today) +
                        read_auto_trader_logs(yester))
    violations = (count_rule_violations(today) +
                  count_rule_violations(yester))
    watchlist_tmrw = get_watchlist_worth_watching(today)

    env = "DEMO" if DEMO else "LIVE"
    lines = [
        f"# Trading Journal — {today}",
        f"Generated: {ts_label} | Mode: {env}",
        "",
        "## Account Summary",
        f"- Equity: ${equity:,.2f}",
        f"- USDT balance: ${usdt:,.2f} ({usdt/equity*100:.1f}%)" if equity > 0 else "- USDT: $0",
        f"- Today PnL: ${total_pnl:+.2f}",
        f"- Closed trades: {len(closed_today)} ({wins}W / {losses}L)",
        f"- Win rate: {wins/len(closed_today)*100:.0f}%" if closed_today else "- Win rate: —",
        "",
    ]

    # Closed PnL detail
    if closed_today:
        lines.append("## Closed Trades (Bybit PnL)")
        for t in closed_today:
            pnl  = _safe_float(t.get("closedPnl"))
            sym  = t.get("symbol", "")
            side = t.get("side", "")
            ts   = datetime.fromtimestamp(
                int(t.get("updatedTime", 0)) / 1000,
                tz=timezone.utc).strftime("%H:%M UTC")
            direction = "Long" if side == "Sell" else "Short"
            lines.append(
                f"- {ts} {sym} {direction}: PnL ${pnl:+.2f} | "
                f"entry ${_safe_float(t.get('avgEntryPrice')):,.4f} → "
                f"exit ${_safe_float(t.get('avgExitPrice')):,.4f}")
        lines.append("")

    # Orders placed
    if all_trades:
        lines.append("## Orders Placed (trade logs)")
        for t in all_trades:
            lines.append(f"- [{t['type'].upper()}] {t['header']}")
            if "entry" in t:
                lines.append(f"  Entry: ${t['entry']}  SL: {t.get('sl','—')}  TP: {t.get('tp','—')}")
        lines.append("")

    # Open positions
    lines.append("## Open Positions")
    if open_pos:
        for p in open_pos:
            sym  = p["symbol"]
            side = "Long" if p["side"] == "Buy" else "Short"
            pnl  = _safe_float(p.get("unrealisedPnl"))
            entry = _safe_float(p.get("avgPrice"))
            mark  = _safe_float(p.get("markPrice"))
            lev   = p.get("leverage", "?")
            sl    = _safe_float(p.get("stopLoss"))
            tp    = _safe_float(p.get("takeProfit"))
            lines.append(
                f"- {sym} {side} ×{lev} | entry ${entry:,.4f} mark ${mark:,.4f} "
                f"PnL ${pnl:+.2f}")
            if sl: lines.append(f"  SL: ${sl:,.4f}")
            if tp: lines.append(f"  TP: ${tp:,.4f}")

            # Flag positions with poor remaining R:R
            if sl and tp and entry:
                sl_dist = abs(mark - sl)
                tp_dist = abs(tp - mark)
                rr_remaining = tp_dist / sl_dist if sl_dist > 0 else 0
                if rr_remaining < 1.0 and pnl > 0:
                    lines.append(f"  ⚠ Remaining R:R {rr_remaining:.1f}:1 — consider closing")
    else:
        lines.append("No open positions.")
    lines.append("")

    # Auto-trader session summaries
    if trader_summaries:
        lines.append("## Auto-Trader Session Log")
        for s in trader_summaries:
            lines.append(f"  {s}")
        lines.append("")

    # Rule compliance
    lines.append("## Rule Compliance")
    if violations:
        lines.append(f"**{len(violations)} violation(s) or emergency action(s) detected:**")
        for v in violations:
            lines.append(v)
    else:
        lines.append("✓ No rule violations detected in auto-trader logs.")
    lines.append("")

    # Tomorrow's watchlist
    lines.append("## Tomorrow's Watchlist")
    if watchlist_tmrw:
        lines.append("Signals from latest scan that were not yet traded (still valid to monitor):")
        for w in watchlist_tmrw:
            lines.append(f"- {w}")
    else:
        lines.append("No carryover signals from last scan.")
    lines.append("")

    lines.append("## Reflections")
    lines.append("*(Use Claude ad-hoc to review this journal and add commentary)*")
    lines.append("")

    # Write journal
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    journal_path = log_dir / f"journal_{today}.md"
    journal_path.write_text("\n".join(lines))

    print(f"Journal written → {journal_path}")
    print(f"Summary: equity=${equity:.2f} | today PnL=${total_pnl:+.2f} | "
          f"trades={len(closed_today)} | {wins}W/{losses}L")



if __name__ == "__main__":
    main()
