#!/usr/bin/env python3
"""
Place and validate USDT-margined perpetual futures orders on Bybit.

Usage:
  python scripts/trade_perp.py long  --symbol BTCUSDT --usdt 200 --leverage 2 --price 65000 --stop-loss 63000
  python scripts/trade_perp.py short --symbol BTCUSDT --usdt 200 --leverage 2 --price 65000 --stop-loss 67000
  python scripts/trade_perp.py close --symbol BTCUSDT
  python scripts/trade_perp.py list
"""
import math
import os
import json
import argparse
from pathlib import Path
from datetime import datetime, timezone

from pybit.unified_trading import HTTP
from dotenv import load_dotenv
from notify import trade_alert, close_alert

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

MAX_LEVERAGE = 5              # growth mode: up to 5x on STRONG signals
MAX_PERP_EXPOSURE_PCT = 0.30
MAX_SL_DISTANCE_PCT = 2.5    # tighter: ATR-based SL stays under 2.5%
MAX_FUNDING_RATE = 0.001     # 0.1%
MAX_TRADE_USDT = float(os.getenv("MAX_TRADE_USDT", "15"))
PHASE1_EQUITY = float(os.getenv("PHASE1_THRESHOLD", "50"))


def load_watchlist():
    with open(Path("config/watchlist.json")) as f:
        return json.load(f)


def get_wallet():
    resp = session.get_wallet_balance(accountType="UNIFIED")
    data = resp["result"]["list"][0]
    return float(data.get("totalEquity", 0)), float(data.get("totalAvailableBalance", 0))


def get_perp_exposure():
    resp = session.get_positions(category="linear", settleCoin="USDT")
    return sum(float(p.get("positionValue", 0)) for p in resp["result"]["list"] if float(p.get("size", 0)) > 0)


def get_funding_rate(symbol):
    resp = session.get_tickers(category="linear", symbol=symbol)
    return float(resp["result"]["list"][0].get("fundingRate", 0))


def get_qty_step(symbol):
    resp = session.get_instruments_info(category="linear", symbol=symbol)
    lot = resp["result"]["list"][0]["lotSizeFilter"]
    return float(lot["qtyStep"]), float(lot["minOrderQty"])


def floor_to_step(value, step):
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(math.floor(value / step) * step, decimals)


def validate_order(symbol, usdt_margin, leverage, entry_price, stop_loss, side, total_equity, watchlist):
    if symbol not in watchlist.get("perp", []):
        return False, f"{symbol} not in perp watchlist"

    if usdt_margin > MAX_TRADE_USDT:
        return False, f"${usdt_margin:.2f} margin exceeds max trade size of ${MAX_TRADE_USDT:.2f}"

    if leverage > MAX_LEVERAGE:
        return False, f"Leverage {leverage}x exceeds maximum {MAX_LEVERAGE}x"

    if stop_loss is None:
        return False, "Stop-loss is required for all perpetual positions"

    sl_pct = abs(entry_price - stop_loss) / entry_price * 100
    if sl_pct > MAX_SL_DISTANCE_PCT:
        return False, f"Stop-loss is {sl_pct:.1f}% from entry — maximum is {MAX_SL_DISTANCE_PCT}%"

    # Validate stop-loss is on the correct side of entry
    if side == "long" and stop_loss >= entry_price:
        return False, "Stop-loss must be below entry price for a long"
    if side == "short" and stop_loss <= entry_price:
        return False, "Stop-loss must be above entry price for a short"

    current_exposure = get_perp_exposure()
    if total_equity < PHASE1_EQUITY:
        # Phase 1: small account — allow up to 1 concurrent position, skip % notional check
        if current_exposure > 0:
            return False, f"Phase 1 (equity ${total_equity:.0f} < ${PHASE1_EQUITY:.0f}): only 1 concurrent perp position allowed"
    else:
        notional = usdt_margin * leverage
        max_exposure = total_equity * MAX_PERP_EXPOSURE_PCT
        if current_exposure + notional > max_exposure:
            return False, f"Exceeds 30% perp exposure limit. Current: ${current_exposure:.0f}, Max: ${max_exposure:.0f}"

    funding = get_funding_rate(symbol)
    if abs(funding) > MAX_FUNDING_RATE:
        paying_side = "long" if funding > 0 else "short"
        if side == paying_side:
            return False, f"Funding rate {funding*100:+.4f}% — {side}s are paying premium, skip this trade"

    return True, "OK"


