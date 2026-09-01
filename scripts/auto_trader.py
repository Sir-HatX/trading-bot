#!/usr/bin/env python3
"""
Autonomous trading engine — executes ALL trading decisions without human intervention.

Reads logs/market_signals.json (written by market_scan.py) and:
  Phase 1 — Position management:
    A. No SL (and/or TP) set → rescue both and alert (emergency close only if the SL rescue itself fails)
    B. ≥70% toward TP        → close and lock profit
    C. ≥50% toward TP        → trail SL to breakeven
    D. >24h open AND <50% to TP → if currently profitable, close and lock it in;
       if currently negative, bracket SL+TP tightly around entry (breakeven trap)
       instead of closing at a loss, so it exits flat once price returns to entry.
       (grandfathers positions already open when this check was restored — see
       CHECKD_GRANDFATHER_FILE. Uses locally-tracked open time, not Bybit's
       createdTime — see POSITION_OPEN_TS_FILE for why.)

  Phase 2 — New entries:
    - Gate checks: daily loss limit, USDT reserve, trade count, regulatory risk
    - STRONG [≥6/9] → 5× leverage, $15 margin
    - VALID  [≥4/9] → 3× leverage, $15 margin
    - SKIP   [<4/9] → logged and skipped
    - Max 2 new trades per session, 6 per day
    - Funding rate >0.1% paying direction → skip
    - Phase 1 account (<$50): max 2 concurrent positions (still bound by 10% USDT reserve gates)

All decisions are logged with explicit [PASS]/[FAIL] for every gate check.
Log written to logs/auto_trader_YYYY-MM-DD_HH-MM.log
"""
import json
import math
import os
import warnings
warnings.filterwarnings("ignore", module=r"urllib3")
import sys
from datetime import datetime, timezone
from pathlib import Path

from pybit.unified_trading import HTTP
from dotenv import load_dotenv
from notify import send
from notify import trade_alert as _trade_alert
from notify import close_alert as _close_alert
from notify import protection_alert as _protection_alert

from datetime import timedelta
EAT = timezone(timedelta(hours=3))  # East Africa Time (UTC+3)

load_dotenv()

PROJECT_DIR = Path(__file__).parent.parent


def _load_watchlist_config():
    try:
        return json.loads((PROJECT_DIR / "config" / "watchlist.json").read_text())
    except Exception:
        return {}


_WATCHLIST_CFG = _load_watchlist_config()

# ── Constants (mirror CLAUDE.md rules) ────────────────────────────────────
MAX_TRADE_USDT       = float(os.getenv("MAX_TRADE_USDT", "15"))
# config/watchlist.json is the single source of truth for these two reserve/exposure
# knobs — fall back to the historical defaults only if the config is missing the key.
USDT_RESERVE_PCT       = _WATCHLIST_CFG.get("usdt_reserve_pct", 0.10)
MAX_PERP_EXPOSURE_PCT  = _WATCHLIST_CFG.get("max_perp_exposure_pct", 0.30)
DAILY_LOSS_LIMIT_PCT   = 0.15
MAX_PER_SESSION        = 2
MAX_TRADES_PER_DAY     = 6
TP_TRAIL_PCT           = 0.50
TP_CLOSE_PCT           = 0.70
MAX_SL_PCT             = 2.5          # percent
MAX_FUNDING_RATE       = 0.001        # 0.1%
MIN_RR                 = 2.999        # CLAUDE.md: R:R ≥ 3:1 (epsilon only for float rounding noise)
SCORE_STRONG           = 7            # ≥7/9 → 5× leverage
SCORE_VALID            = 4            # ≥4/9 minimum — real protection is ADX≥30 + HTF alignment
ADX_GATE_MIN           = 30           # only trade in strong trends (ADX ≥ 30)
LEV_STRONG             = 5
LEV_VALID              = 3
PHASE1_EQUITY          = float(os.getenv("PHASE1_THRESHOLD", "50"))  # CLAUDE.md: <$50 equity
PHASE1_MAX_POSITIONS   = 2    # concurrent cap while in Phase 1 — still bound by the 10% USDT reserve gates
SL_COOLDOWN_HOURS      = 4    # block re-entry after SL hit for this many hours

# ── Bybit session ──────────────────────────────────────────────────────────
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
ENV     = "LIVE" if not DEMO else "DEMO"
DRY_RUN = False  # overridden in main() based on --dry-run / --live flags


# Telegram alerts must never fire for a simulated action. set_trading_stop()/
# close_position() both fake a "success" return under DRY_RUN so the dry-run
# log reads naturally — but manage_positions() runs even during --dry-run,
# and notify.py's alert functions have no DRY_RUN awareness of their own, so
# without this gate a dry-run against real open positions (or a test script,
# as happened 2026-07-15 with a fake "BBB" symbol) sends real Telegram
# messages about protective actions that never touched the exchange.
def trade_alert(*args, **kwargs):
    return False if DRY_RUN else _trade_alert(*args, **kwargs)


def close_alert(*args, **kwargs):
    return False if DRY_RUN else _close_alert(*args, **kwargs)


def protection_alert(*args, **kwargs):
    return False if DRY_RUN else _protection_alert(*args, **kwargs)


# ── Account helpers ────────────────────────────────────────────────────────

def get_account():
    r = session.get_wallet_balance(accountType="UNIFIED")
    w = r["result"]["list"][0]
    equity    = float(w.get("totalEquity", 0))
    available = float(w.get("totalAvailableBalance", 0))
    usdt      = next((float(c["walletBalance"]) for c in w["coin"]
                      if c["coin"] == "USDT"), 0.0)
    return {
        "equity":        equity,
        "available":     available,
        "usdt":          usdt,
        "usdt_pct":      usdt      / equity * 100 if equity > 0 else 0,
        "available_pct": available / equity * 100 if equity > 0 else 0,
    }


def get_open_positions():
    r = session.get_positions(category="linear", settleCoin="USDT")
    return [p for p in r["result"]["list"] if float(p.get("size", 0)) > 0]


