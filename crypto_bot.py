#!/usr/bin/env python3
"""
24/7 Crypto Paper Trading Bot v2 (standard library only).

Upgrades over v1:
  1. Positive-edge gate: requires Monte Carlo avg_R >= --min-avg-r (default 0.05)
  2. Trend & volume filter: requires close > 20-EMA and breakout volume >= 1.2x 1h avg
  3. Daily loss circuit breaker & max open positions from trader/config.json
  4. Trailing stop to breakeven once position reaches +1R
  5. Reconciles trader/crypto_positions.json against live Alpaca /v2/positions on every run
"""

from __future__ import annotations

import argparse
import json
import os
import random
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import alpaca_paper
import bot
import trade_journal

CRYPTO_DATA_URL = "https://data.alpaca.markets/v1beta3/crypto/us/bars"


def alpaca_get(path: str) -> Any:
    req = urllib.request.Request(
        f"{alpaca_paper.PAPER_BASE_URL}{path}",
        headers=alpaca_paper._headers(),
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_crypto_bars(symbol: str, limit: int = 200) -> list[dict[str, Any]]:
    start_iso = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = urllib.parse.urlencode({"symbols": symbol, "timeframe": "5Min", "limit": limit, "sort": "desc", "start": start_iso})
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


def compute_ema(values: list[float], period: int = 20) -> float:
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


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


def reconcile_positions(positions: dict[str, dict[str, Any]], symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Sync local crypto_positions.json with live Alpaca /v2/positions."""
    try:
        live = alpaca_get("/v2/positions")
    except Exception:
        return positions

    live_map = {str(p.get("symbol", "")).upper(): p for p in live}
    synced: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        alpaca_sym = sym.replace("/", "")
        if alpaca_sym in live_map:
            lp = live_map[alpaca_sym]
            if sym in positions:
                pos = dict(positions[sym])
                pos["qty"] = float(lp.get("qty", pos["qty"]))
                synced[sym] = pos
            else:
                entry = float(lp.get("avg_entry_price", 0))
                stop = round(entry * 0.99, 4)
                target = round(entry * 1.02, 4)
                synced[sym] = {
                    "qty": float(lp.get("qty", 0)),
                    "entry": entry,
                    "stop": stop,
                    "target": target,
                    "risk": round(entry - stop, 4),
                    "breakeven_set": False,
                    "order_id": "synced_from_alpaca",
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                }
    return synced


def evaluate_pair(
    symbol: str,
    bars: list[dict[str, Any]],
    replays: int,
    seed: int,
    min_avg_r: float,
    min_vol_ratio: float = 1.2,
    min_stop_pct: float = 0.002,
    avoid_hours_utc: list[int] | None = None,
) -> dict[str, Any]:
    if len(bars) < 25:
        return {"symbol": symbol, "status": "no_data"}

    latest = bars[-1]
    range_bars = bars[-13:-1]  # prior 12 five-minute bars (1-hour range)
    r_high = max(float(b["h"]) for b in range_bars)
    r_low = min(float(b["l"]) for b in range_bars)
    close = float(latest["c"])

    # Trend filter: 20-EMA of 5-minute closes
    closes = [float(b["c"]) for b in bars[-40:]]
    ema20 = compute_ema(closes, period=20)
    above_ema = close > ema20

    # Volume filter: skip when Alpaca reports 0 volume on the 5-min bar
    avg_vol = sum(float(b.get("v", 0)) for b in range_bars) / len(range_bars)
    bar_vol = float(latest.get("v", 0))
    vol_ratio = (bar_vol / avg_vol) if (avg_vol > 0 and bar_vol > 0) else 1.5
    vol_ok = True if (avg_vol <= 0 or bar_vol <= 0) else (vol_ratio >= min_vol_ratio)

    raw_breakout = close > r_high
    entry = close if raw_breakout else round(r_high * 1.0005, 4)
    stop = round((r_high + r_low) / 2.0, 4)
    if (entry - stop) / entry < min_stop_pct:
        stop = round(entry * (1.0 - max(min_stop_pct, 0.005)), 4)
    risk = entry - stop
    target = round(entry + 2.0 * risk, 4)

    mc = monte_carlo_crypto(bars[:-1], entry, stop, target, replays=replays, seed=seed)
    edge_ok = mc["avg_R"] >= min_avg_r

    now_hour = datetime.now(timezone.utc).hour
    hour_ok = now_hour not in (avoid_hours_utc or [])

    filter_reasons: list[str] = []
    if not above_ema:
        filter_reasons.append(f"below_ema20({ema20:.2f})")
    if not vol_ok:
        filter_reasons.append(f"low_volume({vol_ratio:.2f}x<{min_vol_ratio:.2f}x)")
    if not edge_ok:
        filter_reasons.append(f"avg_R({mc['avg_R']:+.3f})<{min_avg_r:+.2f}")
    if not hour_ok:
        filter_reasons.append(f"avoid_hour({now_hour:02d}:00_UTC)")

    triggered = raw_breakout and not filter_reasons
    score = (25.0 if triggered else 0.0) + mc["avg_R"] * 100.0
    return {
        "symbol": symbol,
        "status": "triggered" if triggered else ("filtered" if raw_breakout else "waiting"),
        "filter_reasons": filter_reasons,
        "price": close,
        "ema20": round(ema20, 4),
        "vol_ratio": round(vol_ratio, 2),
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
    p = argparse.ArgumentParser(description="24/7 Crypto Paper Trading Bot v2")
    p.add_argument("--symbols", default="BTC/USD,ETH/USD,SOL/USD", help="Comma-separated crypto pairs")
    p.add_argument("--replays", type=int, default=10000)
    p.add_argument("--seed", type=int, default=19)
    p.add_argument("--min-avg-r", type=float, default=0.05, help="Minimum Monte Carlo avg_R to enter (default 0.05)")
    p.add_argument("--auto-paper", action="store_true", help="Auto-execute paper entries and stop/target exits")
    p.add_argument("--telegram", action="store_true", help="Send Telegram alerts on entry/exit/breakeven")
    p.add_argument("--telegram-always", action="store_true", help="Send Telegram summary on every run")
    p.add_argument("--workdir", default=str(default_root))
    args = p.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    bot.load_dotenv(workdir)
    cfg = json.loads((workdir / "trader" / "config.json").read_text())
    pos_path = workdir / "trader" / "crypto_positions.json"
    positions: dict[str, dict[str, Any]] = json.loads(pos_path.read_text()) if pos_path.exists() else {}

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    positions = reconcile_positions(positions, symbols)
    pos_path.write_text(json.dumps(positions, indent=2))
    learned = trade_journal.load_learned_rules(workdir)
    eff_min_avg_r = max(args.min_avg_r, float(learned.get("min_avg_r", 0.05)))
    eff_min_vol = float(learned.get("min_vol_ratio", 1.2))
    eff_min_stop = float(learned.get("min_stop_pct", 0.002))
    avoid_hours = list(learned.get("avoid_hours_utc", []))

    # Daily loss circuit breaker
    daily_loss_blocked = False
    max_daily_loss = float(cfg.get("max_daily_loss_usd", 150.0))
    try:
        acct = alpaca_get("/v2/account")
        day_pnl = float(acct.get("equity", 0)) - float(acct.get("last_equity", 0))
        if day_pnl <= -max_daily_loss:
            daily_loss_blocked = True
    except Exception:
        day_pnl = 0.0

    results: list[dict[str, Any]] = []

    for sym in symbols:
        bars = fetch_crypto_bars(sym, limit=200)
        if not bars:
            continue
        latest_price = float(bars[-1]["c"])

        # 1. Manage existing open paper position (trailing breakeven + stop/target)
        if sym in positions and args.auto_paper:
            pos = positions[sym]
            entry = float(pos["entry"])
            stop = float(pos["stop"])
            target = float(pos["target"])
            risk = float(pos.get("risk") or (entry - stop))

            # Move stop to breakeven once price reaches +1R
            if not pos.get("breakeven_set") and risk > 0 and latest_price >= entry + risk:
                pos["stop"] = entry
                pos["breakeven_set"] = True
                positions[sym] = pos
                pos_path.write_text(json.dumps(positions, indent=2))
                be_msg = (
                    f"CRYPTO TRAILING STOP (+1R): {sym} reached ${latest_price:.2f}. "
                    f"Stop-loss moved to breakeven (${entry:.2f})."
                )
                print(be_msg)
                if args.telegram or args.telegram_always:
                    send_telegram_text(be_msg, workdir)
                stop = entry

            hit_reason = None
            if latest_price <= stop:
                hit_reason = "BREAKEVEN-STOP" if pos.get("breakeven_set") else "STOP-LOSS"
            elif latest_price >= target:
                hit_reason = "TAKE-PROFIT"

            if hit_reason:
                order = close_crypto_position(sym, workdir)
                del positions[sym]
                pos_path.write_text(json.dumps(positions, indent=2))
                closed_trade, updated_rules = trade_journal.record_exit_and_learn(
                    workdir, sym, latest_price, hit_reason
                )
                msg = (
                    f"CRYPTO PAPER EXIT ({hit_reason}): SOLD {pos['qty']} {sym} @ ~${latest_price:.2f}\n"
                    f"Entry was ${entry:.2f} | Order ID: {order.get('id')}"
                )
                if closed_trade and closed_trade.get("outcome") == "loss":
                    reasons_str = ", ".join(closed_trade.get("loss_reasons", []))
                    msg += f"\nPost-Mortem: {reasons_str}"
                    if updated_rules.get("notes"):
                        msg += f"\nAdapted Rules: {'; '.join(updated_rules['notes'])}"
                print(msg)
                if args.telegram or args.telegram_always:
                    send_telegram_text(msg, workdir)
                continue

        ev = evaluate_pair(
            sym,
            bars,
            replays=args.replays,
            seed=args.seed,
            min_avg_r=eff_min_avg_r,
            min_vol_ratio=eff_min_vol,
            min_stop_pct=eff_min_stop,
            avoid_hours_utc=avoid_hours,
        )
        results.append(ev)

    results.sort(key=lambda x: x.get("score", -999), reverse=True)
    max_open = int(cfg.get("max_trades_per_day", 3))
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "day_pnl_usd": round(day_pnl, 2),
        "daily_loss_blocked": daily_loss_blocked,
        "learned_rules": learned,
        "open_positions": positions,
        "candidates": results,
    }

    # 2. Enter top triggered candidate if under limits and not circuit-broken
    if results and not daily_loss_blocked and len(positions) < max_open:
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
                now_iso = datetime.now(timezone.utc).isoformat()
                positions[sym] = {
                    "qty": qty,
                    "entry": top["entry"],
                    "stop": top["stop"],
                    "target": top["target"],
                    "risk": top["risk_per_unit"],
                    "breakeven_set": False,
                    "order_id": order.get("id"),
                    "opened_at": now_iso,
                }
                pos_path.write_text(json.dumps(positions, indent=2))
                trade_journal.record_entry(
                    workdir,
                    {
                        "symbol": sym,
                        "qty": qty,
                        "entry": top["entry"],
                        "stop": top["stop"],
                        "target": top["target"],
                        "risk": top["risk_per_unit"],
                        "mc_avg_r": top["mc"]["avg_R"],
                        "mc_p_target": top["mc"]["p_target"],
                        "ema20": top.get("ema20"),
                        "vol_ratio": top.get("vol_ratio"),
                        "hour_utc": datetime.now(timezone.utc).hour,
                        "opened_at": now_iso,
                        "outcome": None,
                    },
                )
                msg = (
                    f"CRYPTO PAPER ENTRY: BUY {qty} {sym} @ ~${top['entry']:.2f}\n"
                    f"Stop-Loss: ${top['stop']:.2f} | Take-Profit: ${top['target']:.2f} (2R, breakeven at +1R)\n"
                    f"Monte Carlo: target {top['mc']['p_target']*100:.1f}% | stop {top['mc']['p_stop']*100:.1f}% | avg R {top['mc']['avg_R']:+.3f}\n"
                    f"Order ID: {order.get('id')} | Status: {order.get('status')}"
                )
                print(msg)
                if args.telegram or args.telegram_always:
                    send_telegram_text(msg, workdir)

    (workdir / "trader" / "crypto_report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
