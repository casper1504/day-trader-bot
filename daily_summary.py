#!/usr/bin/env python3
"""
End-of-Day Paper Trading Summary (stocks + crypto) via Alpaca Paper API + Telegram.

Reports:
  - Total capital put into trades today (filled buys)
  - Total made (gains) and total lost (losses)
  - Net daily P&L (equity vs prior close)
  - Open positions & current paper account equity/cash
"""

from __future__ import annotations

import argparse
import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import alpaca_paper
import bot
import crypto_bot


def alpaca_get(path: str, params: dict[str, Any] | None = None) -> Any:
    url = f"{alpaca_paper.PAPER_BASE_URL}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=alpaca_paper._headers())
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_summary() -> tuple[str, dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    day_start = now_utc.strftime("%Y-%m-%dT00:00:00Z")

    acct = alpaca_get("/v2/account")
    positions = alpaca_get("/v2/positions")
    orders = alpaca_get("/v2/orders", {"status": "closed", "after": day_start, "limit": 200})

    equity = float(acct.get("equity", 0))
    last_equity = float(acct.get("last_equity", equity))
    cash = float(acct.get("cash", 0))
    net_day_pnl = equity - last_equity
    net_day_pct = (net_day_pnl / last_equity * 100.0) if last_equity else 0.0

    # Compute capital put into trades today and realized per-symbol P&L
    total_put_in = 0.0
    buys_by_sym: dict[str, list[tuple[float, float]]] = {}
    sells_by_sym: dict[str, list[tuple[float, float]]] = {}
    filled_count = 0

    for o in orders:
        if o.get("status") != "filled":
            continue
        qty = float(o.get("filled_qty") or 0)
        price = float(o.get("filled_avg_price") or 0)
        if qty <= 0 or price <= 0:
            continue
        filled_count += 1
        sym = str(o.get("symbol", "")).upper()
        side = str(o.get("side", "")).lower()
        if side == "buy":
            total_put_in += qty * price
            buys_by_sym.setdefault(sym, []).append((qty, price))
        elif side == "sell":
            sells_by_sym.setdefault(sym, []).append((qty, price))

    total_made = 0.0
    total_lost = 0.0

    # Realized P&L from closed round-trips today
    for sym, sells in sells_by_sym.items():
        buys = buys_by_sym.get(sym, [])
        if not buys:
            continue
        avg_buy = sum(q * p for q, p in buys) / sum(q for q, _ in buys)
        for sq, sp in sells:
            pnl = (sp - avg_buy) * sq
            if pnl >= 0:
                total_made += pnl
            else:
                total_lost += abs(pnl)

    # Unrealized intraday P&L from open positions
    for pos in positions:
        intraday_pl = float(pos.get("unrealized_intraday_pl") or 0)
        if intraday_pl >= 0:
            total_made += intraday_pl
        else:
            total_lost += abs(intraday_pl)

    # Fallback if equity moved but no per-position/round-trip breakdown matched
    if total_made == 0.0 and total_lost == 0.0 and net_day_pnl != 0.0:
        if net_day_pnl > 0:
            total_made = net_day_pnl
        else:
            total_lost = abs(net_day_pnl)

    lines = [
        f"End-of-Day Paper Summary ({now_utc.strftime('%Y-%m-%d')})",
        f"Put into trades today: ${total_put_in:,.2f} ({filled_count} filled orders)",
        f"Made: +${total_made:,.2f}",
        f"Lost: -${total_lost:,.2f}",
        f"Net Day P&L: {net_day_pnl:+,.2f} ({net_day_pct:+.2f}%)",
        f"Account Equity: ${equity:,.2f} | Cash: ${cash:,.2f} | Open positions: {len(positions)}",
    ]
    data = {
        "date": now_utc.strftime("%Y-%m-%d"),
        "total_put_in_usd": round(total_put_in, 2),
        "filled_orders": filled_count,
        "made_usd": round(total_made, 2),
        "lost_usd": round(total_lost, 2),
        "net_day_pnl_usd": round(net_day_pnl, 2),
        "net_day_pnl_pct": round(net_day_pct, 2),
        "equity_usd": round(equity, 2),
        "cash_usd": round(cash, 2),
        "open_positions": len(positions),
    }
    return "\n".join(lines), data


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="End-of-Day Paper Trading Summary")
    p.add_argument("--telegram", action="store_true", help="Send summary to Telegram")
    p.add_argument("--workdir", default=str(default_root))
    args = p.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    bot.load_dotenv(workdir)
    text, data = build_summary()
    print(text)
    (workdir / "trader" / "daily_summary.json").write_text(json.dumps(data, indent=2))
    if args.telegram:
        res = crypto_bot.send_telegram_text(text, workdir)
        print(f"[TELEGRAM] {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