def log_trade(side, symbol, qty, price, stop_loss, take_profit, order_id, portfolio_value):
    log_dir = Path("logs/trades")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"perp_{datetime.now().strftime('%Y-%m-%d')}.md"
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")
    entry = (
        f"\n## {ts} — {side.upper()} {symbol}\n"
        f"- Qty: {qty} | Entry: ${price:,.4f}\n"
        f"- Stop-loss: ${stop_loss:,.4f}\n"
    )
    if take_profit:
        entry += f"- Take-profit: ${take_profit:,.4f}\n"
    entry += f"- Portfolio at time: ${portfolio_value:,.2f}\n- Order ID: {order_id}\n"
    with open(log_path, "a") as f:
        f.write(entry)


def cmd_open(args):
    side = args.action  # "long" or "short"
    total_equity, _ = get_wallet()
    watchlist = load_watchlist()

    ok, reason = validate_order(
        args.symbol, args.usdt, args.leverage,
        args.price, args.stop_loss, side,
        total_equity, watchlist,
    )
    if not ok:
        print(f"Order rejected: {reason}")
        return

    # Set leverage on the symbol first — Bybit ignores the leverage param in
    # place_order if the symbol already has a different leverage configured.
    try:
        session.set_leverage(
            category="linear",
            symbol=args.symbol,
            buyLeverage=str(args.leverage),
            sellLeverage=str(args.leverage),
        )
    except Exception as e:
        # "leverage not modified" (retCode 110043) is fine — already correct
        if "110043" not in str(e):
            print(f"Order rejected: could not set leverage — {e}")
            return

    notional = args.usdt * args.leverage
    qty_step, min_qty = get_qty_step(args.symbol)
    qty = floor_to_step(notional / args.price, qty_step)
    if qty < min_qty:
        print(f"Order rejected: computed qty {qty} is below minimum {min_qty} for {args.symbol}")
        return
    bybit_side = "Buy" if side == "long" else "Sell"

    env_label = "LIVE" if not DEMO else "DEMO"
    print(f"\n[{env_label}] PERP {side.upper()} — {qty} {args.symbol} @ ${args.price:,.4f}")
    print(f"  Margin: ${args.usdt:.2f} | Leverage: {args.leverage}x | Notional: ${notional:.2f}")
    print(f"  Stop-loss: ${args.stop_loss:,.4f}")
    if args.take_profit:
        print(f"  Take-profit: ${args.take_profit:,.4f}")
    if not args.yes:
        confirm = input("Approve this trade? [y/N] ").strip().lower()
        if confirm != "y":
            print("Trade cancelled.")
            return

    order_params = dict(
        category="linear",
        symbol=args.symbol,
        side=bybit_side,
        orderType="Limit",
        qty=str(qty),
        price=str(args.price),
        leverage=str(args.leverage),
        timeInForce="PostOnly",
        stopLoss=str(args.stop_loss),
        slTriggerBy="MarkPrice",
        positionIdx=0,
    )
    if args.take_profit:
        order_params["takeProfit"] = str(args.take_profit)
        order_params["tpTriggerBy"] = "MarkPrice"

    resp = session.place_order(**order_params)
    order_id = resp["result"]["orderId"]
    print(f"Order placed: {order_id}")
    log_trade(side, args.symbol, qty, args.price, args.stop_loss, args.take_profit, order_id, total_equity)
    trade_alert("opened", args.symbol, side, qty, args.price,
                args.stop_loss, args.take_profit or 0.0, order_id)


