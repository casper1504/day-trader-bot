#!/usr/bin/env python3
"""
24/7 Crypto Paper Trading Bot (standard library only).

Runs alongside bot.py (US stocks):
  - Fetches live 5-minute crypto bars from Alpaca Crypto Data API
  - Checks open paper crypto positions for stop-loss / take-profit exits
  - Scans configured pairs (default: BTC/USD, ETH/USD, SOL/USD) for 1-hour range breakouts
  - Runs a 10,000-replay Monte Carlo simulation on recent 5-minute bars (seed 19)
  - Sizes fractional crypto qty to trader/config.json max_loss_per_trade_usd
  - Submits paper orders to paper-api.alpaca.markets and alerts via Telegram
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import alpaca_paper
import bot

CRYPTO_DATA_URL = "https://data.alpaca.markets/v1beta3/crypto/us/bars"


def fetch_crypto_bars(symbol: str, limit: int = 200) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({"symbols": symbol, "timeframe": "5Min", "limit": limit, "sort": "desc"})
    req = urllib.request.Request(f"{CRYPTO_DATA_URL}?{params}", headers=alpaca_paper._headers())
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    bars = list((data.get("bars") or {}).get(symbol, []))
    bars.reverse()
    return bars


def submit_crypto_order(symbol: str, side: str, qty: float, workdir: Path) -> dict[str, Any]:
    alpaca_paper._check_paper_config(workdir)
    payload = {
        "symbol": symbol,
        "qty": f"{qty:.6f}",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        f"{alpaca_paper.PAPER_BASE_URL}/v2/orders",
        data=json.dumps(payload).encode("utf-8"),
        headers=alpaca_paper._headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Alpaca crypto order error {exc.code}: {body}") from exc


def close_crypto_position(symbol: str, workdir: Path) -> dict[str, Any]:
    """Close 100% of an open crypto position (handles Alpaca fee-adjusted balances)."""
    alpaca_paper._check_paper_config(workdir)
    sym_path = symbol.replace("/", "")
    req = urllib.request.Request(
        f"{alpaca_paper.PAPER_BASE_URL}/v2/positions/{sym_path}",
        headers=alpaca_paper._headers(),
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Alpaca close position error {exc.code}: {body}") from exc


def send_telegram_text(text: str, workdir: Path) -> dict[str, Any]:
    bot.load_dotenv(workdir)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"sent": False, "reason": "missing telegram credentials"}
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = urllib.request.Request(
        url,
        data=json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return {"sent": bool(body.get("ok"))}
    except urllib.error.URLError as exc:
        return {"sent": False, "reason": str(exc)}


def monte_carlo_crypto(
    bars: list[dict[str, Any]],
    entry: float,
    stop: float,
    target: float,
    horizon_bars: int = 36,
    replays: int = 10000,
    seed: int = 19,
) -> dict[str, float]:
    """Bootstrap 5-minute bar ratios from recent history for `horizon_bars` (default 3h)."""
    ratios: list[tuple[float, float, float]] = []
    for i in range(1, len(bars)):
        prev_c = float(bars[i - 1]["c"])
        if prev_c <= 0:
            continue
        ratios.append((
            float(bars[i]["h"]) / prev_c,
            float(bars[i]["l"]) / prev_c,
            float(bars[i]["c"]) / prev_c,
        ))
    if len(ratios) < 20:
        return {"p_target": 0.0, "p_stop": 0.0, "p_neither": 1.0, "avg_R": 0.0}

    rng = random.Random(seed)
    risk = entry - stop
    r_target = (target - entry) / risk
    n_target = n_stop = n_neither = 0
    sum_r = 0.0
    n_ratios = len(ratios)

    for _ in range(replays):
        price = entry
        hit = None
        for _ in range(horizon_bars):
            rh, rl, rc = ratios[rng.randrange(n_ratios)]
            bar_low = price * rl
            bar_high = price * rh
            if bar_low <= stop:
                hit = "stop"
                break
            if bar_high >= target:
                hit = "target"
                break
            price = price * rc
        if hit == "target":
            n_target += 1
            sum_r += r_target
        elif hit == "stop":
            n_stop += 1
            sum_r -= 1.0
        else:
            n_neither += 1
            sum_r += (price - entry) / risk

    return {
        "p_target": round(n_target / replays, 4),
        "p_stop": round(n_stop / replays, 4),
        "p_neither": round(n_neither / replays, 4),
        "avg_R": round(sum_r / replays, 4),
    }


def evaluate_pair(symbol: str, bars: list[dict[str, Any]], replays: int, seed: int) -> dict[str, Any]:
    if len(bars) < 20:
        return {"symbol": symbol, "status": "no_data"}

    latest = bars[-1]
    range_bars = bars[-13:-1]  # prior 12 five-minute bars (1-hour range)
    r_high = max(float(b["h"]) for b in range_bars)
    r_low = min(float(b["l"]) for b in range_bars)
    close = float(latest["c"])
    triggered = close > r_high

    entry = close if triggered else round(r_high * 1.0005, 4)
    stop = round((r_high + r_low) / 2.0, 4)
    if (entry - stop) / entry < 0.002:
        stop = round(entry * 0.995, 4)
    risk = entry - stop
    target = round(entry + 2.0 * risk, 4)

    mc = monte_carlo_crypto(bars[:-1], entry, stop, target, replays=replays, seed=seed)
    score = (25.0 if triggered else 0.0) + mc["avg_R"] * 100.0
    return {
        "symbol": symbol,
        "status": "triggered" if triggered else "waiting",
        "price": close,
        "range_high": r_high,
        "range_low": r_low,
        "entry": entry,
        "stop": stop,
        "target": target,
        "risk_per_unit": round(risk, 4),
        "mc": mc,
        "score": round(score, 2),
        "bar_time": latest.get("t"),
    }


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="24/7 Crypto Paper Trading Bot")
    p.add_argument("--symbols", default="BTC/USD,ETH/USD,SOL/USD", help="Comma-separated crypto pairs")
    p.add_argument("--replays", type=int, default=10000)
    p.add_argument("--seed", type=int, default=19)
    p.add_argument("--auto-paper", action="store_true", help="Auto-execute paper entries and stop/target exits")
    p.add_argument("--telegram", action="store_true", help="Send Telegram alerts on entry/exit")
    p.add_argument("--telegram-always", action="store_true", help="Send Telegram summary on every run")
    p.add_argument("--workdir", default=str(default_root))
    args = p.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    bot.load_dotenv(workdir)
    cfg = json.loads((workdir / "trader" / "config.json").read_text())
    pos_path = workdir / "trader" / "crypto_positions.json"
    positions: dict[str, dict[str, Any]] = json.loads(pos_path.read_text()) if pos_path.exists() else {}

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    results: list[dict[str, Any]] = []

    for sym in symbols:
        bars = fetch_crypto_bars(sym, limit=200)
        if not bars:
            continue
        latest_price = float(bars[-1]["c"])

        # 1. Manage existing open paper position (stop-loss / take-profit)
        if sym in positions and args.auto_paper:
            pos = positions[sym]
            hit_reason = None
            if latest_price <= float(pos["stop"]):
                hit_reason = "STOP-LOSS"
            elif latest_price >= float(pos["target"]):
                hit_reason = "TAKE-PROFIT"
            if hit_reason:
                order = submit_crypto_order(sym, "sell", float(pos["qty"]), workdir)
                del positions[sym]
                pos_path.write_text(json.dumps(positions, indent=2))
                msg = (
                    f"CRYPTO PAPER EXIT ({hit_reason}): SOLD {pos['qty']} {sym} @ ~${latest_price:.2f}\n"
                    f"Entry was ${pos['entry']:.2f} | Order ID: {order.get('id')}"
                )
                print(msg)
                if args.telegram or args.telegram_always:
                    send_telegram_text(msg, workdir)
                continue

        ev = evaluate_pair(sym, bars, replays=args.replays, seed=args.seed)
        results.append(ev)

    results.sort(key=lambda x: x.get("score", -999), reverse=True)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "open_positions": positions,
        "candidates": results,
    }

    # 2. Enter top triggered candidate if not already holding it
    if results:
        top = results[0]
        sym = top["symbol"]
        if args.auto_paper and top["status"] == "triggered" and sym not in positions:
            max_loss = float(cfg.get("max_loss_per_trade_usd", 50.0))
            budget = float(cfg.get("budget", 5000.0))
            max_pos_usd = budget * (float(cfg.get("max_position_pct", 75.0)) / 100.0)
            qty_by_risk = max_loss / top["risk_per_unit"]
            qty_by_cap = max_pos_usd / top["entry"]
            qty = round(min(qty_by_risk, qty_by_cap), 6)
            if qty > 0:
                order = submit_crypto_order(sym, "buy", qty, workdir)
                positions[sym] = {
                    "qty": qty,
                    "entry": top["entry"],
                    "stop": top["stop"],
                    "target": top["target"],
                    "order_id": order.get("id"),
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                }
                pos_path.write_text(json.dumps(positions, indent=2))
                msg = (
                    f"CRYPTO PAPER ENTRY: BUY {qty} {sym} @ ~${top['entry']:.2f}\n"
                    f"Stop-Loss: ${top['stop']:.2f} | Take-Profit: ${top['target']:.2f} (2R)\n"
                    f"Monte Carlo: target {top['mc']['p_target']*100:.1f}% | stop {top['mc']['p_stop']*100:.1f}% | avg R {top['mc']['avg_R']:+.3f}\n"
                    f"Order ID: {order.get('id')} | Status: {order.get('status')}"
                )
                print(msg)
                if args.telegram or args.telegram_always:
                    send_telegram_text(msg, workdir)
        elif args.telegram_always:
            lines = [f"Crypto Bot Scan ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}):"]
            for r in results:
                lines.append(
                    f"{r['symbol']}: {r['status'].upper()} @ ${r['price']:.2f} "
                    f"(1h high ${r['range_high']:.2f}, stop ${r['stop']:.2f}, target ${r['target']:.2f}, avgR {r['mc']['avg_R']:+.3f})"
                )
            send_telegram_text("\n".join(lines), workdir)

    (workdir / "trader" / "crypto_report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