def get_today_pnl():
    try:
        today_ms = int(datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        r = session.get_closed_pnl(category="linear", limit=50)
        return sum(float(t.get("closedPnl", 0))
                   for t in r["result"]["list"]
                   if int(t.get("updatedTime", 0)) >= today_ms)
    except Exception:
        return 0.0


def count_today_trades():
    """Count new positions opened today — NOT exits. MAX_TRADES_PER_DAY is a
    cap on new entries (CLAUDE.md: "Daily count | <6 trades today"); counting
    reduceOnly closes too silently halves the real budget on any day with
    fast round-trips (confirmed 2026-07-15: 4 real entries + 4 exits from the
    createdTime-bug churn tripped a "7 filled" count against a cap of 6)."""
    try:
        today_ms = int(datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        total = 0
        for cat in ("linear", "spot"):
            try:
                r = session.get_order_history(category=cat, limit=50,
                                              startTime=today_ms)
                total += sum(1 for o in r["result"]["list"]
                             if o.get("orderStatus") == "Filled"
                             and not o.get("reduceOnly"))
            except Exception:
                pass
        return total
    except Exception:
        return 0


def symbol_has_position(symbol):
    """True if symbol has an open position OR a pending unfilled order."""
    if any(p["symbol"] == symbol for p in get_open_positions()):
        return True
    try:
        r = session.get_open_orders(category="linear", symbol=symbol)
        return bool(r["result"]["list"])
    except Exception:
        return False


def get_qty_step(symbol):
    r = session.get_instruments_info(category="linear", symbol=symbol)
    lot = r["result"]["list"][0]["lotSizeFilter"]
    return float(lot["qtyStep"]), float(lot["minOrderQty"])


def floor_to_step(value, step):
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(math.floor(value / step) * step, decimals)


def has_regulatory_risk():
    """Check news for crypto-specific regulatory risk. Returns True if risk detected."""
    news_file = PROJECT_DIR / "logs" / "news_latest.md"
    if not news_file.exists():
        return False
    content = news_file.read_text().lower()

    # Phrases that always signal risk regardless of context
    hard_phrases = [
        "crypto ban", "bitcoin ban", "exchange ban", "trading ban",
        "bybit ban", "crackdown on crypto", "crypto enforcement",
        "seized crypto", "crypto sanction", "halt crypto",
        "ban cryptocurrency", "ban bitcoin",
    ]
    if any(p in content for p in hard_phrases):
        return True

    # Generic words only count when near a crypto keyword in the same sentence
    crypto_terms = ["crypto", "bitcoin", "btc", "eth", "ethereum",
                    "bybit", "binance", "exchange", "defi", "altcoin"]
    risk_words   = ["ban", "crackdown", "seizure", "seized", "sanction",
                    "shut down", "enforcement", "restriction", "suspended"]

    sentences = content.replace("\n", " ").split(".")
    for sentence in sentences:
        has_crypto = any(t in sentence for t in crypto_terms)
        has_risk   = any(r in sentence for r in risk_words)
        if has_crypto and has_risk:
            return True

    return False


# ── SL cooldown (prevents re-entry in same direction after a stop-loss) ──

SL_COOLDOWN_FILE = PROJECT_DIR / "logs" / "sl_cooldown.json"


def _load_cooldown():
    try:
        return json.loads(SL_COOLDOWN_FILE.read_text()) if SL_COOLDOWN_FILE.exists() else {}
    except Exception:
        return {}


def add_sl_cooldown(symbol, bias):
    cd = _load_cooldown()
    cd.setdefault(symbol, {})[bias] = int(datetime.now(timezone.utc).timestamp() * 1000)
    SL_COOLDOWN_FILE.write_text(json.dumps(cd, indent=2))


def is_in_sl_cooldown(symbol, bias):
    cd = _load_cooldown()
    ts_ms = cd.get(symbol, {}).get(bias)
    if ts_ms is None:
        return False
    age_h = (datetime.now(timezone.utc).timestamp() * 1000 - ts_ms) / 3_600_000
    return age_h < SL_COOLDOWN_HOURS


# ── Trade execution ────────────────────────────────────────────────────────

def close_position(pos, reason, log):
    symbol     = pos["symbol"]
    bybit_side = pos["side"]
    size       = pos["size"]
    close_side = "Sell" if bybit_side == "Buy" else "Buy"
    pnl        = float(pos.get("unrealisedPnl", 0))
    if DRY_RUN:
        log(f"    [DRY RUN] Would CLOSE {symbol} {bybit_side} {size} → {reason} (pnl ${pnl:+.2f})")
        return True, "dry-run"
    try:
        r = session.place_order(
            category="linear", symbol=symbol,
            side=close_side, orderType="Market",
            qty=str(size), reduceOnly=True, positionIdx=0,
        )
        order_id = r["result"]["orderId"]
        log(f"    ✓ CLOSED [{ENV}] {symbol} {bybit_side} {size} → {reason} (pnl ${pnl:+.2f})")
        close_alert(symbol, bybit_side, pnl, reason)
        clear_position_opened(symbol)
        return True, order_id
    except Exception as e:
        log(f"    ✗ CLOSE FAILED {symbol}: {e}")
        return False, None


def set_trading_stop(symbol, stop_loss=None, take_profit=None, log=None):
    parts = []
    if stop_loss   is not None: parts.append(f"SL→${stop_loss:,.4f}")
    if take_profit is not None: parts.append(f"TP→${take_profit:,.4f}")
    if DRY_RUN:
        if log: log(f"    [DRY RUN] Would update {symbol}: {' '.join(parts)}")
        return True
    params = dict(category="linear", symbol=symbol, positionIdx=0)
    if stop_loss   is not None:
        params["stopLoss"]    = str(stop_loss)
        params["slTriggerBy"] = "MarkPrice"
    if take_profit is not None:
        params["takeProfit"]  = str(take_profit)
        params["tpTriggerBy"] = "MarkPrice"
    try:
        session.set_trading_stop(**params)
        if log: log(f"    ✓ UPDATED {symbol}: {' '.join(parts)}")
        return True
    except Exception as e:
        if log: log(f"    ✗ set_trading_stop {symbol} failed: {e}")
        return False


def _log_trade_file(symbol, side, qty, price, sl, tp, order_id):
    log_dir = PROJECT_DIR / "logs" / "trades"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"perp_{datetime.now().strftime('%Y-%m-%d')}.md"
    ts   = datetime.now(timezone.utc).strftime("%H:%M UTC")
    entry = (
        f"\n## {ts} — {side.upper()} {symbol}\n"
        f"- Qty: {qty} | Entry: ${price:,.4f}\n"
        f"- Stop-loss: ${sl:,.4f}\n"
        f"- Take-profit: ${tp:,.4f}\n"
        f"- Order ID: {order_id}\n"
    )
    with open(path, "a") as f:
        f.write(entry)


def place_perp_order(symbol, bias, usdt_margin, leverage,
                     entry_price, stop_loss, take_profit, log):
    """Place limit perp order with SL+TP. Returns (success, order_id_or_error)."""
    bybit_side = "Buy" if bias == "long" else "Sell"

    # Set leverage first (Bybit ignores order leverage param if symbol config differs)
    try:
        session.set_leverage(
            category="linear", symbol=symbol,
            buyLeverage=str(leverage), sellLeverage=str(leverage),
        )
    except Exception as e:
        if "110043" not in str(e):   # 110043 = "leverage not modified" (already correct)
            log(f"    ✗ set_leverage failed: {e}")
            return False, f"leverage error: {e}"

    notional = usdt_margin * leverage
    try:
        qty_step, min_qty = get_qty_step(symbol)
    except Exception as e:
        return False, f"qty step fetch failed: {e}"

    qty = floor_to_step(notional / entry_price, qty_step)
    if qty < min_qty:
        return False, f"qty {qty} < minimum {min_qty} for {symbol}"

    order_params = dict(
        category="linear", symbol=symbol,
        side=bybit_side, orderType="Limit",
        qty=str(qty), price=str(entry_price),
        timeInForce="GTC",
        stopLoss=str(stop_loss), slTriggerBy="MarkPrice",
        positionIdx=0,
    )
    if take_profit:
        order_params["takeProfit"] = str(take_profit)
        order_params["tpTriggerBy"] = "MarkPrice"

    try:
        r = session.place_order(**order_params)
        order_id = r["result"]["orderId"]
        log(f"    ✓ ORDER PLACED [{ENV}]: {symbol} {bias.upper()} {qty} @ ${entry_price:,.4f}")
        log(f"      Margin ${usdt_margin} × {leverage}× = ${notional:.0f} notional")
        log(f"      SL ${stop_loss:,.4f}  TP ${take_profit:,.4f}  ID: {order_id}")
        _log_trade_file(symbol, bias, qty, entry_price, stop_loss, take_profit, order_id)
        record_position_opened(symbol)
        trade_alert("opened", symbol, bias, qty, entry_price,
                    stop_loss, take_profit or 0, order_id)
        return True, order_id
    except Exception as e:
        log(f"    ✗ place_order failed: {e}")
        return False, str(e)


# ── Phase 1: position management ──────────────────────────────────────────

def cancel_stale_orders(log):
    """Cancel unfilled entry limit orders older than one scan cycle (40 min).

    Only targets plain Limit entry orders (place_perp_order's orderType="Limit",
    reduceOnly unset). Protective SL/TP conditional orders come back from Bybit
    with reduceOnly=True (and/or orderType="Market" once triggered) — cancelling
    those strips protection off a live position, which is exactly what caused
    the DOTUSDT rescue loop: rescue sets fresh SL/TP, this function cancelled
    them ~40min later as "stale", next scan found them missing and rescued again.
    """
    STALE_MS = 40 * 60 * 1000
    now_ms   = int(datetime.now(timezone.utc).timestamp() * 1000)
    if DRY_RUN:
        return
    try:
        r = session.get_open_orders(category="linear", settleCoin="USDT")
        orders = r["result"]["list"]
        for o in orders:
            if o.get("reduceOnly") or o.get("orderType") != "Limit":
                continue  # protective SL/TP or close order — never auto-cancel
            age_ms = now_ms - int(o.get("createdTime", now_ms))
            if age_ms > STALE_MS:
                sym = o["symbol"]
                try:
                    session.cancel_order(category="linear", symbol=sym, orderId=o["orderId"])
                    age_min = age_ms // 60000
                    log(f"  [CLEANUP] Cancelled stale order: {sym} {o['side']} {o.get('qty','')} "
                        f"@ ${o.get('price','')} ({age_min}min old)")
                except Exception as e:
                    log(f"  [CLEANUP] Failed to cancel {sym} order: {e}")
    except Exception as e:
        log(f"  cancel_stale_orders: {e}")


def _load_checkd_grandfather():
    try:
        return set(json.loads(CHECKD_GRANDFATHER_FILE.read_text())) \
            if CHECKD_GRANDFATHER_FILE.exists() else set()
    except Exception:
        return set()


def _save_checkd_grandfather(symbols):
    try:
        CHECKD_GRANDFATHER_FILE.write_text(json.dumps(sorted(symbols)))
    except Exception:
        pass


def manage_positions(log):
    positions = get_open_positions()
    if not positions:
        _save_checkd_grandfather(set())  # nothing open — clear any stale entries
        log("  No open positions.")
        return 0, 0

    # Check D (time exit) only applies to positions opened after this rule was
    # (re-)deployed. Positions already open at deploy time are grandfathered in
    # (see CHECKD_GRANDFATHER_FILE) so restoring the rule doesn't force-close
    # something that predates it. Prune the grandfather set to symbols that are
    # still actually open, so if a grandfathered symbol closes and later reopens
    # as a genuinely new trade, it is NOT exempt next time.
    open_syms   = {p["symbol"] for p in positions}
    grandfather = _load_checkd_grandfather() & open_syms
    _save_checkd_grandfather(grandfather)

    open_ts = _load_position_open_ts()

    closed = trailed = held = 0
    now_ms = datetime.now(timezone.utc).timestamp() * 1000

    for pos in positions:
        symbol     = pos["symbol"]
        bybit_side = pos["side"]
        side       = "long" if bybit_side == "Buy" else "short"
        entry      = float(pos["avgPrice"])
        mark       = float(pos["markPrice"])
        pnl        = float(pos.get("unrealisedPnl", 0))
        sl_str     = pos.get("stopLoss", "") or ""
        tp_str     = pos.get("takeProfit", "") or ""
        size       = float(pos["size"])
        lev        = pos.get("leverage", "?")

        # Locally-tracked open time, NOT Bybit's unreliable createdTime (see
        # POSITION_OPEN_TS_FILE comment above). If we haven't seen this symbol
        # yet (bot restart, manual trade, or a position that predates this
        # tracking), seed it as "just noticed now" rather than trusting Bybit's
        # field — same safe-default spirit as the grandfather list.
        first_seen = symbol not in open_ts
        if first_seen:
            open_ts[symbol] = now_ms
        age_h = (now_ms - open_ts[symbol]) / 3_600_000

        log(f"\n  ── {symbol} {side.upper()} ×{lev} | "
            f"entry ${entry:,.4f} → mark ${mark:,.4f} | PnL ${pnl:+.2f}")

        sl_missing = not sl_str or sl_str == "0"
        tp_missing = not tp_str or tp_str == "0"

        # CHECK A: missing SL (and/or TP) → rescue both, then alert loudly.
        # Never leave a position naked of protection the way the July incident did.
        if sl_missing:
            rescue_sl = round(mark * (1 + MAX_SL_PCT / 100) if side == "short"
                              else mark * (1 - MAX_SL_PCT / 100), 4)
            rescue_dist = abs(mark - rescue_sl)
            log(f"    [CHECK A] SL: MISSING — setting rescue SL @ ${rescue_sl:,.4f} "
                f"(2.5% from mark ${mark:,.4f})")
            ok = set_trading_stop(symbol, stop_loss=rescue_sl, log=log)
            if not ok:
                log("    [CHECK A] Failed to set rescue SL → emergency close")
                ok2, _ = close_position(pos, "emergency: no SL (rescue failed)", log)
                if ok2: closed += 1
                protection_alert(symbol, "stop-loss", "rescue failed — emergency closed at market")
                continue

            rescue_tp = None
            if tp_missing:
                rescue_tp = round(mark - rescue_dist * 3 if side == "short"
                                  else mark + rescue_dist * 3, 4)
                if set_trading_stop(symbol, take_profit=rescue_tp, log=log):
                    log(f"    [CHECK A] TP: MISSING — setting rescue TP @ ${rescue_tp:,.4f} (3:1 off rescue SL)")
                else:
                    rescue_tp = None

            detail = f"rescue SL @ ${rescue_sl:,.4f}"
            if rescue_tp:
                detail += f", rescue TP @ ${rescue_tp:,.4f}"
            protection_alert(symbol, "SL" + (" + TP" if tp_missing else ""), detail)
            continue

        # CHECK A2: SL present but TP missing → rescue TP off the existing SL's risk distance
        if tp_missing:
            sl_now    = float(sl_str)
            risk_dist = abs(mark - sl_now)
            rescue_tp = round(mark - risk_dist * 3 if side == "short"
                              else mark + risk_dist * 3, 4)
            log(f"    [CHECK A2] TP: MISSING — setting rescue TP @ ${rescue_tp:,.4f} (3:1 off existing SL)")
            if set_trading_stop(symbol, take_profit=rescue_tp, log=log):
                protection_alert(symbol, "take-profit",
                                 f"rescue TP @ ${rescue_tp:,.4f} (3:1 off existing SL ${sl_now:,.4f})")
            continue

        sl = float(sl_str)
        tp = float(tp_str)

        # Compute progress toward TP
        progress = 0.0
        if tp:
            total_dist = abs(tp - entry)
            if total_dist > 0:
                toward_tp = (mark - entry) if side == "long" else (entry - mark)
                progress  = max(0.0, toward_tp) / total_dist
        progress_pct = progress * 100

        log(f"    [CHECK A] SL: ${sl:,.4f}  TP: {'${:,.4f}'.format(tp) if tp else 'not set'}  "
            f"Progress: {progress_pct:.1f}%")

        # CHECK B: ≥70% to TP → lock profit
        if tp and progress >= TP_CLOSE_PCT:
            log(f"    [CHECK B] Progress {progress_pct:.0f}% ≥ 70% → LOCK PROFIT and close")
            ok, _ = close_position(pos, f"profit lock {progress_pct:.0f}% TP", log)
            if ok: closed += 1
            continue
        elif tp:
            log(f"    [CHECK B] Progress {progress_pct:.0f}% < 70% → hold")

        # CHECK C: ≥50% to TP → trail SL to breakeven
        if tp and progress >= TP_TRAIL_PCT:
            be_done = ((side == "long"  and sl >= entry) or
                       (side == "short" and sl <= entry))
            if be_done:
                log(f"    [CHECK C] Progress {progress_pct:.0f}% ≥ 50% — SL already at/past BE")
                held += 1
                continue
            log(f"    [CHECK C] Progress {progress_pct:.0f}% ≥ 50% → TRAIL SL to BE ${entry:,.4f}")
            ok = set_trading_stop(symbol, stop_loss=entry, log=log)
            if ok: trailed += 1
            else:  held    += 1
            continue
        elif tp:
            log(f"    [CHECK C] Progress {progress_pct:.0f}% < 50% → no trail yet")

        # CHECK D: >24h open AND <50% to TP → re-evaluate rather than blindly
        # time-exit. If it's currently green, take the win. If it's currently
        # red, don't crystallize a loss on a thesis that just needs more time
        # — bracket SL+TP tightly around entry instead, so it exits flat the
        # moment price returns to breakeven (same tick-bracket approach used
        # manually for DOTUSDT). Skipped for grandfathered symbols (already
        # open before this check was restored) and for first-seen symbols
        # (age unknown this cycle, see local-tracking note above).
        if symbol in grandfather:
            log(f"    [CHECK D] {age_h:.1f}h open — grandfathered, no time-based action")
        elif first_seen:
            log(f"    [CHECK D] first cycle tracking this position locally — "
                f"age unknown, skipping time-based check")
        elif age_h > CHECKD_TIME_EXIT_HOURS:
            if pnl > 0:
                log(f"    [CHECK D] {age_h:.1f}h open (>{CHECKD_TIME_EXIT_HOURS:.0f}h), "
                    f"{progress_pct:.0f}% < 50% to TP, PnL ${pnl:+.2f} → LOCK PROFIT")
                ok, _ = close_position(
                    pos, f"24h+ time exit, profitable (PnL ${pnl:+.2f})", log)
                if ok: closed += 1
                continue
            else:
                tick = get_price_tick(symbol)
                already_bracketed = abs(sl - entry) <= tick * 2 and abs(tp - entry) <= tick * 2
                if already_bracketed:
                    log(f"    [CHECK D] {age_h:.1f}h open, still negative — "
                        f"already bracketed at breakeven, waiting")
                else:
                    decimals = max(0, -int(math.floor(math.log10(tick)))) if tick < 1 else 0
                    be_sl = round(entry + tick if side == "short" else entry - tick, decimals)
                    be_tp = round(entry - tick if side == "short" else entry + tick, decimals)
                    log(f"    [CHECK D] {age_h:.1f}h open (>{CHECKD_TIME_EXIT_HOURS:.0f}h), "
                        f"{progress_pct:.0f}% < 50% to TP, PnL ${pnl:+.2f} (negative) → "
                        f"bracket SL ${be_sl:,.4f} / TP ${be_tp:,.4f} at breakeven")
                    ok_sl = set_trading_stop(symbol, stop_loss=be_sl, log=log)
                    ok_tp = set_trading_stop(symbol, take_profit=be_tp, log=log)
                    if ok_sl or ok_tp:
                        protection_alert(symbol, "breakeven bracket",
                                         f"24h+ and negative — bracketed SL ${be_sl:,.4f} / "
                                         f"TP ${be_tp:,.4f} at entry ${entry:,.4f}")
                held += 1
                continue

        log(f"    → HOLD ({age_h:.1f}h open, {progress_pct:.0f}% to TP)")
        held += 1

    # Persist locally-tracked open times, pruned to symbols still actually
    # open (so a closed-then-reopened symbol starts fresh, same reasoning as
    # the grandfather-set pruning above).
    _save_position_open_ts({s: t for s, t in open_ts.items() if s in open_syms})

    log(f"\n  Position summary: {closed} closed | {trailed} SL trailed | {held} held")
    return closed, trailed


# ── Phase 2: new entries ──────────────────────────────────────────────────

def _gate(label, passed, detail, log):
    tag = "[PASS]" if passed else "[FAIL]"
    log(f"    {tag} {label}: {detail}")
    return passed


def evaluate_new_entries(signals, account, log):
    equity        = account["equity"]
    usdt          = account["usdt"]
    available     = account["available"]
    available_pct = account["available_pct"]

    log(f"  Account: equity=${equity:.2f} | USDT wallet=${usdt:.2f} | available=${available:.2f} ({available_pct:.1f}%)")

    # ── Pre-flight gates ──────────────────────────────────────────────────
    today_pnl = get_today_pnl()

    if equity > 0 and today_pnl < -(equity * DAILY_LOSS_LIMIT_PCT):
        pct = today_pnl / equity * 100
        log(f"  [HALT] Daily loss limit hit: ${today_pnl:+.2f} ({pct:.1f}% of equity) → no new entries")
        return 0

    if not _gate("USDT reserve", available_pct >= USDT_RESERVE_PCT * 100,
                 f"{available_pct:.1f}% available (min 10%)", log):
        return 0

    if not _gate("Regulatory risk", not has_regulatory_risk(),
                 "checked news_latest.md", log):
        return 0

    trades_today = count_today_trades()
    if not _gate("Daily trade count", trades_today < MAX_TRADES_PER_DAY,
                 f"{trades_today} filled today (max {MAX_TRADES_PER_DAY})", log):
        return 0

    # Phase 1 account: max PHASE1_MAX_POSITIONS concurrent positions. The 10%
    # USDT-reserve gates (this one, and "USDT reserve after trade" per-signal
    # below) are what actually keep this safe, not the count itself.
    phase1 = equity < PHASE1_EQUITY
    open_pos = get_open_positions()
    if phase1:
        if not _gate("Phase 1 position limit", len(open_pos) < PHASE1_MAX_POSITIONS,
                     f"${equity:.0f} < ${PHASE1_EQUITY:.0f}: {PHASE1_MAX_POSITIONS} concurrent "
                     f"positions max, have {len(open_pos)}", log):
            return 0

    # Aggregate perp exposure cap (config/watchlist.json: max_perp_exposure_pct).
    # Leverage inherently pushes notional past 100% of equity on a single small
    # trade, so this pct-of-equity cap only makes sense once the account has grown
    # past Phase 1 — Phase 1's own "1 concurrent position" gate above is its exposure
    # control. Skipping it here (cap = infinity) avoids freezing all Phase 1 trading.
    current_notional = sum(float(p["size"]) * float(p.get("markPrice") or p.get("avgPrice", 0))
                           for p in open_pos)
    exposure_cap = float("inf") if phase1 else equity * MAX_PERP_EXPOSURE_PCT
    if not _gate("Perp exposure", current_notional <= exposure_cap,
                 f"${current_notional:.2f} open notional ≤ cap "
                 f"{'∞ (Phase 1)' if phase1 else f'${exposure_cap:.2f} ({MAX_PERP_EXPOSURE_PCT*100:.0f}% of equity)'}",
                 log):
        return 0

    # Only perp signals can be auto-executed (spot needs different execution path,
    # and at Phase 1 account size spot minimums aren't viable anyway)
    valid_signals = [s for s in signals
                     if s.get("score", 0) >= SCORE_VALID and s.get("category") == "linear"]
    if not valid_signals:
        log(f"  No perp signals with score ≥ {SCORE_VALID}/9 passing all gates — nothing to trade this cycle")
        return 0

    # Sort strongest first
    valid_signals.sort(key=lambda s: s["score"], reverse=True)
    log(f"  {len(valid_signals)} perp signal(s) to evaluate (sorted by score):")

    # Phase 1: cap new trades this cycle at whatever room remains under
    # PHASE1_MAX_POSITIONS (e.g. 1 slot left if a position is already open)
    session_limit = (PHASE1_MAX_POSITIONS - len(open_pos)) if phase1 else MAX_PER_SESSION

    placed = 0
    for sig in valid_signals:
        if placed >= session_limit:
            log(f"\n  [STOP] {'Phase 1' if phase1 else 'Session'} limit reached ({placed}/{session_limit})")
            break

        symbol   = sig["symbol"]
        category = sig["category"]
        bias     = sig["bias"]
        score    = sig["score"]
        entry    = sig["entry"]
        sl       = sig["sl"]
        tp       = sig["tp"]
        sl_pct   = sig.get("sl_pct", 0)
        funding  = sig.get("funding", 0)
        reasons  = sig.get("reasons", [])
        leverage = LEV_STRONG if score >= SCORE_STRONG else LEV_VALID
        label    = f"STRONG [{score}/9]" if score >= SCORE_STRONG else f"VALID [{score}/9]"

        log(f"\n  ── {symbol} {bias.upper()} {label} ────────────────────────────────")
        log(f"     Factors: {', '.join(reasons)}")
        log(f"     Entry ${entry:,.4f} | SL ${sl:,.4f} | TP ${tp:,.4f} | {leverage}× leverage")

        all_pass = True

        # Per-signal gate checks with explicit PASS/FAIL
        adx_val = sig.get("adx", 0)
        if not _gate("ADX strength", adx_val >= ADX_GATE_MIN,
                     f"{adx_val:.1f} (min {ADX_GATE_MIN} — strong trend required)", log):
            all_pass = False

        htf_w   = sig.get("htf_weekly")
        htf_d   = sig.get("htf_daily")
        htf_ok  = sig.get("htf_aligned", False)
        htf_str = f"weekly={htf_w or '?'} daily={htf_d or '?'}"
        if not _gate("HTF alignment", htf_ok,
                     f"{htf_str} — need both {'bullish' if bias == 'long' else 'bearish'}", log):
            all_pass = False

        if category == "linear":
            paying = (bias == "long" and funding > MAX_FUNDING_RATE) or \
                     (bias == "short" and funding < -MAX_FUNDING_RATE)
            if not _gate("Funding rate", not paying,
                         f"{funding*100:+.4f}% — "
                         f"{'paying side SKIP' if paying else 'OK'}", log):
                all_pass = False

        if not _gate("No existing position", not symbol_has_position(symbol),
                     symbol, log):
            all_pass = False

        in_cooldown = is_in_sl_cooldown(symbol, bias)
        cooldown_detail = (f"{symbol} {bias} SL-hit within {SL_COOLDOWN_HOURS}h — skip"
                          if in_cooldown else "no recent SL hit")
        if not _gate("SL cooldown", not in_cooldown, cooldown_detail, log):
            all_pass = False

        if not _gate("SL distance", sl_pct <= MAX_SL_PCT,
                     f"{sl_pct:.2f}% ≤ {MAX_SL_PCT:.1f}%", log):
            all_pass = False

        sl_dist = abs(entry - sl)
        rr_dist = abs(tp  - entry)
        rr = rr_dist / sl_dist if sl_dist > 0 else 0
        if not _gate("R:R ratio", rr >= MIN_RR,
                     f"{rr:.1f}:1 (minimum 3:1)", log):
            all_pass = False

        avail_after  = available - MAX_TRADE_USDT
        usdt_reserve = equity * USDT_RESERVE_PCT
        if not _gate("USDT reserve after trade", avail_after >= usdt_reserve,
                     f"${avail_after:.2f} available remaining ≥ reserve ${usdt_reserve:.2f}", log):
            all_pass = False

        prospective_notional = MAX_TRADE_USDT * leverage
        notional_after = current_notional + prospective_notional
        cap_str = "∞ (Phase 1)" if phase1 else f"${exposure_cap:.2f}"
        if not _gate("Perp exposure after trade", notional_after <= exposure_cap,
                     f"${notional_after:.2f} notional ≤ cap {cap_str}", log):
            all_pass = False

        if not all_pass:
            log(f"  ► SKIP {symbol} — gate check(s) failed above")
            continue

        # All gates passed — place the order (or simulate in dry-run mode)
        log(f"  ► ENTER [{ENV}]: {symbol} {bias.upper()} @ ${entry:,.4f} "
            f"SL ${sl:,.4f} TP ${tp:,.4f} | {leverage}× | $15 margin")

        if DRY_RUN:
            save_sim_entry(symbol, bias, entry, sl, tp, leverage, score, log)
            placed += 1
            available -= MAX_TRADE_USDT
            current_notional += prospective_notional
        else:
            ok, result = place_perp_order(
                symbol, bias, MAX_TRADE_USDT, leverage, entry, sl, tp, log)
            if ok:
                placed += 1
                available -= MAX_TRADE_USDT
                current_notional += prospective_notional
            else:
                log(f"  ► ORDER FAILED: {result}")

    return placed


# ── Simulation position tracking ──────────────────────────────────────────
# When DRY_RUN: simulated entries are saved to logs/sim_positions.json.
# Each scan cycle, their mark prices are checked and closed trades are
# appended to logs/sim_trades.json — which monitor.py reads for the
# Performance panel when BOT_SIM=true.

SIM_POS_FILE      = PROJECT_DIR / "logs" / "sim_positions.json"
SIM_TRADES_FILE   = PROJECT_DIR / "logs" / "sim_trades.json"
SIM_TAKER_FEE     = 0.00055
LAST_POS_FILE     = PROJECT_DIR / "logs" / "last_positions.json"
CHECKD_GRANDFATHER_FILE = PROJECT_DIR / "logs" / "checkd_grandfather.json"
CHECKD_TIME_EXIT_HOURS  = 24.0
POSITION_OPEN_TS_FILE   = PROJECT_DIR / "logs" / "position_open_ts.json"


def _load_json(path):
    try:
        return json.loads(path.read_text()) if path.exists() else []
    except Exception:
        return []


def _save_json(path, data):
    try:
        path.write_text(json.dumps(data, indent=2))
    except PermissionError:
        try:
            path.unlink()
            path.write_text(json.dumps(data, indent=2))
        except Exception:
            pass  # non-fatal — log file write failure should not crash the bot


# ── Locally-tracked position open time ──────────────────────────────────────
# Bybit's position `createdTime` is unreliable — confirmed 2026-07-15: a
# TRXUSDT position actually re-opened at 17:33 UTC that day (per
# logs/trades/perp_2026-07-15.md) still reported createdTime from a *prior*
# TRXUSDT position opened 2026-07-01, making Check D think it was 348.5h old
# and force-close it ~1h after the real entry. Track true open time locally
# instead: record_position_opened() fires right after a real entry fills,
# clear_position_opened() right after a position closes (by us or by Bybit).

def _load_position_open_ts():
    try:
        return json.loads(POSITION_OPEN_TS_FILE.read_text()) if POSITION_OPEN_TS_FILE.exists() else {}
    except Exception:
        return {}


def _save_position_open_ts(d):
    try:
        POSITION_OPEN_TS_FILE.write_text(json.dumps(d))
    except Exception:
        pass


def record_position_opened(symbol):
    ts = _load_position_open_ts()
    ts[symbol] = int(datetime.now(timezone.utc).timestamp() * 1000)
    _save_position_open_ts(ts)


def clear_position_opened(symbol):
    ts = _load_position_open_ts()
    if ts.pop(symbol, None) is not None:
        _save_position_open_ts(ts)


def get_price_tick(symbol):
    r = session.get_instruments_info(category="linear", symbol=symbol)
    return float(r["result"]["list"][0]["priceFilter"]["tickSize"])


def detect_bybit_closes(current_positions, log):
    """
    Compare current open positions against last-known snapshot.
    Any position that disappeared was closed by Bybit's SL/TP system.
    Sends a close_alert and logs the PnL.

    Caller must separately call save_positions_snapshot() with a fresh
    position list fetched AFTER manage_positions() runs — see that function's
    docstring for why.
    """
    last = _load_json(LAST_POS_FILE)
    current_syms = {p["symbol"] for p in current_positions}

    for pos in last:
        sym = pos["symbol"]
        if sym in current_syms:
            continue  # still open — no change

        # Position gone → closed by Bybit (SL/TP trigger)
        side    = pos.get("side", "")
        orig_sl = float(pos.get("stopLoss")   or 0)
        orig_tp = float(pos.get("takeProfit") or 0)

        try:
            r      = session.get_closed_pnl(category="linear", symbol=sym, limit=3)
            trades = r["result"]["list"]
            if not trades:
                log(f"  Bybit closed {sym} — could not fetch PnL")
                continue
            t      = trades[0]
            pnl    = float(t.get("closedPnl", 0))
            exit_p = float(t.get("avgExitPrice", 0))

            # Match exit price to SL or TP (within 0.2% tolerance)
            tol = exit_p * 0.002
            if orig_tp and abs(exit_p - orig_tp) <= tol:
                reason = f"TP hit @ ${exit_p:,.4f} ✨"
            elif orig_sl and abs(exit_p - orig_sl) <= tol:
                reason = f"SL hit @ ${exit_p:,.4f}"
                # Block re-entry in the same direction for SL_COOLDOWN_HOURS
                bias = "long" if side == "Buy" else "short"
                add_sl_cooldown(sym, bias)
                log(f"  [COOLDOWN] {sym} {bias} blocked for {SL_COOLDOWN_HOURS}h after SL hit")
            else:
                reason = f"closed by Bybit @ ${exit_p:,.4f}"

            log(f"  Bybit auto-close: {sym} {side} PnL ${pnl:+.2f} ({reason})")
            close_alert(sym, side, pnl, reason)

        except Exception as e:
            log(f"  detect_bybit_closes {sym}: {e}")
        finally:
            clear_position_opened(sym)


def save_positions_snapshot(current_positions):
    """Persist the last-known-positions snapshot for next cycle's detect_bybit_closes().

    Must be called with positions fetched AFTER manage_positions() has run —
    saving a pre-manage_positions snapshot means a position closed this cycle
    by our own Check A/B logic (not by Bybit) looks "closed by Bybit" next
    cycle, firing a duplicate close_alert and potentially a false SL cooldown.
    """
    _save_json(LAST_POS_FILE, [
        {
            "symbol":     p["symbol"],
            "side":       p["side"],
            "avgPrice":   p.get("avgPrice", ""),
            "stopLoss":   p.get("stopLoss", ""),
            "takeProfit": p.get("takeProfit", ""),
        }
        for p in current_positions
    ])


def _mark_price(symbol):
    try:
        r = session.get_tickers(category="linear", symbol=symbol)
        return float(r["result"]["list"][0]["markPrice"])
    except Exception:
        return None


def save_sim_entry(symbol, bias, entry, sl, tp, leverage, score, log):
    positions = _load_json(SIM_POS_FILE)
    qty = MAX_TRADE_USDT * leverage / entry
    positions.append({
        "symbol": symbol, "bias": bias,
        "entry": entry, "sl": sl, "tp": tp,
        "leverage": leverage, "qty": qty, "score": score,
        "sl_moved": False,
        "entry_ts": int(datetime.now(timezone.utc).timestamp() * 1000),
    })
    _save_json(SIM_POS_FILE, positions)
    log(f"    [SIM] Position saved → sim_positions.json")


def run_sim_position_management(log):
    positions = _load_json(SIM_POS_FILE)
    trades    = _load_json(SIM_TRADES_FILE)
    now_ms    = int(datetime.now(timezone.utc).timestamp() * 1000)

    if not positions:
        log("  [SIM] No open simulated positions.")
        return 0, 0

    closed = trailed = held = 0
    remaining = []

    for pos in positions:
        sym  = pos["symbol"]
        bias = pos["bias"]
        entry = pos["entry"]
        sl   = pos["sl"]
        tp   = pos["tp"]
        qty  = pos.get("qty", MAX_TRADE_USDT * pos["leverage"] / entry)

        mark = _mark_price(sym)
        if mark is None:
            remaining.append(pos)
            continue

        total_dist = abs(tp - entry)
        toward_tp  = (mark - entry) if bias == "long" else (entry - mark)
        progress   = max(0.0, toward_tp) / total_dist if total_dist > 0 else 0.0
        pct        = progress * 100

        log(f"\n  [SIM] {sym} {bias.upper()} ×{pos['leverage']} | "
            f"entry ${entry:.4f} mark ${mark:.4f} | {pct:.0f}% to TP")

        # Trail SL to breakeven at 50%
        if progress >= TP_TRAIL_PCT and not pos.get("sl_moved"):
            pos["sl"] = entry
            pos["sl_moved"] = True
            sl = entry
            log(f"    Trail SL to BE ${entry:.4f}")
            trailed += 1

        # Check exit conditions
        exit_px = reason = None
        if progress >= TP_CLOSE_PCT:
            exit_px, reason = mark, f"profit lock ({pct:.0f}% TP)"
        elif (bias == "long" and mark <= sl) or (bias == "short" and mark >= sl):
            exit_px, reason = sl, "SL"
        elif (bias == "long" and mark >= tp) or (bias == "short" and mark <= tp):
            exit_px, reason = tp, "TP"

        if exit_px:
            notional = qty * entry
            gross    = ((exit_px - entry) if bias == "long"
                        else (entry - exit_px)) * qty
            pnl      = round(gross - notional * SIM_TAKER_FEE * 2, 4)
            log(f"    CLOSED: ${exit_px:.4f} | PnL ${pnl:+.2f} ({reason})")
            trades.append({
                "symbol": sym, "bias": bias,
                "entry": entry, "exit": exit_px, "pnl": pnl,
                "leverage": pos["leverage"], "score": pos.get("score", 0),
                "reason": reason,
                "entry_ts": pos["entry_ts"], "exit_ts": now_ms,
            })
            closed += 1
        else:
            age_h = (now_ms - pos["entry_ts"]) / 3_600_000
            log(f"    HOLD  ({age_h:.1f}h open)")
            remaining.append(pos)
            held += 1

    _save_json(SIM_POS_FILE, remaining)
    _save_json(SIM_TRADES_FILE, trades)
    log(f"\n  [SIM] {closed} closed | {trailed} trailed | {held} held")
    return closed, trailed


# ── Bot state ──────────────────────────────────────────────────────────────

def write_bot_state(step, phase):
    state = {
        "step": step, "phase": phase,
        "ts": datetime.now().strftime("%H:%M:%S"),
        "epoch": int(datetime.now().timestamp()),
    }
    (PROJECT_DIR / "logs" / "bot_state.json").write_text(json.dumps(state))


# ── Main ──────────────────────────────────────────────────────────────────

def main():
    global DRY_RUN
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true",
                   help="Simulate decisions without placing any orders")
    p.add_argument("--live", action="store_true",
                   help="Execute real orders (required when BYBIT_DEMO=false)")
    args = p.parse_args()

    if args.dry_run:
        DRY_RUN = True   # explicit --dry-run always wins (BOT_SIM / /pause rely on this)
    elif DEMO:
        DRY_RUN = False  # demo account is always safe to run live
    elif args.live:
        DRY_RUN = False
    else:
        DRY_RUN = True   # default safe: require explicit --live on real account

    now      = datetime.now(timezone.utc)
    now_str  = now.strftime("%Y-%m-%d %H:%M UTC")
    ts_file  = datetime.now().strftime("%Y-%m-%d_%H-%M")

    log_dir  = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"auto_trader_{ts_file}.log"

    lines = []
    def log(msg=""):
        print(msg)
        lines.append(msg)

    log(f"{'═'*70}")
    log(f"  AUTO TRADER — {now_str}  [{ENV}]")
    log(f"{'═'*70}")

    # Load signals from market scan
    signals_file = PROJECT_DIR / "logs" / "market_signals.json"
    if not signals_file.exists():
        log("ERROR: logs/market_signals.json not found — run market_scan.py first")
        log_path.write_text("\n".join(lines))
        sys.exit(1)

    try:
        data = json.loads(signals_file.read_text())
    except Exception as e:
        log(f"ERROR: could not parse market_signals.json: {e}")
        log_path.write_text("\n".join(lines))
        sys.exit(1)

    scan_ts  = data.get("timestamp", "")
    signals  = data.get("signals", [])
    account  = data.get("account", {})

    # Warn if signal data is stale (>35 min)
    try:
        scan_dt  = datetime.fromisoformat(scan_ts.replace("Z", "")).replace(tzinfo=timezone.utc)
        age_secs = (now - scan_dt).total_seconds()
        if age_secs > 2100:
            log(f"WARNING: signal data is {age_secs/60:.0f} min old — may be stale")
    except Exception:
        age_secs = 0

    log(f"  Scan: {scan_ts} | Signals: {len(signals)} | "
        f"Equity: ${account.get('equity', 0):.2f}")
    log("")

    # ── Phase 1: position management ──────────────────────────────────────
    write_bot_state("trading", "Phase 1 — position management")
    log(f"{'─'*70}")
    log("PHASE 1 — POSITION MANAGEMENT")
    log(f"{'─'*70}")

    # Detect positions closed by Bybit SL/TP between scan cycles
    current_positions = get_open_positions()
    if not DRY_RUN:
        detect_bybit_closes(current_positions, log)
        cancel_stale_orders(log)

    closed, trailed = manage_positions(log)

    if not DRY_RUN:
        save_positions_snapshot(get_open_positions())

    if DRY_RUN:
        log(f"\n{'─'*70}")
        log("PHASE 1b — SIM POSITION MANAGEMENT")
        log(f"{'─'*70}")
        run_sim_position_management(log)

    # ── Phase 2: new entries ──────────────────────────────────────────────
    write_bot_state("trading", "Phase 2 — new entry evaluation")
    log(f"\n{'─'*70}")
    log("PHASE 2 — NEW ENTRY EVALUATION")
    log(f"{'─'*70}")

    # Refresh account state after position management
    try:
        fresh_account = get_account()
    except Exception:
        fresh_account = account

    placed = evaluate_new_entries(signals, fresh_account, log)

    # ── Summary ───────────────────────────────────────────────────────────
    log(f"\n{'═'*70}")
    log(f"  DONE [{ts_file}]: {closed} closed | {trailed} SL trailed | {placed} new trades")
    log(f"{'═'*70}")

    write_bot_state("idle", f"Done: {placed} trade(s) placed")
    log_path.write_text("\n".join(lines))

    # Telegram alerts only fire for real events (trade placed, closed, trailed)
    # — sent inline via trade_alert / close_alert / send() within each action


if __name__ == "__main__":
    main()
