#!/usr/bin/env python3
"""
Trading bot monitor + scheduler.
Runs market scans (30 min), news updates (2 hrs), and journal (2 AM) automatically.
Press Ctrl+C to stop all tasks and exit cleanly.

Usage: python3 scripts/monitor.py
"""
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List

from dotenv import load_dotenv
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich import box

load_dotenv()
PROJECT_DIR = Path(__file__).parent.parent


def _bybit_session():
    from pybit.unified_trading import HTTP
    demo = os.getenv("BYBIT_DEMO", "true").lower() == "true"
    key_path = os.getenv("BYBIT_PRIVATE_KEY_PATH")
    use_rsa  = bool(key_path)
    secret   = Path(key_path).read_text().strip() if use_rsa else os.getenv("BYBIT_API_SECRET", "")
    return HTTP(
        demo=demo, testnet=False,
        api_key=os.getenv("BYBIT_API_KEY", ""),
        api_secret=secret,
        rsa_authentication=use_rsa,
    )

# Shared flag — set by get_portfolio() every 30 s.
# Used to show "(fast)" label when positions are open (launchd uses 5-min plist interval).
_positions_open: bool = False

LEVEL_STYLES = {
    "dim":       "dim",
    "normal":    "white",
    "highlight": "yellow",
    "success":   "green",
    "alert":     "bold green",
    "error":     "bold red",
}
SOURCE_STYLES = {
    "Scan":    "cyan",
    "News":    "yellow",
    "Journal": "magenta",
    "Monitor": "dim",
    "Step":    "bold green",
}


def classify_line(line: str) -> str:
    """Assign a display level to a log line based on its content."""
    low = line.lower()
    if line.startswith("[STEP]"):
        return "alert"
    if any(k in low for k in ("error", "failed", "exception", "traceback")):
        return "error"
    if any(k in low for k in ("invoking claude", "signals found", "scan complete")):
        return "alert"
    if line.startswith("[DONE]") or any(k in line for k in ("COMPLETE", "placed", "Order")):
        return "success"
    if line.startswith(("[READ]", "[RUN]", "[WRITE]", "[EDIT]", "[TOOL]")):
        return "dim"
    if any(k in low for k in ("decision:", "evaluating", "skipped:", "signal:", "positions:", "news ")):
        return "highlight"
    if any(k in low for k in ("← signal", "← ma cross", "oversold", "overbought")):
        return "highlight"
    if "===" in line or "───" in line:
        return "dim"
    return "normal"


# ── File-based log reader ──────────────────────────────────────────────────
# Reads from on-disk run_scan / run_news / run_journal logs so Claude's output
# is visible even when the monitor was not running during the scan.
_file_cache: List[tuple] = []
_file_cache_ts: float = 0.0


def _refresh_file_logs():
    global _file_cache, _file_cache_ts
    now = time.time()
    if now - _file_cache_ts < 8:        # re-read files at most every 8 s
        return
    _file_cache_ts = now

    log_dir = PROJECT_DIR / "logs"
    buckets = [
        ("run_scan_*.log",    "Scan",    2, 120),  # last 2 scan logs, 120 lines each
        ("run_news_*.log",    "News",    1, 20),
        ("run_journal_*.log", "Journal", 1, 30),
    ]
    entries: List[tuple] = []
    for pattern, source, n_files, n_lines in buckets:
        files = sorted(log_dir.glob(pattern))[-n_files:]
        for f in files:
            try:
                mtime = f.stat().st_mtime
                lines = f.read_text().splitlines()
                for line in lines[-n_lines:]:
                    line = line.strip()
                    if line:
                        entries.append((source, line, classify_line(line), mtime))
            except Exception:
                pass

    entries.sort(key=lambda x: x[3])
    _file_cache = entries


# ── Bot step state ────────────────────────────────────────────────────────
def _read_bot_state() -> dict:
    """Read the current bot step written by run_market_scan.sh."""
    try:
        return json.loads((PROJECT_DIR / "logs" / "bot_state.json").read_text())
    except Exception:
        return {"step": "idle", "phase": "Waiting for first scan", "ts": "—", "epoch": 0}