def cmd_modify(args):
    """Set or update stop-loss and/or take-profit on an open position."""
    resp = session.get_positions(category="linear", symbol=args.symbol)
    active = [p for p in resp["result"]["list"] if float(p.get("size", 0)) > 0]
    if not active:
        print(f"No open position for {args.symbol}")
        return

    pos = active[0]
    side = "long" if pos["side"] == "Buy" else "short"
    entry = float(pos["avgPrice"])

    params = dict(category="linear", symbol=args.symbol, positionIdx=0)

    if args.stop_loss is not None:
        sl_pct = abs(entry - args.stop_loss) / entry * 100
        if sl_pct > MAX_SL_DISTANCE_PCT:
            print(f"Order rejected: stop-loss is {sl_pct:.1f}% from entry — maximum is {MAX_SL_DISTANCE_PCT}%")
            return
        if side == "long" and args.stop_loss >= entry:
            print("Order rejected: stop-loss must be below entry for a long")
            return
        if side == "short" and args.stop_loss <= entry:
            print("Order rejected: stop-loss must be above entry for a short")
            return
        params["stopLoss"]    = str(args.stop_loss)
        params["slTriggerBy"] = "MarkPrice"

    if args.take_profit is not None:
        if side == "long" and args.take_profit <= entry:
            print("Order rejected: take-profit must be above entry for a long")
            return
        if side == "short" and args.take_profit >= entry:
            print("Order rejected: take-profit must be below entry for a short")
            return
        params["takeProfit"]  = str(args.take_profit)
        params["tpTriggerBy"] = "MarkPrice"

    if len(params) == 3:  # only category/symbol/positionIdx — nothing to set
        print("Specify at least one of --stop-loss or --take-profit")
        return

    session.set_trading_stop(**params)

    parts = []
    if args.stop_loss   is not None: parts.append(f"SL → ${args.stop_loss:,.2f}")
    if args.take_profit is not None: parts.append(f"TP → ${args.take_profit:,.2f}")
    print(f"{args.symbol} {side.upper()} updated: {', '.join(parts)}")


def cmd_close(args):
    resp = session.get_positions(category="linear", symbol=args.symbol)
    active = [p for p in resp["result"]["list"] if float(p.get("size", 0)) > 0]
    if not active:
        print(f"No open position for {args.symbol}")
        return
    for pos in active:
        close_side = "Sell" if pos["side"] == "Buy" else "Buy"
        env_label = "LIVE" if not DEMO else "DEMO"
        print(f"\n[{env_label}] CLOSE {pos['side']} {pos['size']} {args.symbol} at MARKET")
        if not getattr(args, "yes", False):
            confirm = input("Approve this close? [y/N] ").strip().lower()
            if confirm != "y":
                print("Close cancelled.")
                continue
        resp = session.place_order(
            category="linear",
            symbol=args.symbol,
            side=close_side,
            orderType="Market",
            qty=pos["size"],
            reduceOnly=True,
            positionIdx=0,
        )
        order_id = resp["result"]["orderId"]
        print(f"Close order placed: {order_id}")
        pnl = float(pos.get("unrealisedPnl", 0))
        close_alert(args.symbol, pos["side"], pnl, "manual close")


def cmd_list(_args):
    resp = session.get_positions(category="linear", settleCoin="USDT")
    active = [p for p in resp["result"]["list"] if float(p.get("size", 0)) > 0]
    if not active:
        print("No open perpetual positions.")
        return
    print(f"{'Symbol':<12} {'Side':<6} {'Size':<10} {'Entry':>12} {'Mark':>12} {'PnL':>10} {'Liq':>12}")
    for p in active:
        print(
            f"{p['symbol']:<12} {p['side']:<6} {float(p['size']):<10.4f} "
            f"${float(p['avgPrice']):>11,.4f} ${float(p['markPrice']):>11,.4f} "
            f"${float(p['unrealisedPnl']):>+9.2f} ${float(p.get('liqPrice', 0)):>11,.4f}"
        )


def main():
    parser = argparse.ArgumentParser(description="Bybit perpetual futures trading")
    parser.add_argument("--yes", "-y", action="store_true", help="Auto-approve without interactive prompt")
    sub = parser.add_subparsers(dest="action", required=True)

    for action in ("long", "short"):
        p = sub.add_parser(action)
        p.add_argument("--symbol", required=True)
        p.add_argument("--usdt", type=float, required=True, help="Margin in USDT")
        p.add_argument("--leverage", type=int, default=1)
        p.add_argument("--price", type=float, required=True)
        p.add_argument("--stop-loss", type=float, required=True, dest="stop_loss")
        p.add_argument("--take-profit", type=float, default=None, dest="take_profit")

    close_p = sub.add_parser("close")
    close_p.add_argument("--symbol", required=True)

    mod_p = sub.add_parser("modify", help="Update SL/TP on an open position")
    mod_p.add_argument("--symbol",      required=True)
    mod_p.add_argument("--stop-loss",   type=float, default=None, dest="stop_loss")
    mod_p.add_argument("--take-profit", type=float, default=None, dest="take_profit")

    sub.add_parser("list")

    args = parser.parse_args()
    dispatch = {
        "long": cmd_open, "short": cmd_open,
        "close": cmd_close, "modify": cmd_modify, "list": cmd_list,
    }
    dispatch[args.action](args)


if __name__ == "__main__":
    main()
