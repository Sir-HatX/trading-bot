#!/usr/bin/env python3
"""
Telegram notification helper.

Setup (one-time):
  1. Message @BotFather on Telegram → /newbot → copy the token
  2. Start a chat with your new bot, then open:
     https://api.telegram.org/bot<TOKEN>/getUpdates
     Copy the "id" number from "chat" → that is your CHAT_ID
  3. Add both to .env:
       TELEGRAM_BOT_TOKEN=123456:ABC-...
       TELEGRAM_CHAT_ID=987654321

If either is missing the functions are silent no-ops — bot still trades normally.
"""
import os
import requests
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

EAT = timezone(timedelta(hours=3))


def _now_eat() -> str:
    return datetime.now(EAT).strftime("%H:%M EAT")

load_dotenv()

_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
_API     = f"https://api.telegram.org/bot{_TOKEN}/sendMessage"


def send(message: str) -> bool:
    """Send a plain-text (HTML) message. Returns True on success."""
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
        f"🔔 <b>SIGNAL — {symbol}</b>  <i>{_now_eat()}</i>\n"
        f"{direction} | Conviction: <b>{score}</b>\n"
        f"Entry: <b>${entry:,.4f}</b>\n"
        f"SL: ${sl:,.4f}  ({sl_pct:.2f}% risk)\n"
        f"TP: ${tp:,.4f}  (3:1 R:R)\n"
        f"Leverage: {leverage}× | Margin: $15"
    )
    return send(msg)


def trade_alert(action: str, symbol: str, side: str, qty: float,
                price: float, sl: float, tp: float, order_id: str) -> bool:
    emoji     = "✅" if action == "opened" else "🔒"
    direction = "LONG" if side in ("long", "Buy") else "SHORT"
    msg = (
        f"{emoji} <b>TRADE {action.upper()} — {symbol}</b>  <i>{_now_eat()}</i>\n"
        f"{direction} {qty} @ ${price:,.4f}\n"
        f"SL: ${sl:,.4f} | TP: ${tp:,.4f}\n"
        f"Order: <code>{order_id}</code>"
    )
    return send(msg)


def protection_alert(symbol: str, missing: str, action: str) -> bool:
    """Fired whenever a position is found without SL and/or TP and gets rescued.
    This must never be a silent, log-only event."""
    msg = (
        f"🚨 <b>PROTECTION RESCUE — {symbol}</b>  <i>{_now_eat()}</i>\n"
        f"Missing: <b>{missing}</b>\n"
        f"Action: {action}"
    )
    return send(msg)


def close_alert(symbol: str, side: str, pnl: float, reason: str) -> bool:
    emoji     = "💰" if pnl >= 0 else "🛑"
    direction = "LONG" if side in ("long", "Buy") else "SHORT"
    msg = (
        f"{emoji} <b>CLOSED — {symbol}</b>  <i>{_now_eat()}</i>\n"
        f"{direction} | PnL: <b>${pnl:+.2f}</b>\n"
        f"Reason: {reason}"
    )
    return send(msg)


def daily_summary(equity: float, pnl: float, trades: int, wins: int) -> bool:
    win_rate = (wins / trades * 100) if trades else 0
    msg = (
        f"📊 <b>DAILY SUMMARY</b>  <i>{_now_eat()}</i>\n"
        f"Equity: <b>${equity:,.2f}</b>  (PnL: ${pnl:+.2f})\n"
        f"Trades: {trades} | Wins: {wins} ({win_rate:.0f}%)"
    )
    return send(msg)


if __name__ == "__main__":
    ok = send("✅ Telegram notifications are working.")
    print("Sent OK" if ok else "Failed — check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