def _get_claude_step() -> str:
    """When Claude is running, return the most recent [STEP] marker from logs."""
    _refresh_file_logs()
    for _src, line, _lv, _ts in reversed(_file_cache):
        if line.startswith("[STEP]"):
            return line[6:].strip()
    return "Initializing..."


# ── Task definition (display-only — launchd is the scheduler) ─────────────
@dataclass
class Task:
    name: str
    label: str
    log_pattern: str               # glob for log files written by launchd
    interval_sec: Optional[int] = None
    fast_interval_sec: Optional[int] = None
    daily_time: Optional[str] = None

    def _latest_log(self) -> Optional[Path]:
        files = sorted((PROJECT_DIR / "logs").glob(self.log_pattern))
        return files[-1] if files else None

    @property
    def is_running(self) -> bool:
        f = self._latest_log()
        if not f:
            return False
        age = time.time() - f.stat().st_mtime
        if age > 300:
            return False
        try:
            lines = [l for l in f.read_text().splitlines() if l.strip()]
            for line in reversed(lines[-5:]):
                low = line.lower()
                if "finished" in low or "no signals" in low or "scan complete" in low:
                    return False
                if "started" in low:
                    return True
        except Exception:
            pass
        return age < 120

    @property
    def last_run(self) -> float:
        f = self._latest_log()
        return f.stat().st_mtime if f else 0.0

    @property
    def last_result(self) -> str:
        f = self._latest_log()
        if not f:
            return "Not run yet"
        try:
            lines = [l.strip() for l in f.read_text().splitlines() if l.strip()]
            for line in reversed(lines):
                if "===" not in line and "───" not in line:
                    return line[:50]
        except Exception:
            pass
        return "—"

    def _effective_interval(self) -> Optional[int]:
        if self.interval_sec is None:
            return None
        if self.fast_interval_sec and _positions_open:
            return self.fast_interval_sec
        return self.interval_sec

    def seconds_until_next(self) -> Optional[int]:
        interval = self._effective_interval()
        if interval is not None:
            elapsed = time.time() - self.last_run
            return max(0, int(interval - elapsed))
        if self.daily_time is not None:
            h, m = map(int, self.daily_time.split(":"))
            now = datetime.now()
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if target.timestamp() <= time.time():
                target += timedelta(days=1)
            return int(target.timestamp() - time.time())
        return None

    def next_run_label(self) -> str:
        secs = self.seconds_until_next()
        if secs is None:
            return "—"
        if secs == 0:
            return "now"
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        if h > 0:
            return f"{h}h {m}m"
        if m > 0:
            return f"{m}m {s}s"
        return f"{s}s"


# ── Task definitions (intervals mirror launchd plists) ─────────────────────
TASKS = [
    Task(
        name="market_scan",
        label="Scan",
        log_pattern="run_scan_*.log",
        interval_sec=1800,
        fast_interval_sec=300,
    ),
    Task(
        name="news_update",
        label="News",
        log_pattern="run_news_*.log",
        interval_sec=7200,
    ),
    Task(
        name="journal",
        label="Journal",
        log_pattern="run_journal_*.log",
        daily_time="02:00",
    ),
]


# ── Bybit portfolio ────────────────────────────────────────────────────────
def get_portfolio():
    global _positions_open
    try:
        s = _bybit_session()
        wallet = s.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]
        positions = [p for p in s.get_positions(category="linear", settleCoin="USDT")["result"]["list"]
                     if float(p.get("size", 0)) > 0]
        pending = [o for o in s.get_open_orders(category="linear", settleCoin="USDT")["result"]["list"]
                   if o.get("orderStatus") in ("New", "PartiallyFilled")]
        _positions_open = len(positions) > 0 or len(pending) > 0
        return wallet, positions, pending
    except Exception:
        return None, [], []


