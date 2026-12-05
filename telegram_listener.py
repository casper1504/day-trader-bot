#!/usr/bin/env python3
"""
Interactive Telegram Approve/Decline listener for day-trader-bot.

Long-polls Telegram getUpdates, restricted strictly to TELEGRAM_CHAT_ID.
When the user taps "Approve (Paper)" on an alert, it verifies the latest
trader-risk PASS verdict, submits the bracket order to Alpaca Paper Trading,
and replies in Telegram with the order ID, entry, stop-loss, and take-profit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import alpaca_paper
import bot

BOT_DIR = Path(__file__).resolve().parent


def tg_api(token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8"))


def handle_callback(token: str, chat_id: str, cb: dict[str, Any]) -> None:
    cb_id = cb["id"]
    msg = cb.get("message") or {}
    from_chat = str((msg.get("chat") or {}).get("id", ""))
    if from_chat != str(chat_id):
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Unauthorized chat."})
        return

    data = str(cb.get("data", ""))
    if ":" not in data:
        return
    action, symbol = data.split(":", 1)

    report_path = BOT_DIR / "trader" / "bot_report.json"
    if not report_path.exists():
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "No active bot report found."})
        return

    report = json.loads(report_path.read_text())
    orders = (report.get("sizing") or {}).get("orders") or []
    risk_results = (report.get("risk") or {}).get("results") or []
    if not orders or str(orders[0].get("symbol", "")).upper() != symbol.upper():
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"No pending order for {symbol}."})
        return

    if action == "decline":
        subprocess.run(
            [sys.executable, str(BOT_DIR / "skills" / "trader-broker" / "ticket.py"), "decline", "1", "--reason", "Declined via Telegram"],
            cwd=str(BOT_DIR),
            capture_output=True,
        )
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Declined {symbol}."})
        tg_api(token, "sendMessage", {"chat_id": chat_id, "text": f"Declined {symbol}. No order placed."})
        return

    if action == "approve":
        if not risk_results or risk_results[0].get("verdict") != "PASS":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Blocked by trader-risk."})
            return

        order = orders[0]
        subprocess.run(
            [sys.executable, str(BOT_DIR / "skills" / "trader-broker" / "ticket.py"), "approve", "1", "--said", "Approved via Telegram"],
            cwd=str(BOT_DIR),
            capture_output=True,
        )
        try:
            res = alpaca_paper.submit_paper_bracket(order, workdir=BOT_DIR)
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Submitted {symbol} paper order!"})
            tg_api(
                token,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        f"PAPER ORDER PLACED: {order['side'].upper()} {order['qty']} {symbol}\n"
                        f"Order ID: {res.get('id')}\n"
                        f"Status: {res.get('status')}\n"
                        f"Stop-Loss: ${order['stop_loss_stop_price']} | Take-Profit: ${order['take_profit_limit_price']}"
                    ),
                },
            )
        except Exception as exc:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Order submission failed."})
            tg_api(token, "sendMessage", {"chat_id": chat_id, "text": f"Failed to place {symbol} paper order: {exc}"})


def main() -> int:
    bot.load_dotenv(BOT_DIR)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID", file=sys.stderr)
        return 1

    print("Telegram approval listener started (paper trading only)...", file=sys.stderr)
    offset = 0
    while True:
        try:
            res = tg_api(token, "getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ["callback_query"]})
            for upd in res.get("result", []):
                offset = max(offset, int(upd["update_id"]) + 1)
                if "callback_query" in upd:
                    handle_callback(token, chat_id, upd["callback_query"])
        except Exception as exc:
            print(f"[LISTENER ERROR] {exc}", file=sys.stderr)
            time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
