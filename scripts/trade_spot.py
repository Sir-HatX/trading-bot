#!/usr/bin/env python3
"""
Place and validate spot orders on Bybit.

Usage:
  python scripts/trade_spot.py buy  --symbol BTCUSDT --usdt 100 --price 65000
  python scripts/trade_spot.py sell --symbol BTCUSDT --qty 0.001 --price 68000
  python scripts/trade_spot.py list
"""
import os
import json
import argparse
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

MAX_POSITION_PCT = 0.05   # 5% of portfolio per spot position
MIN_USDT_RESERVE = 0.20   # 20% of portfolio stays in USDT
MAX_TRADE_USDT   = float(os.getenv("MAX_TRADE_USDT", "10"))  # hard cap per trade


def load_watchlist():
    with open(Path("config/watchlist.json")) as f:
        return json.load(f)


def get_wallet():
    resp = session.get_wallet_balance(accountType="UNIFIED")
    data = resp["result"]["list"][0]
    total_equity = float(data.get("totalEquity", 0))
    usdt_bal = next((float(c["walletBalance"]) for c in data["coin"] if c["coin"] == "USDT"), 0.0)
    return total_equity, usdt_bal


def validate_buy(symbol, usdt_amount, total_equity, usdt_balance, watchlist):
    if symbol not in watchlist.get("spot", []):
        return False, f"{symbol} is not in the spot watchlist"

    if usdt_amount > MAX_TRADE_USDT:
        return False, f"${usdt_amount:.2f} exceeds max trade size of ${MAX_TRADE_USDT:.2f}"

    max_spend = total_equity * MAX_POSITION_PCT
    if usdt_amount > max_spend:
        return False, f"${usdt_amount:.2f} exceeds 5% position limit (max ${max_spend:.2f})"

    min_reserve = total_equity * MIN_USDT_RESERVE
    if usdt_balance - usdt_amount < min_reserve:
        spendable = usdt_balance - min_reserve
        return False, f"Breaches 20% USDT reserve. Max spendable: ${max(spendable, 0):.2f}"

    return True, "OK"


def log_trade(action, symbol, qty, price, order_id, portfolio_value):
    log_dir = Path("logs/trades")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"spot_{datetime.now().strftime('%Y-%m-%d')}.md"
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")
    entry = (
        f"\n## {ts} — {action.upper()} {symbol}\n"
        f"- Qty: {qty} | Price: ${price:,.4f} | Value: ${qty * price:,.2f}\n"
        f"- Portfolio at time: ${portfolio_value:,.2f}\n"
        f"- Order ID: {order_id}\n"
    )
    with open(log_path, "a") as f:
        f.write(entry)


def cmd_buy(args):
    total_equity, usdt_balance = get_wallet()
    watchlist = load_watchlist()

    ok, reason = validate_buy(args.symbol, args.usdt, total_equity, usdt_balance, watchlist)
    if not ok:
        print(f"Order rejected: {reason}")
        return

    qty = round(args.usdt / args.price, 6)
    env_label = "LIVE" if not DEMO else "DEMO"
    print(f"\n[{env_label}] SPOT BUY — {qty} {args.symbol} @ ${args.price:,.4f}  (${args.usdt:.2f} USDT)")
    if not args.yes:
        confirm = input("Approve this trade? [y/N] ").strip().lower()
        if confirm != "y":
            print("Trade cancelled.")
            return

    resp = session.place_order(
        category="spot",
        symbol=args.symbol,
        side="Buy",
        orderType="Limit",
        qty=str(qty),
        price=str(args.price),
        timeInForce="PostOnly",
    )
    order_id = resp["result"]["orderId"]
    print(f"Order placed: {order_id}")
    log_trade("buy", args.symbol, qty, args.price, order_id, total_equity)


def cmd_sell(args):
    total_equity, _ = get_wallet()
    env_label = "LIVE" if not DEMO else "DEMO"
    print(f"\n[{env_label}] SPOT SELL — {args.qty} {args.symbol} @ ${args.price:,.4f}")
    if not args.yes:
        confirm = input("Approve this trade? [y/N] ").strip().lower()
        if confirm != "y":
            print("Trade cancelled.")
            return

    resp = session.place_order(
        category="spot",
        symbol=args.symbol,
        side="Sell",
        orderType="Limit",
        qty=str(args.qty),
        price=str(args.price),
        timeInForce="PostOnly",
    )
    order_id = resp["result"]["orderId"]
    print(f"Order placed: {order_id}")
    log_trade("sell", args.symbol, args.qty, args.price, order_id, total_equity)


def cmd_list(_args):
    resp = session.get_open_orders(category="spot")
    orders = resp["result"]["list"]
    if not orders:
        print("No open spot orders.")
        return
    print(f"{'Symbol':<12} {'Side':<6} {'Qty':<12} {'Price':<12} {'Status'}")
    for o in orders:
        print(f"{o['symbol']:<12} {o['side']:<6} {float(o['qty']):<12.6f} {float(o['price']):<12.4f} {o['orderStatus']}")


def main():
    parser = argparse.ArgumentParser(description="Bybit spot trading")
    parser.add_argument("--yes", "-y", action="store_true", help="Auto-approve without interactive prompt")
    sub = parser.add_subparsers(dest="action", required=True)

    buy_p = sub.add_parser("buy")
    buy_p.add_argument("--symbol", required=True)
    buy_p.add_argument("--usdt", type=float, required=True, help="USDT amount to spend")
    buy_p.add_argument("--price", type=float, required=True)

    sell_p = sub.add_parser("sell")
    sell_p.add_argument("--symbol", required=True)
    sell_p.add_argument("--qty", type=float, required=True)
    sell_p.add_argument("--price", type=float, required=True)

    sub.add_parser("list")

    args = parser.parse_args()
    {"buy": cmd_buy, "sell": cmd_sell, "list": cmd_list}[args.action](args)


if __name__ == "__main__":
    main()