def count_todays_trades() -> int:
    """Count orders actually filled today via Bybit order history."""
    try:
        s = _bybit_session()
        start_ms = int(datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        total = 0
        for cat in ("linear", "spot"):
            try:
                r = s.get_order_history(category=cat, limit=50, startTime=start_ms)
                total += sum(1 for o in r["result"]["list"] if o.get("orderStatus") == "Filled")
            except Exception:
                pass
        return total
    except Exception:
        # Fallback: count log entries
        today = datetime.now().strftime("%Y-%m-%d")
        count = 0
        for prefix in ("spot", "perp"):
            f = PROJECT_DIR / f"logs/trades/{prefix}_{today}.md"
            if f.exists():
                count += f.read_text().count("## ")
        return count


def _bot_entry_prices() -> List[tuple]:
    """Return (symbol, entry_price) for every trade the bot scripts logged."""
    import re
    entries = []
    pattern = re.compile(
        r"— (?:SHORT|LONG|BUY|SELL) (\w+)\n- Qty:[^|]+\| Entry: \$([0-9,.]+)",
        re.IGNORECASE,
    )
    for f in (PROJECT_DIR / "logs" / "trades").glob("*.md"):
        try:
            for m in pattern.finditer(f.read_text()):
                entries.append((m.group(1), float(m.group(2).replace(",", ""))))
        except Exception:
            pass
    return entries


def get_performance():
    """Fetch closed-trade PnL stats — only trades the bot placed."""
    try:
        s = _bybit_session()
        resp   = s.get_closed_pnl(category="linear", limit=50)
        all_trades = resp["result"]["list"]
        if not all_trades:
            return {"trades": [], "total_pnl": 0, "today_pnl": 0,
                    "wins": 0, "losses": 0, "best": 0, "worst": 0}

        # Keep only trades whose entry price matches a bot trade-log entry.
        # Tolerance: $2 for BTC-scale, $0.50 for alts — covers minor fill slippage.
        bot_entries = _bot_entry_prices()
        def is_bot_trade(t) -> bool:
            if not bot_entries:
                return True        # no logs yet → show everything
            sym   = t.get("symbol", "")
            entry = float(t.get("avgEntryPrice", 0))
            tol   = 2.0 if "BTC" in sym else 0.5
            return any(s == sym and abs(e - entry) <= tol for s, e in bot_entries)

        trades = [t for t in all_trades if is_bot_trade(t)]

        if not trades:
            return {"trades": [], "total_pnl": 0, "today_pnl": 0,
                    "wins": 0, "losses": 0, "best": 0, "worst": 0}

        today_ms  = datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp() * 1000

        rows: List[dict] = []
        pnls: List[float] = []
        today_pnl = 0.0
        for t in trades:
            pnl  = float(t.get("closedPnl", 0))
            ts   = int(t.get("updatedTime", 0))
            side = t.get("side", "")
            direction = "Long" if side == "Sell" else "Short"
            rows.append({
                "symbol":    t.get("symbol", ""),
                "direction": direction,
                "entry":     float(t.get("avgEntryPrice", 0)),
                "exit":      float(t.get("avgExitPrice",  0)),
                "pnl":       pnl,
                "ts":        ts,
            })
            pnls.append(pnl)
            if ts >= today_ms:
                today_pnl += pnl

        wins   = sum(1 for p in pnls if p > 0)
        losses = len(pnls) - wins
        return {
            "trades":    rows[:8],
            "total_pnl": sum(pnls),
            "today_pnl": today_pnl,
            "wins":      wins,
            "losses":    losses,
            "best":      max(pnls),
            "worst":     min(pnls),
        }
    except Exception:
        return None


# ── Dashboard panels ───────────────────────────────────────────────────────
def panel_portfolio(wallet, positions) -> Panel:
    if wallet is None:
        return Panel("[dim]Bybit unreachable[/dim]", title="Portfolio",
                     border_style="red", box=box.ROUNDED)

    equity   = float(wallet.get("totalEquity", 0))
    available = float(wallet.get("totalAvailableBalance", 0))
    usdt     = next((float(c["walletBalance"]) for c in wallet["coin"] if c["coin"] == "USDT"), 0.0)
    usdt_pct = usdt / equity * 100 if equity > 0 else 0

    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim")
    t.add_column()
    t.add_row("Equity",    f"[bold cyan]${equity:,.2f}[/bold cyan]")
    t.add_row("Available", f"${available:,.2f}")
    t.add_row("USDT",      f"[{'green' if usdt_pct >= 20 else 'red'}]{usdt_pct:.1f}%  (${usdt:,.0f})[/]")
    t.add_row("Perps",     str(len(positions)))
    return Panel(t, title="[bold]Portfolio[/bold]", border_style="cyan", box=box.ROUNDED)


def panel_performance(perf) -> Panel:
    if perf is None:
        return Panel("[dim]Loading...[/dim]", title="Performance", border_style="yellow", box=box.ROUNDED)

    total   = perf["wins"] + perf["losses"]
    wr_pct  = perf["wins"] / total * 100 if total > 0 else 0
    wr_col  = "green" if wr_pct >= 50 else "red"
    tp_col  = "green" if perf["total_pnl"] >= 0 else "red"
    td_col  = "green" if perf["today_pnl"] >= 0 else "red"

    # Summary row
    summary = Table.grid(padding=(0, 2))
    summary.add_column(style="dim"); summary.add_column()
    summary.add_row("All-time PnL", f"[{tp_col} bold]${perf['total_pnl']:+,.2f}[/]")
    summary.add_row("Today PnL",    f"[{td_col}]${perf['today_pnl']:+,.2f}[/]")
    summary.add_row(
        "Win rate",
        f"[{wr_col} bold]{perf['wins']}W / {perf['losses']}L  ({wr_pct:.0f}%)[/]",
    )
    summary.add_row(
        "Best / Worst",
        f"[green]+${perf['best']:.2f}[/]  [dim]/[/]  [red]-${abs(perf['worst']):.2f}[/]",
    )

    # Recent trades table
    trades_t = Table(box=box.SIMPLE, show_header=True, header_style="bold dim", padding=(0, 1))
    trades_t.add_column("Symbol",  width=9)
    trades_t.add_column("Dir",     width=6)
    trades_t.add_column("Entry",   justify="right", width=11)
    trades_t.add_column("Exit",    justify="right", width=11)
    trades_t.add_column("PnL",     justify="right", width=10)
    trades_t.add_column("Time",    width=12)

    for r in perf["trades"]:
        pnl_s = (f"[green]+${r['pnl']:.2f}[/green]" if r["pnl"] >= 0
                 else f"[red]-${abs(r['pnl']):.2f}[/red]")
        dir_s = "[green]Long[/green]" if r["direction"] == "Long" else "[red]Short[/red]"
        ts_s  = (datetime.fromtimestamp(r["ts"] / 1000).strftime("%m-%d %H:%M")
                 if r["ts"] else "—")
        trades_t.add_row(r["symbol"], dir_s,
                         f"${r['entry']:,.2f}", f"${r['exit']:,.2f}",
                         pnl_s, ts_s)

    from rich.console import Group as RGroup
    return Panel(RGroup(summary, trades_t),
                 title="[bold]Bot Performance[/bold]", border_style="yellow", box=box.ROUNDED)


def panel_tasks(tasks: List[Task]) -> Panel:
    from rich.console import Group as RGroup

    # ── Current bot step ──────────────────────────────────────────────────
    state = _read_bot_state()
    step  = state.get("step", "idle")
    phase = state.get("phase", "—")
    ts    = state.get("ts",   "—")

    # When Claude is active, dig into logs for the fine-grained phase
    if step == "claude_active":
        claude_step = _get_claude_step()
        phase = f"Claude → {claude_step}"

    STEP_ICONS = {
        "idle":         ("○", "dim"),
        "scanning":     ("◐", "cyan bold"),
        "no_signals":   ("○", "dim green"),
        "claude_active":("●", "bold yellow"),
        "error":        ("✗", "bold red"),
    }
    icon, color = STEP_ICONS.get(step, ("○", "dim"))
    step_label  = step.upper().replace("_", " ")

    step_grid = Table.grid(padding=(0, 2))
    step_grid.add_column(style="dim", width=10)
    step_grid.add_column()
    step_grid.add_row(
        "Bot step",
        f"[{color}]{icon} {step_label}[/{color}]  [dim]{phase}[/dim]  [dim white]{ts}[/dim white]",
    )

    # ── Scheduled tasks ───────────────────────────────────────────────────
    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim", width=10)
    t.add_column(width=12)
    t.add_column(width=14)
    t.add_column()

    for task in tasks:
        if task.is_running:
            status = "[bold yellow]● Running[/bold yellow]"
        else:
            secs = task.seconds_until_next()
            status = "[green]● Idle[/green]" if secs and secs > 60 else "[cyan]● Due soon[/cyan]"

        last = (datetime.fromtimestamp(task.last_run).strftime("%H:%M:%S")
                if task.last_run > 0 else "—")
        nxt    = task.next_run_label()
        result = task.last_result[:45]
        fast_tag = " [bold yellow](fast)[/bold yellow]" if (
            task.fast_interval_sec and _positions_open and task.interval_sec
        ) else ""
        t.add_row(task.label, status, f"next {nxt}{fast_tag}", f"[dim]{last}  {result}[/dim]")

    return Panel(
        RGroup(step_grid, Text(""), t),
        title="[bold]Schedule[/bold]", border_style="green", box=box.ROUNDED,
    )


def panel_positions(wallet, positions, pending: List[dict] = None) -> Optional[Panel]:
    # Spot coin holdings (non-USDT coins with positive balance)
    spot_rows = []
    if wallet:
        for c in wallet.get("coin", []):
            if c["coin"] == "USDT":
                continue
            qty = float(c.get("walletBalance", 0))
            usd = float(c.get("usdValue", 0))
            if qty < 1e-8 or usd < 0.01:
                continue
            price = usd / qty if qty > 0 else 0
            spot_rows.append((c["coin"], qty, usd, price))

    if pending is None:
        pending = []

    if not positions and not spot_rows and not pending:
        return None

    t = Table(box=box.SIMPLE, show_header=True, header_style="bold dim", padding=(0, 1))
    t.add_column("Type",      width=8)
    t.add_column("Symbol",    width=10)
    t.add_column("Dir",       width=7)
    t.add_column("Entry",     justify="right", width=11)
    t.add_column("Mark",      justify="right", width=11)
    t.add_column("Value",     justify="right", width=10)
    t.add_column("Stop Loss", justify="right", width=11)
    t.add_column("Take Prof", justify="right", width=11)
    t.add_column("PnL",       justify="right", width=16)

    def fmt_price(val: str) -> str:
        try:
            f = float(val)
            return f"${f:,.2f}" if f > 0 else "[dim]—[/dim]"
        except (ValueError, TypeError):
            return "[dim]—[/dim]"

    # ── Perp futures ─────────────────────────────────────────────────────
    for p in positions:
        pnl      = float(p.get("unrealisedPnl", 0))
        entry    = float(p.get("avgPrice", 0))
        mark     = float(p.get("markPrice", 0))
        size     = float(p.get("size", 0))
        notional = mark * size   # live market value of position
        roi_pct  = (pnl / (entry * size) * 100) if entry * size > 0 else 0

        pnl_col  = "green" if pnl >= 0 else "red"
        sign     = "+" if pnl >= 0 else "-"
        pnl_s    = f"[{pnl_col}]{sign}${abs(pnl):.2f} ({roi_pct:+.2f}%)[/{pnl_col}]"

        side  = p.get("side", "")
        lev   = p.get("leverage", "?")
        dir_s = "[green]Long[/green]" if side == "Buy" else "[red]Short[/red]"

        t.add_row(
            f"[cyan]Fut {lev}x[/cyan]",
            p["symbol"],
            dir_s,
            f"${entry:,.2f}",
            f"${mark:,.2f}",
            f"[dim]${notional:,.2f}[/dim]",
            fmt_price(p.get("stopLoss",   "")),
            fmt_price(p.get("takeProfit", "")),
            pnl_s,
        )

    # ── Spot holdings ─────────────────────────────────────────────────────
    for coin, qty, usd, price in spot_rows:
        t.add_row(
            "[yellow]Spot[/yellow]",
            f"{coin}USDT",
            "[green]Long[/green]",
            "[dim]—[/dim]",
            f"${price:,.2f}",
            f"[dim]${usd:,.2f}[/dim]",
            "[dim]—[/dim]",
            "[dim]—[/dim]",
            "[dim]—[/dim]",
        )

    # ── Pending limit orders ───────────────────────────────────────────────
    for o in pending:
        side      = o.get("side", "")
        dir_s     = "[green]Long[/green]"  if side == "Buy"  else "[red]Short[/red]"
        lev       = o.get("leverage", "?")
        sl        = fmt_price(o.get("stopLoss",   ""))
        tp        = fmt_price(o.get("takeProfit", ""))
        limit_px  = float(o.get("price", 0))
        qty_str   = o.get("qty", "")
        notional  = limit_px * float(qty_str) if qty_str else 0
        t.add_row(
            f"[dim]Pend {lev}x[/dim]",
            o.get("symbol", ""),
            dir_s,
            f"[dim]${limit_px:,.2f}[/dim]",
            "[dim]awaiting fill[/dim]",
            f"[dim]${notional:,.2f}[/dim]",
            sl,
            tp,
            "[dim yellow]● pending[/dim yellow]",
        )

    return Panel(t, title="[bold]Positions[/bold]", border_style="cyan", box=box.ROUNDED)


def panel_log() -> Panel:
    _refresh_file_logs()
    entries = _file_cache[-50:]

    if not entries:
        return Panel(
            "[dim]No log data yet — waiting for first scan...[/dim]",
            title="[bold]Claude + Task Log[/bold]", border_style="blue", box=box.ROUNDED,
        )

    text = Text()
    prev_ts = 0.0
    for source, line, level, ts in entries:
        # Print a faint time separator when the timestamp jumps > 5 minutes
        if ts - prev_ts > 300 and prev_ts > 0:
            gap_str = datetime.fromtimestamp(ts).strftime("%H:%M")
            text.append(f"{'─'*12} {gap_str} {'─'*12}\n", style="dim")
        prev_ts = ts

        ts_str  = datetime.fromtimestamp(ts).strftime("%H:%M:%S")
        s_style = SOURCE_STYLES.get(source, "dim")
        l_style = LEVEL_STYLES.get(level, "white")
        text.append(f"{ts_str} ", style="dim")
        text.append(f"[{source:>7}] ", style=s_style)
        text.append(line + "\n", style=l_style)

    return Panel(text, title="[bold]Claude + Task Log[/bold]", border_style="blue", box=box.ROUNDED)


def build_screen(wallet, positions, pending, tasks, tick):
    now   = datetime.now().strftime("%Y-%m-%d  %H:%M:%S")
    mode  = "DEMO" if os.getenv("BYBIT_DEMO", "true").lower() == "true" else "LIVE"
    mc    = "yellow" if mode == "DEMO" else "bold red"
    trades = count_todays_trades()

    header = Panel(
        f"[bold white]Bybit Trading Bot[/bold white]  ·  [{mc}]{mode}[/]  ·  "
        f"[dim]{now}[/dim]  ·  "
        f"[dim]trades today: {trades}/6[/dim]",
        box=box.HORIZONTALS, border_style="dim",
    )

    from rich.columns import Columns
    top = Columns([panel_portfolio(wallet, positions), panel_tasks(tasks)], equal=True)
    pos  = panel_positions(wallet, positions, pending)
    perf = build_screen._perf  # refreshed in main loop
    log_p = panel_log()

    parts = [header, top, panel_performance(perf)]
    if pos:
        parts.append(pos)
    parts.append(log_p)
    return Group(*parts)


# ── Entry point ────────────────────────────────────────────────────────────
def main():
    console = Console()

    console.print("[dim]Starting trading bot monitor (display only — launchd runs tasks)...[/dim]")
    wallet, positions, pending = get_portfolio()
    build_screen._perf = get_performance()

    tick = 0
    try:
        with Live(console=console, refresh_per_second=2, screen=True) as live:
            while True:
                tick += 1
                # Portfolio: every 5 s when positions open (live PnL), 30 s when flat
                if _positions_open or tick % 6 == 1:
                    wallet, positions, pending = get_portfolio()
                if tick % 12 == 1:                       # every 60 s — performance
                    build_screen._perf = get_performance()
                live.update(build_screen(wallet, positions, pending, TASKS, tick))
                time.sleep(5)

    except KeyboardInterrupt:
        console.print("\n[dim]Monitor closed. launchd tasks continue running in background.[/dim]")


if __name__ == "__main__":
    main()
