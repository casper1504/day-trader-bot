#!/usr/bin/env python3
"""
Flatten all open US equity positions on Alpaca Paper Trading before market close (3:55 PM ET).
Leaves crypto positions untouched.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import alpaca_paper
import bot
import crypto_bot

BOT_DIR = Path(__file__).resolve().parent


def main() -> int:
    bot.load_dotenv(BOT_DIR)
    alpaca_paper._check_paper_config(BOT_DIR)
    positions = crypto_bot.alpaca_get("/v2/positions")
    closed: list[str] = []
    for p in positions:
        if p.get("asset_class") != "us_equity":
            continue
        sym = str(p["symbol"]).upper()
        req = urllib.request.Request(
            f"{alpaca_paper.PAPER_BASE_URL}/v2/positions/{sym}",
            headers=alpaca_paper._headers(),
            method="DELETE",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        closed.append(sym)
    if closed:
        msg = f"STOCK EOD FLATTEN (3:55 PM ET): Closed {', '.join(closed)} (no overnight hold)."
        print(msg)
        crypto_bot.send_telegram_text(msg, BOT_DIR)
    else:
        print("No open US stock positions to flatten.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
