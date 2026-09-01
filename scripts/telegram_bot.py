#!/usr/bin/env python3
"""
Telegram command interface — chat with your trading bot directly.

Starts automatically when monitor.py runs (as a background thread).
Can also run standalone: python3 scripts/telegram_bot.py

Commands:
  /status    — equity, mode, current bot step
  /positions — open positions with TP progress
  /trades    — today's closed trades + PnL
  /pnl       — full PnL summary
  /signals   — latest scan signals (what the bot sees now)
  /report    — today's journal summary
  /pause     — suspend live trading (BOT_SIM=true)
  /resume    — resume live trading (BOT_SIM=false)
  /help      — command list
"""
import json
import os
import re
import sys
import time
import threading
import warnings
warnings.filterwarnings("ignore", module=r"urllib3")

from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from datetime import timedelta

EAT = timezone(timedelta(hours=3))  # East Africa Time (UTC+3)

load_dotenv()
PROJECT_DIR = Path(__file__).parent.parent

_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


# ── Helpers ───────────────────────────────────────────────────────────────

def _session():
    from pybit.unified_trading import HTTP
    kp     = os.getenv("BYBIT_PRIVATE_KEY_PATH")
    secret = Path(kp).read_text().strip() if kp else os.getenv("BYBIT_API_SECRET", "")
    return HTTP(
        demo=os.getenv("BYBIT_DEMO", "true").lower() == "true",
        testnet=False,
        api_key=os.getenv("BYBIT_API_KEY", ""),
        api_secret=secret,
        rsa_authentication=bool(kp),
    )


def _send(text: str):
    if not _TOKEN or not _CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{_TOKEN}/sendMessage",
            json={"chat_id": _CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=8,
        )
    except Exception:
        pass


def _env_value(key: str) -> str:
    """Read a key directly from .env file (reflects runtime changes)."""
    try:
        for line in (PROJECT_DIR / ".env").read_text().splitlines():
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().split("#")[0].strip()
    except Exception:
        pass
    return ""


def _set_env_value(key: str, value: str):
    env_path = PROJECT_DIR / ".env"
    content  = env_path.read_text()
    new      = re.sub(rf"{key}\s*=\s*\S+", f"{key}={value}", content)
    if key not in new:
        new += f"\n{key}={value}\n"
    env_path.write_text(new)


# ── Commands ──────────────────────────────────────────────────────────────

def cmd_help() -> str:
    return (
        "🤖 <b>Trading Bot — Commands</b>\n\n"
        "/status    — equity, mode, bot step\n"
        "/positions — open positions + TP progress\n"
        "/trades    — today's closed trades\n"
        "/pnl       — PnL summary (today + all-time)\n"
        "/signals   — latest scan signals\n"
        "/report    — today's journal\n"
        "/pause     — suspend live trading\n"
        "/resume    — resume live trading\n"
        "/help      — this list"
    )


def cmd_status() -> str:
    demo    = os.getenv("BYBIT_DEMO", "true").lower() == "true"
    sim_val = _env_value("BOT_SIM").lower()
    sim     = sim_val in ("true", "1")
    mode    = "DEMO 🟡" if demo else ("SIMULATION 🔵" if sim else "LIVE 🔴")

    try:
        s      = _session()
        w      = s.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]
        equity = float(w["totalEquity"])
        usdt   = next((float(c["walletBalance"]) for c in w["coin"]
                       if c["coin"] == "USDT"), 0.0)
        usdt_pct = usdt / equity * 100 if equity > 0 else 0

        positions = [p for p in s.get_positions(category="linear", settleCoin="USDT")["result"]["list"]
                     if float(p.get("size", 0)) > 0]

        try:
            state    = json.loads((PROJECT_DIR / "logs" / "bot_state.json").read_text())
            bot_step = f"{state.get('step','?')} — {state.get('phase','')}"
            bot_ts   = state.get("ts", "")
        except Exception:
            bot_step = "unknown"
            bot_ts   = ""

        return (
            f"📊 <b>Bot Status</b>\n\n"
            f"Mode: <b>{mode}</b>\n"
            f"Equity: <b>${equity:,.2f}</b>\n"
            f"USDT: ${usdt:,.2f} ({usdt_pct:.1f}%)\n"
            f"Open positions: {len(positions)}\n"
            f"Step: {bot_step}"
            + (f"\nLast update: {bot_ts}" if bot_ts else "")
        )
    except Exception as e:
        return f"❌ Could not fetch status: {e}"


