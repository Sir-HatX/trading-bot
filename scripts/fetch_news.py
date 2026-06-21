#!/usr/bin/env python3
"""
Fetch crypto news from RSS feeds and save to logs/news_latest.md.
Runs every 2 hours. Trading sessions always read the latest cached version.
"""
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import feedparser

NEWS_SOURCES = [
    ("CoinDesk",      "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("CoinTelegraph", "https://cointelegraph.com/rss"),
    ("The Block",     "https://www.theblock.co/rss.xml"),
    ("Decrypt",       "https://decrypt.co/feed"),
    ("Blockworks",    "https://blockworks.co/feed"),
]

REGULATORY_KEYWORDS = [
    "sec", "cftc", "regulation", "ban", "law", "policy", "mica", "etf",
    "approval", "ruling", "lawsuit", "enforcement", "compliance", "senate",
    "congress", "treasury", "finra", "eu", "china", "india", "tax",
]
MARKET_KEYWORDS = [
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "bnb", "crypto",
    "blockchain", "defi", "stablecoin", "usdt", "usdc", "halving",
    "hack", "exploit", "liquidation", "rally", "crash", "whale", "futures",
    "institutional", "etf", "fund", "adoption",
]
ALL_KEYWORDS = REGULATORY_KEYWORDS + MARKET_KEYWORDS


def strip_html(text):
    return re.sub(r"<[^>]+>", "", text or "").strip()


def parse_date(entry):
    for field in ("published_parsed", "updated_parsed"):
        t = entry.get(field)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return None


def fetch(max_age_hours=48, max_per_source=5):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    regulatory, market, errors = [], [], []

    for name, url in NEWS_SOURCES:
        try:
            resp = requests.get(url, timeout=8,
                                headers={"User-Agent": "Mozilla/5.0 (compatible; TradingBot/1.0)"})
            resp.raise_for_status()
            feed = feedparser.parse(resp.text)
        except Exception as e:
            errors.append(f"{name}: {e}")
            continue

        count = 0
        for entry in feed.entries:
            if count >= max_per_source:
                break
            pub = parse_date(entry)
            if pub and pub < cutoff:
                continue

            title = strip_html(entry.get("title", ""))
            summary = strip_html(entry.get("summary", ""))[:200]
            text = (title + " " + summary).lower()

            if not any(kw in text for kw in ALL_KEYWORDS):
                continue

            age_h = round((datetime.now(timezone.utc) - pub).total_seconds() / 3600, 1) if pub else None
            article = {"source": name, "title": title, "summary": summary, "age_h": age_h}

            if any(kw in text for kw in REGULATORY_KEYWORDS):
                regulatory.append(article)
            else:
                market.append(article)
            count += 1

    regulatory.sort(key=lambda x: x["age_h"] or 999)
    market.sort(key=lambda x: x["age_h"] or 999)
    return regulatory, market, errors


def build_report(regulatory, market, errors):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# News Cache — {now}\n",
             "*Sources: CoinDesk · CoinTelegraph · The Block · Decrypt · Blockworks (last 48h)*\n"]

    lines.append("## Regulatory & Policy\n")
    if regulatory:
        for a in regulatory[:8]:
            age = f"{a['age_h']}h ago" if a["age_h"] is not None else ""
            lines.append(f"- **{a['title']}** — *{a['source']} {age}*")
            if a["summary"]:
                lines.append(f"  > {a['summary']}")
            lines.append("")
    else:
        lines.append("No regulatory news in the last 48h.\n")

    lines.append("## Market Trends & Events\n")
    if market:
        for a in market[:8]:
            age = f"{a['age_h']}h ago" if a["age_h"] is not None else ""
            lines.append(f"- **{a['title']}** — *{a['source']} {age}*")
            if a["summary"]:
                lines.append(f"  > {a['summary']}")
            lines.append("")
    else:
        lines.append("No notable market news in the last 48h.\n")

    if errors:
        lines.append("## Feed Errors\n")
        for e in errors:
            lines.append(f"- {e}")
        lines.append("")

    lines.append("## Trading Guidance\n")
    lines.append(
        f"Retrieved {len(regulatory)} regulatory and {len(market)} market articles.\n"
        "Before placing any trade, check:\n"
        "1. Regulation/ban news → elevated risk, reduce position sizes by 50%\n"
        "2. ETF approvals, institutional adoption → positive catalyst, favour longs\n"
        "3. Hacks or exploits on watchlist tokens → avoid that token entirely\n"
        "4. Macro signals (Fed, stablecoins) → adjust overall risk appetite"
    )
    return "\n".join(lines)


def main():
    print("Fetching news feeds...")
    regulatory, market, errors = fetch()
    print(f"  {len(regulatory)} regulatory · {len(market)} market · {len(errors)} error(s)")

    report = build_report(regulatory, market, errors)

    Path("logs").mkdir(exist_ok=True)
    Path("logs/news_latest.md").write_text(report)

    ts = datetime.now().strftime("%Y-%m-%d_%H")
    Path(f"logs/news_{ts}.md").write_text(report)

    print(f"Saved to logs/news_latest.md and logs/news_{ts}.md")


if __name__ == "__main__":
    main()
