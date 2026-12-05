#!/usr/bin/env python3
"""
Minimal Alpaca Paper Trading client (standard library only).

Safety: Hardcoded to https://paper-api.alpaca.markets. Refuses to submit
orders if trader/config.json sets "paper": false.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PAPER_BASE_URL = "https://paper-api.alpaca.markets"


def _headers() -> dict[str, str]:
    key = (os.environ.get("ALPACA_PAPER_API_KEY") or os.environ.get("ALPACA_API_KEY") or "").strip()
    secret = (os.environ.get("ALPACA_PAPER_SECRET_KEY") or os.environ.get("ALPACA_SECRET_KEY") or "").strip()
    if not key or not secret:
        raise RuntimeError("Missing ALPACA_PAPER_API_KEY or ALPACA_PAPER_SECRET_KEY")
    return {
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
        "Content-Type": "application/json",
    }


def _check_paper_config(workdir: Path) -> None:
    cfg_path = workdir / "trader" / "config.json"
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text())
        if cfg.get("paper") is False:
            raise RuntimeError("Refusing to auto-submit: trader/config.json has paper=false")


def build_alpaca_bracket_payload(order: dict[str, Any]) -> dict[str, Any]:
    """Convert a trader-budget order dict into Alpaca v2 /orders bracket JSON."""
    payload: dict[str, Any] = {
        "symbol": str(order["symbol"]).upper(),
        "qty": str(order["qty"]),
        "side": str(order.get("side", "buy")),
        "type": str(order.get("type", "market")),
        "time_in_force": str(order.get("time_in_force", "day")),
        "order_class": "bracket",
        "take_profit": {"limit_price": str(order["take_profit_limit_price"])},
        "stop_loss": {"stop_price": str(order["stop_loss_stop_price"])},
    }
    if payload["type"] == "limit" and order.get("limit_price"):
        payload["limit_price"] = str(order["limit_price"])
    return payload


def submit_paper_bracket(order: dict[str, Any], workdir: Path) -> dict[str, Any]:
    """Submit a bracket order to Alpaca Paper Trading and return the API response."""
    _check_paper_config(workdir)
    payload = build_alpaca_bracket_payload(order)
    req = urllib.request.Request(
        f"{PAPER_BASE_URL}/v2/orders",
        data=json.dumps(payload).encode("utf-8"),
        headers=_headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Alpaca API error {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Alpaca connection error: {exc}") from exc
