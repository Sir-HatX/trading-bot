#!/usr/bin/env python3
"""
Trading bot monitor + scheduler.
Runs market scans (every 30 min), news updates (every 2 hrs), and journal (2 AM)
by launching the shell scripts directly — no launchd required.

Usage: python3 scripts/monitor.py
       Press Ctrl+C to stop all tasks and exit cleanly.
"""
import json
import os
import subprocess
import threading
import time
import warnings
warnings.filterwarnings("ignore", module=r"urllib3")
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

# Tasks currently running — updated by Scheduler, read by Task.is_running
_running_tasks: set = set()

# Shared flag — set by get_portfolio() every refresh tick.
# Fast-mode scan interval kicks in when positions are open.
_positions_open: bool = False


def _bybit_session():
    from pybit.unified_trading import HTTP
    demo    = os.getenv("BYBIT_DEMO", "true").lower() == "true"
    key_path = os.getenv("BYBIT_PRIVATE_KEY_PATH")
    use_rsa  = bool(key_path)
    secret   = Path(key_path).read_text().strip() if use_rsa else os.getenv("BYBIT_API_SECRET", "")
    return HTTP(
        demo=demo, testnet=False,
        api_key=os.getenv("BYBIT_API_KEY", ""),
        api_secret=secret,
        rsa_authentication=use_rsa,
    )


LEVEL_STYLES = {
    "dim":       "dim",
    "normal":    "white",
    "highlight": "yellow",
    "success":   "green",
    "alert":     "bold green",
    "error":     "bold red",
}
SOURCE_STYLES = {
    "Scan":   "cyan",
    "Trader": "bold green",
    "Monitor": "dim",
}


def classify_line(line: str) -> str:
    low = line.lower()
    # Suppress harmless macOS urllib3/LibreSSL noise
    if "notopenssl" in low or "libressl" in low or "warnings.warn(" in low:
        return "dim"
    if any(k in low for k in ("error", "failed", "exception", "traceback")):
        return "error"
    if any(k in low for k in ("order placed", "✓ order", "✓ closed", "✓ updated",
                               "trade placed", "scan complete", "done [")):
        return "success"
    if any(k in low for k in ("[pass]", "[fail]", "halt", "emergency")):
        return "highlight" if "[pass]" in low else "error"
    if any(k in low for k in ("evaluating", "skipped:", "signal:", "strong [",
                               "valid [", "← signal", "oversold", "overbought")):
        return "highlight"
    if "===" in line or "───" in line or "═══" in line:
        return "dim"
    return "normal"


# ── File-based log reader ──────────────────────────────────────────────────
_file_cache: List[tuple] = []
_file_cache_ts: float = 0.0


