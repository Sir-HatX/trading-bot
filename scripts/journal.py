#!/usr/bin/env python3
"""
Generate end-of-day trading journal.
Saves to logs/journal_YYYY-MM-DD.md and prints to stdout.
"""
import os
from pathlib import Path
from datetime import datetime, timezone

from pybit.unified_trading import HTTP
from dotenv import load_dotenv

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


def get_wallet():
    resp = session.get_wallet_balance(accountType="UNIFIED")
    return resp["result"]["list"][0]


def get_todays_closed_pnl():
    resp = session.get_closed_pnl(category="linear", limit=50)
    today = datetime.now().strftime("%Y-%m-%d")
    return [
        r for r in resp["result"]["list"]
        if datetime.fromtimestamp(int(r["createdTime"]) / 1000).strftime("%Y-%m-%d") == today
    ]


def get_todays_spot_trades():
    resp = session.get_order_history(category="spot", limit=50)
    today = datetime.now().strftime("%Y-%m-%d")
    return [
        o for o in resp["result"]["list"]
        if datetime.fromtimestamp(int(o["createdTime"]) / 1000).strftime("%Y-%m-%d") == today
        and o["orderStatus"] == "Filled"
    ]


def read_trade_logs():
    today = datetime.now().strftime("%Y-%m-%d")
    logs = []
    for prefix in ("spot", "perp"):
        path = Path(f"logs/trades/{prefix}_{today}.md")
        if path.exists():
            logs.append(path.read_text())
    return "\n".join(logs) if logs else "No trade logs found for today."


def main():
    today = datetime.now().strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc).strftime("%H:%M UTC")

    wallet = get_wallet()
    total_equity = float(wallet.get("totalEquity", 0))
    usdt_bal = next((float(c["walletBalance"]) for c in wallet["coin"] if c["coin"] == "USDT"), 0.0)

    perp_trades = get_todays_closed_pnl()
    spot_trades = get_todays_spot_trades()
    total_perp_pnl = sum(float(r["closedPnl"]) for r in perp_trades)

    lines = []
    lines.append(f"# Trade Journal — {today}\n")
    lines.append(f"*Generated at {now}*\n")

    lines.append("## Portfolio Snapshot\n")
    lines.append(f"- **Total Equity**: ${total_equity:,.2f}")
    lines.append(f"- **USDT Balance**: ${usdt_bal:,.2f} ({usdt_bal/total_equity*100:.1f}% of portfolio)")
    lines.append("")

    lines.append("## Today's Performance\n")
    lines.append(f"- **Perp Realized PnL**: ${total_perp_pnl:+.2f}")
    lines.append(f"- **Spot Orders Filled**: {len(spot_trades)}")
    lines.append("")

    if perp_trades:
        lines.append("### Closed Perp Trades\n")
        for r in perp_trades:
            pnl = float(r["closedPnl"])
            lines.append(f"- {r['symbol']} {r['side']}: ${pnl:+.2f}")
        lines.append("")

    if spot_trades:
        lines.append("### Filled Spot Orders\n")
        for o in spot_trades:
            lines.append(f"- {o['symbol']} {o['side']}: {float(o['qty']):.6f} @ ${float(o['avgPrice']):,.4f}")
        lines.append("")

    lines.append("## Trade Log\n")
    lines.append(read_trade_logs())
    lines.append("")

    lines.append("## Reflections\n")
    lines.append("*[Claude: add analysis of what worked, what didn't, and any strategy adjustments for tomorrow]*\n")

    report = "\n".join(lines)

    log_path = Path(f"logs/journal_{today}.md")
    log_path.parent.mkdir(exist_ok=True)
    log_path.write_text(report)

    print(report)
    print(f"\nJournal saved to {log_path}")


if __name__ == "__main__":
    main()
