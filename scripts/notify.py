#!/usr/bin/env python3
"""
Telegram notification helper.
Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env to activate.
If either is missing the functions are silent no-ops — bot still works.

Setup (one-time):
  1. Message @BotFather on Telegram → /newbot → copy the token
  2. Message @userinfobot on Telegram → copy your chat id (the number)
  3. Add both to .env
"""
import os
import requests
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
_API     = f"https://api.telegram.org/bot{_TOKEN}/sendMessage"


def send(message: str) -> bool:
    """Send a plain-text message. Returns True on success."""
    if not _TOKEN or not _CHAT_ID:
        return False
    try:
        r = requests.post(
            _API,
            json={"chat_id": _CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=6,
        )
        return r.status_code == 200
    except Exception:
        return False


def signal_alert(symbol: str, bias: str, score: str, entry: float,
                 sl: float, tp: float, leverage: int, sl_pct: float) -> bool:
    direction = "📈 LONG" if bias == "long" else "📉 SHORT"
    msg = (
        f"🔔 <b>TRADING SIGNAL — {symbol}</b>\n"
        f"{direction} | Conviction: <b>{score}</b>\n"
        f"Entry: <b>${entry:,.4f}</b>\n"
        f"Stop-loss: ${sl:,.4f}  ({sl_pct:.2f}% risk)\n"
        f"Take-profit: ${tp:,.4f}  (3:1 R:R)\n"
        f"Leverage: {leverage}x | Margin: $15"
    )
    return send(msg)


def trade_alert(action: str, symbol: str, side: str, qty: float,
                price: float, sl: float, tp: float, order_id: str) -> bool:
    emoji = "✅" if action == "opened" else "🔒"
    direction = "LONG" if side in ("long", "Buy") else "SHORT"
    msg = (
        f"{emoji} <b>TRADE {action.upper()} — {symbol}</b>\n"
        f"{direction} {qty} @ ${price:,.4f}\n"
        f"SL: ${sl:,.4f} | TP: ${tp:,.4f}\n"
        f"Order ID: <code>{order_id}</code>"
    )
    return send(msg)


def close_alert(symbol: str, side: str, pnl: float, reason: str) -> bool:
    emoji = "💰" if pnl >= 0 else "🛑"
    direction = "LONG" if side in ("long", "Buy") else "SHORT"
    msg = (
        f"{emoji} <b>POSITION CLOSED — {symbol}</b>\n"
        f"{direction} | PnL: <b>${pnl:+.2f}</b>\n"
        f"Reason: {reason}"
    )
    return send(msg)


def daily_summary(equity: float, pnl: float, trades: int, wins: int) -> bool:
    emoji = "📊"
    win_rate = (wins / trades * 100) if trades else 0
    msg = (
        f"{emoji} <b>DAILY SUMMARY</b>\n"
        f"Equity: <b>${equity:,.2f}</b> (PnL: ${pnl:+.2f})\n"
        f"Trades: {trades} | Wins: {wins} ({win_rate:.0f}%)"
    )
    return send(msg)


if __name__ == "__main__":
    ok = send("✅ Telegram notifications are working.")
    print("Sent OK" if ok else "Failed — check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