def _refresh_file_logs():
    global _file_cache, _file_cache_ts
    now = time.time()
    if now - _file_cache_ts < 8:
        return
    _file_cache_ts = now

    log_dir = PROJECT_DIR / "logs"
    buckets = [
        ("run_scan_*.log",    "Scan",   2, 80),
        ("auto_trader_*.log", "Trader", 2, 60),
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


# ── Bot step state ─────────────────────────────────────────────────────────
def _read_bot_state() -> dict:
    try:
        return json.loads((PROJECT_DIR / "logs" / "bot_state.json").read_text())
    except Exception:
        return {"step": "idle", "phase": "Waiting for first scan", "ts": "—", "epoch": 0}


# ── Task definition ────────────────────────────────────────────────────────
@dataclass
class Task:
    name: str
    label: str
    script: str                          # filename inside scripts/
    log_pattern: str
    interval_sec: Optional[int] = None
    fast_interval_sec: Optional[int] = None
    daily_time: Optional[str] = None     # "HH:MM" — fires once per day at this time

    def _latest_log(self) -> Optional[Path]:
        files = sorted((PROJECT_DIR / "logs").glob(self.log_pattern))
        return files[-1] if files else None

    @property
    def is_running(self) -> bool:
        return self.name in _running_tasks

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

    def seconds_until_next(self, last_fired: float) -> Optional[int]:
        now = time.time()

        if self.interval_sec is not None:
            interval = (self.fast_interval_sec
                        if self.fast_interval_sec and _positions_open
                        else self.interval_sec)
            reference = max(last_fired, self.last_run)
            return max(0, int(interval - (now - reference)))

        if self.daily_time is not None:
            h, m = map(int, self.daily_time.split(":"))
            target = datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
            if target.timestamp() <= now:
                target += timedelta(days=1)
            return int(target.timestamp() - now)

        return None

    def next_run_label(self, last_fired: float) -> str:
        secs = self.seconds_until_next(last_fired)
        if secs is None:
            return "—"
        if secs == 0:
            return "now"
        h, rem = divmod(secs, 3600)
        m, s   = divmod(rem, 60)
        if h > 0:
            return f"{h}h {m}m"
        if m > 0:
            return f"{m}m {s}s"
        return f"{s}s"


# ── Task definitions ───────────────────────────────────────────────────────
TASKS = [
    Task(
        name="market_scan",
        label="Scan",
        script="run_market_scan.sh",
        log_pattern="run_scan_*.log",
        interval_sec=1800,
        fast_interval_sec=300,
    ),
]


# ── Scheduler ──────────────────────────────────────────────────────────────
class Scheduler:
    """Fires tasks at their configured intervals in background threads."""

    TICK = 30  # seconds between schedule checks

    def __init__(self, tasks: List[Task]):
        self.tasks      = tasks
        self._procs:    dict = {}          # name → Popen
        self._last_fired: dict = {t.name: 0.0 for t in tasks}
        self._stop      = threading.Event()
        self._thread    = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        for proc in self._procs.values():
            try:
                proc.terminate()
            except Exception:
                pass

    # ── Internal ──────────────────────────────────────────────────────────
    def _loop(self):
        # Fire any overdue tasks immediately on startup
        for task in self.tasks:
            if self._is_due(task):
                self._fire(task)

        while not self._stop.wait(self.TICK):
            for task in self.tasks:
                if self._is_due(task):
                    self._fire(task)

    def _is_due(self, task: Task) -> bool:
        if task.name in _running_tasks:
            return False

        now        = time.time()
        last_fired = self._last_fired[task.name]

        if task.interval_sec is not None:
            interval  = (task.fast_interval_sec
                         if task.fast_interval_sec and _positions_open
                         else task.interval_sec)
            # Only use this process's own fire record — ignore log file mtime
            # so restarting monitor always triggers a fresh scan immediately
            return (now - last_fired) >= interval

        if task.daily_time is not None:
            h, m = map(int, task.daily_time.split(":"))
            target_today = datetime.now().replace(
                hour=h, minute=m, second=0, microsecond=0
            ).timestamp()
            in_window   = abs(now - target_today) <= (self.TICK + 5)
            not_recent  = (now - last_fired) > 23 * 3600
            return in_window and not_recent

        return False

    def _fire(self, task: Task):
        script = PROJECT_DIR / "scripts" / task.script
        _running_tasks.add(task.name)
        self._last_fired[task.name] = time.time()

        proc = subprocess.Popen(
            ["/bin/bash", str(script)],
            cwd=str(PROJECT_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._procs[task.name] = proc
        threading.Thread(
            target=self._wait, args=(task.name, proc), daemon=True
        ).start()

    def _wait(self, name: str, proc: subprocess.Popen):
        proc.wait()
        _running_tasks.discard(name)
        self._procs.pop(name, None)

    def last_fired(self, task: Task) -> float:
        return self._last_fired[task.name]


# ── Bybit portfolio ────────────────────────────────────────────────────────
def get_portfolio():
    global _positions_open
    try:
        s = _bybit_session()
        wallet    = s.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]
        positions = [p for p in s.get_positions(category="linear", settleCoin="USDT")["result"]["list"]
                     if float(p.get("size", 0)) > 0]
        pending   = [o for o in s.get_open_orders(category="linear", settleCoin="USDT")["result"]["list"]
                     if o.get("orderStatus") in ("New", "PartiallyFilled")]
        _positions_open = len(positions) > 0 or len(pending) > 0
        return wallet, positions, pending
    except Exception:
        return None, [], []


def count_todays_trades() -> int:
    try:
        s        = _bybit_session()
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
        import re
        today = datetime.now().strftime("%Y-%m-%d")
        count = 0
        for prefix in ("spot", "perp"):
            f = PROJECT_DIR / f"logs/trades/{prefix}_{today}.md"
            if f.exists():
                count += f.read_text().count("## ")
        return count


def _bot_entries() -> List[tuple]:
    """
    Return list of (symbol, entry_price) for auto_trader entries only.
    Auto_trader entries: have 'Order ID:' AND no 'Portfolio at time:'.
    """
    import re
    results = []
    header_re = re.compile(r"## [^\n]+— (?:SHORT|LONG) (\w+)", re.IGNORECASE)
    entry_re  = re.compile(r"Entry: \$([0-9,.]+)")
    oid_re    = re.compile(r"Order ID:", re.IGNORECASE)
    for f in sorted((PROJECT_DIR / "logs" / "trades").glob("perp_*.md")):
        try:
            content = f.read_text()
            blocks  = re.split(r"\n(?=## )", content)
            for block in blocks:
                if "Portfolio at time:" in block:
                    continue   # Claude-era with explicit marker
                if not oid_re.search(block):
                    continue   # No Order ID = old Claude entry without marker
                hm = header_re.search(block)
                em = entry_re.search(block)
                if hm and em:
                    sym   = hm.group(1)
                    price = float(em.group(1).replace(",", ""))
                    results.append((sym, price))
        except Exception:
            pass
    return results


def _sim_perf_from_file():
    """Read simulated trade history from logs/sim_trades.json."""
    sim_file = PROJECT_DIR / "logs" / "sim_trades.json"
    try:
        trades = json.loads(sim_file.read_text()) if sim_file.exists() else []
    except Exception:
        trades = []
    if not trades:
        return {"trades": [], "total_pnl": 0, "today_pnl": 0,
                "wins": 0, "losses": 0, "best": 0, "worst": 0}
    today_ms  = datetime.now().replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    all_pnls  = [t["pnl"] for t in trades]
    today_pnl = sum(t["pnl"] for t in trades if t.get("exit_ts", 0) >= today_ms)
    wins      = sum(1 for p in all_pnls if p > 0)
    rows      = [
        {
            "symbol":    t["symbol"],
            "direction": "Long" if t["bias"] == "long" else "Short",
            "entry":     t["entry"], "exit": t["exit"],
            "pnl":       t["pnl"],   "ts":   t.get("exit_ts", 0),
        }
        for t in reversed(trades[-8:])
    ]
    return {
        "trades":    rows,
        "total_pnl": sum(all_pnls),
        "today_pnl": today_pnl,
        "wins":      wins,
        "losses":    len(all_pnls) - wins,
        "best":      max(all_pnls) if all_pnls else 0,
        "worst":     min(all_pnls) if all_pnls else 0,
    }


def get_performance():
    if os.getenv("BOT_SIM", "false").lower() == "true":
        return _sim_perf_from_file()
    try:
        s          = _bybit_session()
        all_trades = s.get_closed_pnl(category="linear", limit=50)["result"]["list"]
        if not all_trades:
            return {"trades": [], "total_pnl": 0, "today_pnl": 0,
                    "wins": 0, "losses": 0, "best": 0, "worst": 0}

        bot_entries = _bot_entries()   # [(symbol, entry_price), ...]

        def is_bot_trade(t) -> bool:
            sym        = t.get("symbol", "")
            avg_entry  = float(t.get("avgEntryPrice", 0))
            # Match on symbol + entry price within 0.6%
            # (wider tolerance for partial-fill averages)
            return any(
                s == sym and avg_entry > 0 and abs(avg_entry - p) / avg_entry <= 0.006
                for s, p in bot_entries
            )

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
            rows.append({
                "symbol":    t.get("symbol", ""),
                "direction": "Long" if side == "Sell" else "Short",
                "entry":     float(t.get("avgEntryPrice", 0)),
                "exit":      float(t.get("avgExitPrice",  0)),
                "pnl":       pnl,
                "ts":        ts,
            })
            pnls.append(pnl)
            if ts >= today_ms:
                today_pnl += pnl

        wins = sum(1 for p in pnls if p > 0)
        return {
            "trades":    rows[:8],
            "total_pnl": sum(pnls),
            "today_pnl": today_pnl,
            "wins":      wins,
            "losses":    len(pnls) - wins,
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

    equity    = float(wallet.get("totalEquity", 0))
    available = float(wallet.get("totalAvailableBalance", 0))
    usdt      = next((float(c["walletBalance"]) for c in wallet["coin"] if c["coin"] == "USDT"), 0.0)
    usdt_pct  = usdt / equity * 100 if equity > 0 else 0

    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim")
    t.add_column()
    t.add_row("Equity",    f"[bold cyan]${equity:,.2f}[/bold cyan]")
    t.add_row("Available", f"${available:,.2f}")
    t.add_row("USDT",      f"[{'green' if usdt_pct >= 10 else 'red'}]{usdt_pct:.1f}%  (${usdt:,.0f})[/]")
    t.add_row("Perps",     str(len(positions)))
    return Panel(t, title="[bold]Portfolio[/bold]", border_style="cyan", box=box.ROUNDED)


def panel_performance(perf) -> Panel:
    sim_mode = os.getenv("BOT_SIM", "false").lower() == "true"
    title    = "[bold][cyan]Simulated[/cyan] Performance[/bold]" if sim_mode else "[bold]Performance[/bold]"

    if perf is None:
        return Panel("[dim]Loading...[/dim]", title=title,
                     border_style="yellow", box=box.ROUNDED)

    total  = perf["wins"] + perf["losses"]
    wr_pct = perf["wins"] / total * 100 if total > 0 else 0
    wr_col = "green" if wr_pct >= 50 else "red"
    tp_col = "green" if perf["total_pnl"] >= 0 else "red"
    td_col = "green" if perf["today_pnl"] >= 0 else "red"

    # Show open sim positions count when in sim mode
    sim_open = 0
    if sim_mode:
        try:
            sim_pos = json.loads((PROJECT_DIR / "logs" / "sim_positions.json").read_text())
            sim_open = len(sim_pos)
        except Exception:
            pass

    summary = Table.grid(padding=(0, 2))
    summary.add_column(style="dim"); summary.add_column()
    summary.add_row("All-time PnL", f"[{tp_col} bold]${perf['total_pnl']:+,.2f}[/]")
    summary.add_row("Today PnL",    f"[{td_col}]${perf['today_pnl']:+,.2f}[/]")
    summary.add_row("Win rate",
        f"[{wr_col} bold]{perf['wins']}W / {perf['losses']}L  ({wr_pct:.0f}%)[/]")
    summary.add_row("Best / Worst",
        f"[green]+${perf['best']:.2f}[/]  [dim]/[/]  [red]-${abs(perf['worst']):.2f}[/]")
    if sim_mode:
        summary.add_row("Open (sim)", f"[cyan]{sim_open} position{'s' if sim_open != 1 else ''}[/cyan]")

    trades_t = Table(box=box.SIMPLE, show_header=True, header_style="bold dim", padding=(0, 1))
    trades_t.add_column("Symbol",  width=9)
    trades_t.add_column("Dir",     width=6)
    trades_t.add_column("Entry",   justify="right", width=11)
    trades_t.add_column("Exit",    justify="right", width=11)
    trades_t.add_column("PnL",     justify="right", width=10)
    trades_t.add_column("Reason" if sim_mode else "Time", width=18)

    for r in perf["trades"]:
        pnl_s = (f"[green]+${r['pnl']:.2f}[/green]" if r["pnl"] >= 0
                 else f"[red]-${abs(r['pnl']):.2f}[/red]")
        dir_s = "[green]Long[/green]" if r["direction"] == "Long" else "[red]Short[/red]"
        last_col = (r.get("reason", "—") if sim_mode
                    else (datetime.fromtimestamp(r["ts"] / 1000).strftime("%m-%d %H:%M")
                          if r.get("ts") else "—"))
        trades_t.add_row(r["symbol"], dir_s,
                         f"${r['entry']:,.2f}", f"${r['exit']:,.2f}", pnl_s, last_col)

    if sim_mode and not perf["trades"]:
        from rich.text import Text as RText
        return Panel(Group(summary, RText("\n  [dim]No simulated trades closed yet[/dim]", justify="left")),
                     title=title, border_style="yellow", box=box.ROUNDED)

    return Panel(Group(summary, trades_t), title=title, border_style="yellow", box=box.ROUNDED)


def panel_tasks(tasks: List[Task], scheduler: "Scheduler") -> Panel:
    state = _read_bot_state()
    step  = state.get("step", "idle")
    phase = state.get("phase", "—")
    ts    = state.get("ts",   "—")

    STEP_ICONS = {
        "idle":     ("○", "dim"),
        "scanning": ("◐", "cyan bold"),
        "trading":  ("●", "bold green"),
        "error":    ("✗", "bold red"),
    }
    icon, color = STEP_ICONS.get(step, ("○", "dim"))

    step_grid = Table.grid(padding=(0, 2))
    step_grid.add_column(style="dim", width=10)
    step_grid.add_column()
    step_grid.add_row(
        "Bot step",
        f"[{color}]{icon} {step.upper().replace('_', ' ')}[/{color}]  "
        f"[dim]{phase}[/dim]  [dim white]{ts}[/dim white]",
    )

    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim", width=10)
    t.add_column(width=14)
    t.add_column(width=14)
    t.add_column()

    for task in tasks:
        lf = scheduler.last_fired(task)

        if task.is_running:
            status = "[bold yellow]● Running[/bold yellow]"
        else:
            secs   = task.seconds_until_next(lf)
            status = ("[cyan]● Due soon[/cyan]" if secs is not None and secs <= 60
                      else "[green]● Idle[/green]")

        last   = datetime.fromtimestamp(lf).strftime("%H:%M:%S") if lf > 0 else "—"
        nxt    = task.next_run_label(lf)
        result = task.last_result[:45]
        fast_tag = (" [bold yellow](fast)[/bold yellow]"
                    if task.fast_interval_sec and _positions_open else "")
        t.add_row(task.label, status, f"next {nxt}{fast_tag}", f"[dim]{last}  {result}[/dim]")

    return Panel(
        Group(step_grid, Text(""), t),
        title="[bold]Schedule[/bold]", border_style="green", box=box.ROUNDED,
    )


def panel_positions(wallet, positions, pending: List[dict] = None) -> Optional[Panel]:
    spot_rows = []
    if wallet:
        for c in wallet.get("coin", []):
            if c["coin"] == "USDT":
                continue
            qty = float(c.get("walletBalance", 0))
            usd = float(c.get("usdValue", 0))
            if qty < 1e-8 or usd < 0.01:
                continue
            spot_rows.append((c["coin"], qty, usd, usd / qty if qty > 0 else 0))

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

    for p in positions:
        pnl      = float(p.get("unrealisedPnl", 0))
        entry    = float(p.get("avgPrice", 0))
        mark     = float(p.get("markPrice", 0))
        size     = float(p.get("size", 0))
        notional = mark * size
        roi_pct  = (pnl / (entry * size) * 100) if entry * size > 0 else 0
        pnl_col  = "green" if pnl >= 0 else "red"
        sign     = "+" if pnl >= 0 else "-"
        side     = p.get("side", "")
        t.add_row(
            f"[cyan]Fut {p.get('leverage', '?')}x[/cyan]",
            p["symbol"],
            "[green]Long[/green]" if side == "Buy" else "[red]Short[/red]",
            f"${entry:,.2f}", f"${mark:,.2f}", f"[dim]${notional:,.2f}[/dim]",
            fmt_price(p.get("stopLoss",   "")),
            fmt_price(p.get("takeProfit", "")),
            f"[{pnl_col}]{sign}${abs(pnl):.2f} ({roi_pct:+.2f}%)[/{pnl_col}]",
        )

    for coin, qty, usd, price in spot_rows:
        t.add_row("[yellow]Spot[/yellow]", f"{coin}USDT", "[green]Long[/green]",
                  "[dim]—[/dim]", f"${price:,.2f}", f"[dim]${usd:,.2f}[/dim]",
                  "[dim]—[/dim]", "[dim]—[/dim]", "[dim]—[/dim]")

    for o in pending:
        side     = o.get("side", "")
        lev      = o.get("leverage", "?")
        limit_px = float(o.get("price", 0))
        qty_str  = o.get("qty", "")
        notional = limit_px * float(qty_str) if qty_str else 0
        t.add_row(
            f"[dim]Pend {lev}x[/dim]", o.get("symbol", ""),
            "[green]Long[/green]" if side == "Buy" else "[red]Short[/red]",
            f"[dim]${limit_px:,.2f}[/dim]", "[dim]awaiting fill[/dim]",
            f"[dim]${notional:,.2f}[/dim]",
            fmt_price(o.get("stopLoss",   "")),
            fmt_price(o.get("takeProfit", "")),
            "[dim yellow]● pending[/dim yellow]",
        )

    return Panel(t, title="[bold]Positions[/bold]", border_style="cyan", box=box.ROUNDED)


def panel_log() -> Panel:
    _refresh_file_logs()
    entries = _file_cache[-50:]

    if not entries:
        return Panel(
            "[dim]No log data yet — first scan fires shortly...[/dim]",
            title="[bold]Bot Log[/bold]", border_style="blue", box=box.ROUNDED,
        )

    text     = Text()
    prev_ts  = 0.0
    for source, line, level, ts in entries:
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

    return Panel(text, title="[bold]Bot Log[/bold]", border_style="blue", box=box.ROUNDED)


def build_screen(wallet, positions, pending, tasks, scheduler, tick):
    now    = datetime.now().strftime("%Y-%m-%d  %H:%M:%S")
    demo   = os.getenv("BYBIT_DEMO", "true").lower() == "true"
    sim    = os.getenv("BOT_SIM",    "false").lower() == "true"
    if demo:
        mode, mc = "DEMO",       "yellow"
    elif sim:
        mode, mc = "SIMULATION", "bold cyan"
    else:
        mode, mc = "LIVE",       "bold red"
    trades = count_todays_trades()

    header = Panel(
        f"[bold white]Bybit Trading Bot[/bold white]  ·  [{mc}]{mode}[/]  ·  "
        f"[dim]{now}[/dim]  ·  [dim]trades today: {trades}[/dim]",
        box=box.HORIZONTALS, border_style="dim",
    )

    from rich.columns import Columns
    top  = Columns([panel_portfolio(wallet, positions), panel_tasks(tasks, scheduler)], equal=True)
    pos  = panel_positions(wallet, positions, pending)
    perf = build_screen._perf

    parts = [header, top, panel_performance(perf)]
    if pos:
        parts.append(pos)
    parts.append(panel_log())
    return Group(*parts)


# ── Clean startup — kill stale processes from any previous run ─────────────
def _kill_previous():
    """Kill stale auto_trader / market_scan processes. Leaves telegram_bot alive."""
    my_pid = os.getpid()
    killed = []
    try:
        result = subprocess.run(
            ["pgrep", "-f", r"scripts/(auto_trader|market_scan)\.py"],
            capture_output=True, text=True,
        )
        for pid_str in result.stdout.splitlines():
            pid = int(pid_str.strip())
            if pid == my_pid:
                continue
            try:
                os.kill(pid, 15)
                killed.append(pid)
            except ProcessLookupError:
                pass
    except Exception:
        pass
    return killed


def _ensure_telegram_bot():
    """Start telegram_bot.py as a standalone background process if not already running."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", "scripts/telegram_bot.py"],
            capture_output=True, text=True,
        )
        if result.stdout.strip():
            return  # already running
        script = PROJECT_DIR / "scripts" / "telegram_bot.py"
        log_path = PROJECT_DIR / "logs" / "telegram_bot.log"
        with open(log_path, "a") as lf:
            subprocess.Popen(
                ["python3", str(script)],
                cwd=str(PROJECT_DIR),
                stdout=lf, stderr=lf,
                start_new_session=True,   # detach from monitor — survives monitor exit
            )
    except Exception:
        pass


# ── Entry point ────────────────────────────────────────────────────────────
def main():
    console = Console()
    console.print("[dim]Starting trading bot monitor + scheduler...[/dim]")

    # Kill any processes left over from a previous run
    killed = _kill_previous()
    if killed:
        console.print(f"[dim]Cleaned up {len(killed)} stale process(es): {killed}[/dim]")
    time.sleep(0.5)   # brief pause to let killed processes exit

    console.print("[dim]Ctrl+C to stop.[/dim]\n")

    # Create log dirs so scripts can write immediately
    (PROJECT_DIR / "logs").mkdir(exist_ok=True)
    (PROJECT_DIR / "logs" / "trades").mkdir(exist_ok=True)
    (PROJECT_DIR / "logs" / "indicators").mkdir(exist_ok=True)

    # Write PID file — lets external scripts detect a running monitor
    pid_file = PROJECT_DIR / "logs" / "monitor.pid"
    pid_file.write_text(str(os.getpid()))

    # Start Telegram bot as a standalone process (survives monitor restarts)
    _ensure_telegram_bot()
    console.print("[dim]Telegram bot: running as background process.[/dim]")

    scheduler = Scheduler(TASKS)
    scheduler.start()

    wallet, positions, pending = get_portfolio()
    build_screen._perf = get_performance()

    tick = 0
    try:
        with Live(console=console, refresh_per_second=2, screen=True) as live:
            while True:
                tick += 1
                if _positions_open or tick % 6 == 1:
                    wallet, positions, pending = get_portfolio()
                if tick % 12 == 1:
                    build_screen._perf = get_performance()
                live.update(build_screen(wallet, positions, pending, TASKS, scheduler, tick))
                time.sleep(5)

    except KeyboardInterrupt:
        console.print("\n[dim]Stopping scheduler and running tasks...[/dim]")
        scheduler.stop()
        try:
            pid_file.unlink()
        except Exception:
            pass
        console.print("[dim]Monitor stopped.[/dim]")


if __name__ == "__main__":
    main()
