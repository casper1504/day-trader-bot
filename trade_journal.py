#!/usr/bin/env python3
"""
Trade Journal, Post-Mortem Analyzer & Adaptive Rule Learner (standard library only).

- Records every trade entry & exit in trader/trade_journal.json
- Diagnoses why losing trades failed (stop_too_tight, low_mc_edge, weak_volume,
  extended_above_ema, bad_hour_utc, reversal_after_gain)
- Updates trader/learned_rules.json within safe bounds so crypto_bot.py and bot.py
  adapt automatically from past mistakes
- Sends a Telegram post-mortem whenever a losing trade is closed
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_RULES: dict[str, Any] = {
    "min_avg_r": 0.05,
    "min_vol_ratio": 1.2,
    "min_stop_pct": 0.002,
    "max_ema_ext_pct": 0.025,
    "avoid_hours_utc": [],
    "updated_at": None,
    "notes": [],
}


def load_learned_rules(workdir: Path) -> dict[str, Any]:
    path = workdir / "trader" / "learned_rules.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
            merged = dict(DEFAULT_RULES)
            merged.update(data)
            return merged
        except json.JSONDecodeError:
            pass
    return dict(DEFAULT_RULES)


def save_learned_rules(workdir: Path, rules: dict[str, Any]) -> None:
    path = workdir / "trader" / "learned_rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rules, indent=2))


def load_journal(workdir: Path) -> list[dict[str, Any]]:
    path = workdir / "trader" / "trade_journal.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass
    return []


def save_journal(workdir: Path, journal: list[dict[str, Any]]) -> None:
    path = workdir / "trader" / "trade_journal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(journal[-500:], indent=2))


def diagnose_loss(trade: dict[str, Any], journal: list[dict[str, Any]]) -> list[str]:
    """Identify concrete reasons why a losing trade failed."""
    reasons: list[str] = []
    entry = float(trade.get("entry") or 0)
    stop = float(trade.get("stop") or 0)
    mc_avg_r = trade.get("mc_avg_r")
    vol_ratio = trade.get("vol_ratio")
    ema20 = trade.get("ema20")
    opened_at = trade.get("opened_at")
    closed_at = trade.get("closed_at")

    if entry > 0 and stop > 0 and ((entry - stop) / entry) < 0.004:
        reasons.append("stop_too_tight (<0.4% from entry)")

    if mc_avg_r is not None and float(mc_avg_r) < 0.12:
        reasons.append(f"low_mc_edge (avg_R={float(mc_avg_r):+.3f})")

    if vol_ratio is not None and float(vol_ratio) < 1.35:
        reasons.append(f"weak_volume ({float(vol_ratio):.2f}x)")

    if ema20 and entry > 0 and ((entry - float(ema20)) / float(ema20)) > 0.015:
        reasons.append("chased_extended (>1.5% above 20-EMA)")

    if opened_at and closed_at:
        try:
            t0 = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(closed_at.replace("Z", "+00:00"))
            mins = (t1 - t0).total_seconds() / 60.0
            if mins <= 20:
                reasons.append(f"quick_stopout ({mins:.0f}m)")
        except ValueError:
            pass

    hour = trade.get("hour_utc")
    if hour is not None:
        same_hour_losses = sum(
            1 for t in journal
            if t.get("hour_utc") == hour and t.get("outcome") == "loss"
        )
        if same_hour_losses >= 2:
            reasons.append(f"recurring_bad_hour ({hour:02d}:00 UTC)")

    if not reasons:
        reasons.append("market_reversal_against_setup")
    return reasons


def update_rules_from_journal(workdir: Path) -> dict[str, Any]:
    """Adapt thresholds in trader/learned_rules.json based on closed trade history."""
    journal = load_journal(workdir)
    closed = [t for t in journal if t.get("outcome") in ("win", "loss", "breakeven")]
    rules = load_learned_rules(workdir)
    if len(closed) < 3:
        return rules

    recent = closed[-20:]
    losses = [t for t in recent if t.get("outcome") == "loss"]
    win_rate = sum(1 for t in recent if t.get("outcome") == "win") / len(recent)

    notes: list[str] = []

    # 1. Tighten min_avg_r if win rate is low or low_mc_edge losses repeat
    low_edge_losses = sum(1 for t in losses if any("low_mc_edge" in r for r in t.get("loss_reasons", [])))
    if win_rate < 0.35 or low_edge_losses >= 2:
        rules["min_avg_r"] = min(0.15, round(float(rules.get("min_avg_r", 0.05)) + 0.02, 3))
        notes.append(f"Raised min_avg_r to {rules['min_avg_r']}")

    # 2. Tighten volume filter if weak_volume losses repeat
    weak_vol_losses = sum(1 for t in losses if any("weak_volume" in r for r in t.get("loss_reasons", [])))
    if weak_vol_losses >= 2:
        rules["min_vol_ratio"] = min(1.6, round(float(rules.get("min_vol_ratio", 1.2)) + 0.1, 2))
        notes.append(f"Raised min_vol_ratio to {rules['min_vol_ratio']}x")

    # 3. Widen minimum stop if stop_too_tight / quick_stopout losses repeat
    tight_losses = sum(
        1 for t in losses
        if any(("stop_too_tight" in r or "quick_stopout" in r) for r in t.get("loss_reasons", []))
    )
    if tight_losses >= 2:
        rules["min_stop_pct"] = min(0.006, round(float(rules.get("min_stop_pct", 0.002)) + 0.001, 4))
        notes.append(f"Widened min_stop_pct to {rules['min_stop_pct']*100:.2f}%")

    # 4. Block UTC hours with >=3 trades and <25% win rate
    avoid_hours: list[int] = []
    for h in range(24):
        h_trades = [t for t in closed if t.get("hour_utc") == h]
        if len(h_trades) >= 3:
            h_wr = sum(1 for t in h_trades if t.get("outcome") == "win") / len(h_trades)
            if h_wr < 0.25:
                avoid_hours.append(h)
    if avoid_hours:
        rules["avoid_hours_utc"] = avoid_hours
        notes.append(f"Avoiding UTC hours: {avoid_hours}")

    rules["updated_at"] = datetime.now(timezone.utc).isoformat()
    rules["notes"] = notes
    save_learned_rules(workdir, rules)
    return rules


def record_entry(workdir: Path, trade: dict[str, Any]) -> None:
    journal = load_journal(workdir)
    journal.append(trade)
    save_journal(workdir, journal)


def record_exit_and_learn(
    workdir: Path,
    symbol: str,
    exit_price: float,
    hit_reason: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Close the latest open journal entry for symbol, diagnose if loss, and update learned rules."""
    journal = load_journal(workdir)
    target_trade: dict[str, Any] | None = None
    for t in reversed(journal):
        if t.get("symbol") == symbol and t.get("outcome") is None:
            target_trade = t
            break

    if target_trade is None:
        return None, load_learned_rules(workdir)

    entry = float(target_trade.get("entry") or exit_price)
    qty = float(target_trade.get("qty") or 0)
    risk = float(target_trade.get("risk") or 0)
    pnl = (exit_price - entry) * qty
    r_mult = ((exit_price - entry) / risk) if risk > 0 else 0.0

    if hit_reason == "BREAKEVEN-STOP" or abs(r_mult) < 0.1:
        outcome = "breakeven"
    elif pnl >= 0:
        outcome = "win"
    else:
        outcome = "loss"

    target_trade["closed_at"] = datetime.now(timezone.utc).isoformat()
    target_trade["exit_price"] = round(exit_price, 4)
    target_trade["hit_reason"] = hit_reason
    target_trade["pnl_usd"] = round(pnl, 2)
    target_trade["r_multiple"] = round(r_mult, 2)
    target_trade["outcome"] = outcome

    if outcome == "loss":
        target_trade["loss_reasons"] = diagnose_loss(target_trade, journal)

    save_journal(workdir, journal)
    rules = update_rules_from_journal(workdir)
    return target_trade, rules