def cmd_positions() -> str:
    try:
        s         = _session()
        positions = [p for p in s.get_positions(category="linear", settleCoin="USDT")["result"]["list"]
                     if float(p.get("size", 0)) > 0]

        if not positions:
            return "📋 No open positions."

        parts = ["📋 <b>Open Positions</b>\n"]
        for p in positions:
            sym   = p["symbol"]
            side  = "Long 📈" if p["side"] == "Buy" else "Short 📉"
            entry = float(p["avgPrice"])
            mark  = float(p["markPrice"])
            pnl   = float(p.get("unrealisedPnl", 0))
            lev   = p.get("leverage", "?")
            tp    = float(p.get("takeProfit") or 0)
            sl    = float(p.get("stopLoss")   or 0)
            created_ms = int(p.get("createdTime", 0))
            age_h = (datetime.now(timezone.utc).timestamp() * 1000 - created_ms) / 3_600_000 if created_ms else 0

            progress_str = ""
            if tp and entry:
                total_dist = abs(tp - entry)
                toward_tp  = (mark - entry) if p["side"] == "Buy" else (entry - mark)
                progress   = max(0.0, toward_tp) / total_dist * 100 if total_dist else 0
                progress_str = f" | {progress:.0f}% to TP"

            pnl_icon = "🟢" if pnl >= 0 else "🔴"
            parts.append(
                f"<b>{sym}</b> {side} ×{lev}  ({age_h:.1f}h)\n"
                f"Entry ${entry:,.4f} → Mark ${mark:,.4f}\n"
                f"{pnl_icon} PnL ${pnl:+.2f}{progress_str}\n"
                f"SL ${sl:,.4f}  |  TP ${tp:,.4f}\n"
            )
        return "\n".join(parts)
    except Exception as e:
        return f"❌ Error fetching positions: {e}"


