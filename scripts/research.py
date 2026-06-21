#!/usr/bin/env python3
"""
Fetch market data + crypto news from Bybit and top news sources.
Saves to logs/research_YYYY-MM-DD.md and prints to stdout.
"""
import os
import re
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import feedparser
import pandas as pd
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

NEWS_SOURCES = [
    ("CoinDesk",      "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("CoinTelegraph", "https://cointelegraph.com/rss"),
    ("The Block",     "https://www.theblock.co/rss.xml"),
    ("Decrypt",       "https://decrypt.co/feed"),
    ("Blockworks",    "https://blockworks.co/feed"),
]

# Keywords that make a news item relevant to trading decisions
REGULATORY_KEYWORDS = [
    "sec", "cftc", "regulation", "ban", "law", "policy", "mica", "etf",
    "approval", "ruling", "lawsuit", "enforcement", "compliance", "senate",
    "congress", "treasury", "finra", "eu", "china", "india", "tax",
]
MARKET_KEYWORDS = [
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "bnb", "binance",
    "xrp", "ripple", "crypto", "blockchain", "defi", "nft", "stablecoin",
    "usdt", "usdc", "halving", "hack", "exploit", "liquidation", "rally",
    "crash", "whale", "futures", "institutional", "etf", "fund", "adoption",
    "partnership",
]
ALL_KEYWORDS = REGULATORY_KEYWORDS + MARKET_KEYWORDS


# ── News ─────────────────────────────────────────────────────────────────────

def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def parse_entry_date(entry):
    for field in ("published_parsed", "updated_parsed"):
        t = entry.get(field)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return None


def fetch_news(max_age_hours: int = 48, max_per_source: int = 5) -> dict:
    """
    Returns:
        {
          "regulatory": [{"source", "title", "summary", "url", "age_h"}],
          "market":     [...],
          "errors":     [{"source", "error"}],
        }
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    regulatory, market, errors = [], [], []

    for source_name, url in NEWS_SOURCES:
        try:
            resp = requests.get(
                url,
                timeout=8,
                headers={"User-Agent": "Mozilla/5.0 (compatible; TradingBot/1.0)"},
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.text)
        except Exception as e:
            errors.append({"source": source_name, "error": str(e)})
            continue

        count = 0
        for entry in feed.entries:
            if count >= max_per_source:
                break

            pub = parse_entry_date(entry)
            if pub and pub < cutoff:
                continue

            title = strip_html(entry.get("title", ""))
            summary = strip_html(entry.get("summary", ""))[:200]
            url_entry = entry.get("link", "")
            age_h = round((datetime.now(timezone.utc) - pub).total_seconds() / 3600, 1) if pub else None
            text = (title + " " + summary).lower()

            if not any(kw in text for kw in ALL_KEYWORDS):
                continue

            article = {
                "source": source_name,
                "title": title,
                "summary": summary,
                "url": url_entry,
                "age_h": age_h,
            }

            if any(kw in text for kw in REGULATORY_KEYWORDS):
                regulatory.append(article)
            else:
                market.append(article)

            count += 1

    # Sort newest first
    regulatory.sort(key=lambda x: x["age_h"] or 999)
    market.sort(key=lambda x: x["age_h"] or 999)

    return {"regulatory": regulatory, "market": market, "errors": errors}


def format_article(a: dict) -> str:
    age = f"{a['age_h']}h ago" if a["age_h"] is not None else "time unknown"
    lines = [f"- **{a['title']}**"]
    lines.append(f"  *{a['source']} — {age}*")
    if a["summary"]:
        lines.append(f"  > {a['summary']}")
    return "\n".join(lines)


def build_news_section(news):
    lines = []
    lines.append("## Market News & Regulatory Updates")
    lines.append("*Sources: CoinDesk · CoinTelegraph · The Block · Decrypt · Blockworks (last 48h)*\n")

    if news["regulatory"]:
        lines.append("### Regulatory & Policy\n")
        for a in news["regulatory"][:8]:
            lines.append(format_article(a))
            lines.append("")
    else:
        lines.append("### Regulatory & Policy\n")
        lines.append("No regulatory news in the last 48 hours.\n")

    if news["market"]:
        lines.append("### Market Trends & Events\n")
        for a in news["market"][:8]:
            lines.append(format_article(a))
            lines.append("")
    else:
        lines.append("### Market Trends & Events\n")
        lines.append("No notable market news in the last 48 hours.\n")

    if news["errors"]:
        lines.append("### Feed Errors\n")
        for e in news["errors"]:
            lines.append(f"- {e['source']}: {e['error']}")
        lines.append("")

    # Sentiment hint for Claude to interpret
    reg_count = len(news["regulatory"])
    mkt_count = len(news["market"])
    lines.append(f"### News Summary for Trading Context\n")
    lines.append(
        f"Retrieved {reg_count} regulatory and {mkt_count} market articles. "
        "Evaluate the headlines above for:\n"
        "1. Any regulation/ban news that would increase risk for crypto holdings\n"
        "2. Any positive catalysts (ETF approvals, institutional adoption) that support longs\n"
        "3. Any security incidents (hacks, exploits) affecting watchlist tokens\n"
        "4. Any macro signals (Fed policy, stablecoin news) affecting overall risk appetite\n"
        "Factor the above into your trade decision — elevated regulatory risk = reduce position sizes; "
        "positive catalysts = favour longs; negative catalysts = favour shorts or stay flat."
    )
    lines.append("")
    return lines


# ── Market data ───────────────────────────────────────────────────────────────

def load_watchlist():
    with open(Path("config/watchlist.json")) as f:
        return json.load(f)


def get_klines(category, symbol, interval="60", limit=50):
    resp = session.get_kline(category=category, symbol=symbol, interval=interval, limit=limit)
    rows = resp["result"]["list"]
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col])
    return df.sort_values("timestamp").reset_index(drop=True)


def calc_rsi(prices, period=14):
    delta = prices.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs = avg_gain / avg_loss
    return (100 - (100 / (1 + rs))).iloc[-1]


def calc_ma(prices, period=20):
    return prices.rolling(period).mean().iloc[-1]


def get_wallet():
    resp = session.get_wallet_balance(accountType="UNIFIED")
    return resp["result"]["list"][0]


def get_positions():
    resp = session.get_positions(category="linear", settleCoin="USDT")
    return [p for p in resp["result"]["list"] if float(p.get("size", 0)) > 0]


def get_ticker(category, symbol):
    resp = session.get_tickers(category=category, symbol=symbol)
    return resp["result"]["list"][0]


def signal_label(rsi, price, ma20):
    above_ma = price > ma20
    if rsi < 35 and not above_ma:
        return "OVERSOLD — watch for reversal entry"
    if rsi > 65 and above_ma:
        return "OVERBOUGHT — avoid new longs, consider taking profit"
    if rsi > 50 and above_ma:
        return "BULLISH TREND — momentum favors longs"
    if rsi < 50 and not above_ma:
        return "BEARISH TREND — wait or consider short (perp only)"
    return "NEUTRAL — no clear setup"


# ── Report ────────────────────────────────────────────────────────────────────

def build_report(watchlist, wallet, positions, news):
    lines = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines.append(f"# Research Report — {now}\n")

    # Account summary
    total_equity = float(wallet.get("totalEquity", 0))
    available = float(wallet.get("totalAvailableBalance", 0))
    usdt_bal = next((float(c["walletBalance"]) for c in wallet["coin"] if c["coin"] == "USDT"), 0.0)
    usdt_pct = (usdt_bal / total_equity * 100) if total_equity > 0 else 0

    lines.append("## Account Summary\n")
    lines.append(f"- **Total Equity**: ${total_equity:,.2f}")
    lines.append(f"- **Available Balance**: ${available:,.2f}")
    lines.append(f"- **USDT Balance**: ${usdt_bal:,.2f} ({usdt_pct:.1f}% of portfolio)")
    if usdt_pct < 20:
        lines.append("- WARNING: USDT below 20% minimum reserve — do not open new positions")
    lines.append("")

    # Open perp positions
    lines.append("## Open Perpetual Positions\n")
    if positions:
        for p in positions:
            pnl = float(p.get("unrealisedPnl", 0))
            liq = float(p.get("liqPrice", 0))
            lines.append(f"### {p['symbol']} — {p['side']} x{p.get('leverage', '1')}")
            lines.append(f"- Size: {p['size']} | Entry: ${float(p['avgPrice']):,.4f} | Mark: ${float(p['markPrice']):,.4f}")
            lines.append(f"- Unrealized PnL: ${pnl:+.2f}")
            if liq > 0:
                lines.append(f"- Liquidation Price: ${liq:,.4f}")
            lines.append("")
    else:
        lines.append("No open perpetual positions.\n")

    # Spot holdings
    lines.append("## Current Spot Holdings\n")
    spot_coins = {sym.replace("USDT", ""): sym for sym in watchlist.get("spot", [])}
    has_holdings = False
    for coin, sym in spot_coins.items():
        bal = next((float(c["walletBalance"]) for c in wallet["coin"] if c["coin"] == coin), 0.0)
        if bal > 1e-8:
            has_holdings = True
            try:
                price = float(get_ticker("spot", sym)["lastPrice"])
                lines.append(f"- **{coin}**: {bal:.6f} (≈ ${bal * price:,.2f})")
            except Exception:
                lines.append(f"- **{coin}**: {bal:.6f}")
    if not has_holdings:
        lines.append("No spot holdings.\n")
    lines.append("")

    # News section — placed before price analysis so Claude reads context first
    lines.extend(build_news_section(news))

    # Spot market analysis
    lines.append("## Spot Market Analysis\n")
    for symbol in watchlist.get("spot", []):
        try:
            t = get_ticker("spot", symbol)
            price = float(t["lastPrice"])
            change = float(t["price24hPcnt"]) * 100
            volume = float(t.get("volume24h", 0))

            df = get_klines("spot", symbol)
            rsi = calc_rsi(df["close"])
            ma20 = calc_ma(df["close"])

            lines.append(f"### {symbol}")
            lines.append(f"- Price: ${price:,.4f} ({change:+.2f}% 24h) | Volume: {volume:,.0f}")
            lines.append(f"- RSI(14): {rsi:.1f} | 20MA: ${ma20:,.4f} | Price vs MA: {'above' if price > ma20 else 'below'}")
            lines.append(f"- Signal: {signal_label(rsi, price, ma20)}")
            lines.append("")
        except Exception as e:
            lines.append(f"### {symbol}\n- Error: {e}\n")

    # Perp market analysis
    lines.append("## Perpetual Futures Analysis\n")
    for symbol in watchlist.get("perp", []):
        try:
            t = get_ticker("linear", symbol)
            price = float(t["lastPrice"])
            change = float(t["price24hPcnt"]) * 100
            funding = float(t.get("fundingRate", 0)) * 100
            oi = float(t.get("openInterest", 0))

            df = get_klines("linear", symbol)
            rsi = calc_rsi(df["close"])
            ma20 = calc_ma(df["close"])

            lines.append(f"### {symbol} (Perpetual)")
            lines.append(f"- Price: ${price:,.4f} ({change:+.2f}% 24h) | Open Interest: {oi:,.0f}")
            lines.append(f"- Funding Rate: {funding:+.4f}%")
            if abs(funding) > 0.1:
                payer = "longs" if funding > 0 else "shorts"
                lines.append(f"  WARNING: High funding — {payer} paying premium, avoid opening on that side")
            lines.append(f"- RSI(14): {rsi:.1f} | 20MA: ${ma20:,.4f} | Price vs MA: {'above' if price > ma20 else 'below'}")
            lines.append(f"- Signal: {signal_label(rsi, price, ma20)}")
            lines.append("")
        except Exception as e:
            lines.append(f"### {symbol}\n- Error: {e}\n")

    return "\n".join(lines)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", default="s1", choices=["s1", "s2", "s3"],
                        help="Trading session: s1=Asian(11AM), s2=European(6PM), s3=US(1AM)")
    args = parser.parse_args()

    session_labels = {"s1": "Asian (11:00 AM)", "s2": "European (6:00 PM)", "s3": "US/Night (1:00 AM)"}
    print(f"Fetching market data and news — Session {args.session} [{session_labels[args.session]} Nairobi]...")

    watchlist = load_watchlist()

    print("  → Bybit API...")
    wallet = get_wallet()
    positions = get_positions()

    print("  → News feeds (CoinDesk, CoinTelegraph, The Block, Decrypt, Blockworks)...")
    news = fetch_news()
    reg = len(news["regulatory"])
    mkt = len(news["market"])
    err = len(news["errors"])
    print(f"     {reg} regulatory · {mkt} market articles · {err} feed error(s)")

    report = build_report(watchlist, wallet, positions, news)

    today = datetime.now().strftime("%Y-%m-%d")
    log_path = Path(f"logs/research_{today}_{args.session}.md")
    log_path.parent.mkdir(exist_ok=True)
    log_path.write_text(report)

    print(report)
    print(f"\nSaved to {log_path}")


if __name__ == "__main__":
    main()