def cmd_trades() -> str:
    try:
        s        = _session()
        today_ms = int(datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        r        = s.get_closed_pnl(category="linear", limit=20)
        trades   = [t for t in r["result"]["list"]
                    if int(t.get("updatedTime", 0)) >= today_ms]

        if not trades:
            return "📈 No closed trades today yet."

        total_pnl = sum(float(t.get("closedPnl", 0)) for t in trades)
        wins      = sum(1 for t in trades if float(t.get("closedPnl", 0)) > 0)
        losses    = len(trades) - wins
        wr        = wins / len(trades) * 100 if trades else 0

        lines = [f"📈 <b>Today's Trades</b>  ({wins}W / {losses}L  {wr:.0f}%)\n"]
        for t in trades:
            pnl   = float(t.get("closedPnl", 0))
            sym   = t.get("symbol", "")
            side  = "Long" if t.get("side") == "Sell" else "Short"
            ts    = datetime.fromtimestamp(
                int(t.get("updatedTime", 0)) / 1000, tz=EAT
            ).strftime("%H:%M EAT")
            entry = float(t.get("avgEntryPrice", 0))
            exit_ = float(t.get("avgExitPrice",  0))
            icon  = "✅" if pnl >= 0 else "❌"
            lines.append(
                f"{icon} {ts}  <b>{sym}</b> {side}  ${pnl:+.2f}\n"
                f"   ${entry:,.4f} → ${exit_:,.4f}"
            )

        lines.append(f"\n<b>Total: ${total_pnl:+.2f}</b>")
        return "\n".join(lines)
    except Exception as e:
        return f"❌ Error: {e}"


def cmd_pnl() -> str:
    try:
        s        = _session()
        today_ms = int(datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        r        = s.get_closed_pnl(category="linear", limit=50)
        trades   = r["result"]["list"]

        all_pnl   = sum(float(t.get("closedPnl", 0)) for t in trades)
        today_pnl = sum(float(t.get("closedPnl", 0)) for t in trades
                        if int(t.get("updatedTime", 0)) >= today_ms)
        wins      = sum(1 for t in trades if float(t.get("closedPnl", 0)) > 0)
        wr        = wins / len(trades) * 100 if trades else 0

        w      = s.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]
        equity = float(w["totalEquity"])

        td_icon = "📈" if today_pnl >= 0 else "📉"
        at_icon = "📈" if all_pnl   >= 0 else "📉"

        return (
            f"💰 <b>PnL Summary</b>\n\n"
            f"{td_icon} Today:     <b>${today_pnl:+.2f}</b>\n"
            f"{at_icon} All-time:  <b>${all_pnl:+.2f}</b>\n\n"
            f"Equity:    ${equity:,.2f}\n"
            f"Win rate:  {wins}W / {len(trades)-wins}L  ({wr:.0f}%)\n"
            f"Trades:    {len(trades)} total"
        )
    except Exception as e:
        return f"❌ Error: {e}"


def cmd_signals() -> str:
    sig_file = PROJECT_DIR / "logs" / "market_signals.json"
    if not sig_file.exists():
        return "🔍 No scan data yet — first scan fires shortly."
    try:
        data = json.loads(sig_file.read_text())
        ts   = data.get("timestamp", "?")[:16].replace("T", " ")
        sigs = data.get("signals", [])
        acc  = data.get("account", {})

        # Age of scan
        try:
            scan_dt  = datetime.fromisoformat(data["timestamp"].replace("Z","")).replace(tzinfo=timezone.utc)
            age_min  = int((datetime.now(EAT) - scan_dt.astimezone(EAT)).total_seconds() / 60)
            age_str  = f"{age_min}m ago"
        except Exception:
            age_str = ""

        strong = [s for s in sigs if s.get("score", 0) >= 6 and s.get("htf_aligned")]
        below  = [s for s in sigs if s.get("score", 0) >= 4 and not s.get("htf_aligned")]
        skipped= [s for s in sigs if s.get("score", 0) < 4]

        # Convert scan timestamp to EAT for display
        try:
            scan_eat = datetime.fromisoformat(data["timestamp"].replace("Z","")).replace(tzinfo=timezone.utc).astimezone(EAT).strftime("%H:%M EAT")
        except Exception:
            scan_eat = ts
        lines = [
            f"🔍 <b>Latest Scan</b>  {scan_eat} ({age_str})\n"
            f"Equity ${acc.get('equity',0):.2f} | USDT {acc.get('usdt_pct',0):.1f}%\n"
        ]

        if strong:
            lines.append("🔥 <b>Will trade (STRONG, HTF aligned):</b>")
            for s in strong:
                lines.append(
                    f"  <b>{s['symbol']}</b> {s['bias'].upper()} [{s['score']}/9] ×{s['leverage']}\n"
                    f"  Entry ${s['entry']:.4f}  SL ${s['sl']:.4f}  TP ${s['tp']:.4f}"
                )
        else:
            lines.append("⏳ No STRONG HTF-aligned signals — holding cash.")

        if below:
            lines.append("\n⚠️ <b>HTF misaligned (skipped):</b>")
            for s in below:
                htf_w = s.get("htf_weekly","?")
                htf_d = s.get("htf_daily","?")
                lines.append(f"  {s['symbol']} {s['bias'].upper()} [{s['score']}/9]  W:{htf_w[0].upper()} D:{htf_d[0].upper()}")

        return "\n".join(lines)
    except Exception as e:
        return f"❌ Error reading signals: {e}"


def cmd_report() -> str:
    today  = datetime.now().strftime("%Y-%m-%d")
    j_file = PROJECT_DIR / "logs" / f"journal_{today}.md"

    if not j_file.exists():
        try:
            import subprocess
            subprocess.run(
                ["python3", str(PROJECT_DIR / "scripts" / "journal_auto.py")],
                cwd=str(PROJECT_DIR), timeout=30, capture_output=True,
            )
        except Exception:
            pass

    if j_file.exists():
        text = j_file.read_text()
        if len(text) > 3800:
            text = text[:3800] + "\n\n… (truncated, see full log)"
        return f"<pre>{text}</pre>"
    return "📓 No journal for today yet — runs at 2 AM."


def cmd_pause() -> str:
    _set_env_value("BOT_SIM", "true")
    return (
        "⏸️ <b>Trading PAUSED</b>\n"
        "BOT_SIM=true — next scan will dry-run only.\n"
        "Send /resume to go live again."
    )


def cmd_resume() -> str:
    _set_env_value("BOT_SIM", "false")
    return (
        "▶️ <b>Trading RESUMED</b>\n"
        "BOT_SIM=false — next scan will execute live orders."
    )


COMMANDS = {
    "/help":      cmd_help,
    "/start":     cmd_help,
    "/status":    cmd_status,
    "/positions": cmd_positions,
    "/trades":    cmd_trades,
    "/pnl":       cmd_pnl,
    "/signals":   cmd_signals,
    "/report":    cmd_report,
    "/pause":     cmd_pause,
    "/resume":    cmd_resume,
}


# ── Dispatcher ────────────────────────────────────────────────────────────

def _handle(update: dict):
    msg     = update.get("message", {})
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if chat_id != _CHAT_ID:
        return  # ignore messages from anyone else

    raw  = msg.get("text", "").strip()
    cmd  = raw.lower().split()[0] if raw else ""
    # strip @botname suffix if present (e.g. /status@mybot)
    cmd  = cmd.split("@")[0]

    handler = COMMANDS.get(cmd)
    if handler:
        try:
            reply = handler()
        except Exception as e:
            reply = f"❌ Command failed: {e}"
    else:
        reply = f"Unknown command: <code>{cmd}</code>\nSend /help for the list."

    _send(reply)


# ── Polling loop ──────────────────────────────────────────────────────────

def poll():
    """Long-polling loop — runs forever, never crashes the parent process."""
    offset = None
    while True:
        try:
            params: dict = {"timeout": 30, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            r       = requests.get(
                f"https://api.telegram.org/bot{_TOKEN}/getUpdates",
                params=params, timeout=36,
            )
            updates = r.json().get("result", [])
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    _handle(u)
                except Exception:
                    pass
        except Exception:
            time.sleep(5)


def _poll_with_restart():
    """Wraps poll() so the thread auto-restarts if poll() raises unexpectedly."""
    while True:
        try:
            poll()
        except Exception:
            time.sleep(10)


def start_telegram_thread():
    """Start polling as a self-restarting daemon thread. Called by monitor.py."""
    if not _TOKEN or not _CHAT_ID:
        return None
    t = threading.Thread(target=_poll_with_restart, daemon=True, name="telegram-bot")
    t.start()
    return t


# ── Standalone entry point ────────────────────────────────────────────────

if __name__ == "__main__":
    if not _TOKEN or not _CHAT_ID:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
        sys.exit(1)
    print("Telegram bot polling… (Ctrl+C to stop)")
    _send("🤖 Bot online. Send /help for commands.")
    poll()
