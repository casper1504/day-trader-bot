#!/usr/bin/env python3
"""
Day Trader Skill Orchestrator Bot (v1)

Chains the day-trader-skill CLI tools end-to-end:
  1. Market clock (trader-alerts)
  2. Universe & chart scan (trader-scanner)
  3. Breaking news & red-flag filter (trader-news)
  4. Entry timing on 5-minute bars (trader-entry)
  5. Stop & target planning (trader-exit)
  6. 10,000-replay Monte Carlo + 60-day history (trader-timemachine)
  7. Transparent multi-factor ranking to pick the top candidate
  8. Position sizing (trader-budget), risk check (trader-risk),
     paper order ticket (trader-broker), and optional alerts (trader-alerts)

Safety: Never places live or paper orders automatically. Always stops at a
risk-checked ticket requiring explicit human approval.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RED_FLAG_KEYWORDS = (
    "bankruptcy",
    "chapter 11",
    "delist",
    "trading halt",
    "halted",
    "restatement",
    "sec investigation",
    "fraud",
    "subpoena",
    "secondary offering",
    "public offering",
    "dilution",
)

POSITIVE_KEYWORDS = (
    "beats",
    "beat estimates",
    "raises guidance",
    "upgrade",
    "upgraded",
    "buyback",
    "contract",
    "approval",
    "fda",
)


@dataclass
class CandidateResult:
    symbol: str
    setup: str
    scanner_price: float | None = None
    entry_status: str = "unknown"
    entry_price: float | None = None
    entry_time: str | None = None
    or_high: float | None = None
    or_low: float | None = None
    stop: float | None = None
    target: float | None = None
    risk_per_share: float | None = None
    reward_risk: float | None = None
    flat_by: str = "15:55"
    mc_p_target: float | None = None
    mc_p_stop: float | None = None
    mc_p_neither: float | None = None
    mc_p_green: float | None = None
    mc_avg_r: float | None = None
    mc_median_close: float | None = None
    mc_p5_close: float | None = None
    mc_p95_close: float | None = None
    mc_verdict: str = ""
    hist_fired: int = 0
    hist_avg_r: float | None = None
    news_count: int = 0
    news_move_pct: float | None = None
    red_flags: list[str] = field(default_factory=list)
    positive_catalysts: list[str] = field(default_factory=list)
    score: float = -999.0
    score_breakdown: dict[str, float] = field(default_factory=dict)
    skipped_reason: str | None = None


def run_cli(
    cmd: list[str],
    cwd: Path,
    timeout: int = 120,
) -> tuple[int, str, str]:
    """Run a skill script and return (returncode, stdout, stderr)."""
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def run_json_cli(
    cmd: list[str],
    cwd: Path,
    timeout: int = 120,
) -> tuple[int, dict[str, Any] | None, str]:
    """Run a skill script expecting JSON on stdout."""
    rc, out, err = run_cli(cmd, cwd=cwd, timeout=timeout)
    out_s = out.strip()
    if not out_s:
        return rc, None, err.strip()
    try:
        data = json.loads(out_s)
        return rc, data, err.strip()
    except json.JSONDecodeError:
        # Some scripts print a warning line before JSON; try parsing from first '{'
        idx = out_s.find("{")
        if idx != -1:
            try:
                return rc, json.loads(out_s[idx:]), err.strip()
            except json.JSONDecodeError:
                pass
        return rc, None, (err.strip() or out_s[:300])


def analyze_news_items(
    symbol: str,
    news_json: dict[str, Any] | None,
) -> tuple[int, float | None, list[str], list[str]]:
    """Extract news count, intraday move %, red flags, and positive catalysts."""
    if not news_json:
        return 0, None, [], []

    move_pct: float | None = None
    for m in news_json.get("moves", []):
        if str(m.get("ticker", "")).upper() == symbol.upper():
            pct = m.get("pct")
            if isinstance(pct, (int, float)):
                move_pct = float(pct)
            break

    items = [
        it for it in news_json.get("items", [])
        if str(it.get("ticker", "")).upper() == symbol.upper()
    ]

    red_flags: list[str] = []
    positives: list[str] = []
    for it in items:
        text = f"{it.get('title', '')} {it.get('summary', '')}".lower()
        tags = [str(t).lower() for t in it.get("tags", [])]
        for kw in RED_FLAG_KEYWORDS:
            if kw in text or kw in tags:
                if kw not in red_flags:
                    red_flags.append(kw)
        for kw in POSITIVE_KEYWORDS:
            if kw in text:
                if kw not in positives:
                    positives.append(kw)

    return len(items), move_pct, red_flags, positives


def score_candidate(c: CandidateResult) -> tuple[float, dict[str, float]]:
    """
    Compute a transparent composite score for ranking candidates.
    Higher is better. Returns (total_score, breakdown).
    """
    breakdown: dict[str, float] = {}

    # 1. Trigger readiness: confirmed breakout beats waiting
    if c.entry_status == "triggered":
        breakdown["trigger"] = 25.0
    elif c.entry_status == "waiting":
        breakdown["trigger"] = 5.0
    else:
        breakdown["trigger"] = -20.0

    # 2. Time Machine Monte Carlo Average R (primary statistical signal)
    if c.mc_avg_r is not None:
        breakdown["mc_avg_r"] = round(c.mc_avg_r * 100.0, 2)
    else:
        breakdown["mc_avg_r"] = -50.0

    # 3. Target-vs-Stop edge over break-even (adjusted for reward:risk)
    if (
        c.mc_p_target is not None
        and c.mc_p_stop is not None
        and c.reward_risk is not None
        and (c.mc_p_target + c.mc_p_stop) > 0
    ):
        decided = c.mc_p_target + c.mc_p_stop
        win_share = c.mc_p_target / decided
        breakeven = 1.0 / (1.0 + c.reward_risk)
        edge_pts = (win_share - breakeven) * 100.0
        breakdown["mc_edge"] = round(edge_pts * 1.5, 2)
    else:
        breakdown["mc_edge"] = 0.0

    # 4. Real-session historical confirmation (last ~60 sessions)
    if c.hist_avg_r is not None and c.hist_fired >= 5:
        breakdown["history"] = round(c.hist_avg_r * 40.0, 2)
    else:
        breakdown["history"] = 0.0

    # 5. News & catalyst adjustments
    news_score = 0.0
    if c.red_flags:
        news_score -= 60.0 * len(c.red_flags)
    if c.positive_catalysts:
        news_score += min(10.0, 3.0 * len(c.positive_catalysts))
    breakdown["news"] = round(news_score, 2)

    total = round(sum(breakdown.values()), 2)
    return total, breakdown


def last_closed_entry_time(entry_json: dict[str, Any]) -> str | None:
    """
    Determine a valid 5-minute bar close time (e.g. '9:50 AM') for timemachine.py.
    If triggered, uses trigger time; otherwise uses the last closed bar's close time.
    """
    trig = entry_json.get("trigger")
    if isinstance(trig, dict) and trig.get("time"):
        return str(trig["time"])

    last = entry_json.get("last")
    if isinstance(last, dict) and last.get("bar_start"):
        bar_start = str(last["bar_start"])  # e.g. "09:45"
        try:
            hh, mm = map(int, bar_start.split(":"))
            total_min = hh * 60 + mm + 5
            if total_min >= 16 * 60:
                return "9:50 AM"
            ch, cm = divmod(total_min, 60)
            ampm = "AM" if ch < 12 else "PM"
            h12 = ch if 1 <= ch <= 12 else (ch - 12 if ch > 12 else 12)
            return f"{h12}:{cm:02d} {ampm}"
        except ValueError:
            pass
    return None


def ensure_universe(skills_dir: Path, workdir: Path) -> None:
    """Ensure trader/universe.txt exists and is no older than 7 days."""
    uni = workdir / "trader" / "universe.txt"
    if uni.exists():
        age_days = (time.time() - uni.stat().st_mtime) / 86400.0
        if age_days < 7.0:
            return
    print("[1/7] Refreshing US stock universe (Nasdaq Trader)...", file=sys.stderr)
    rc, _, err = run_cli(
        [sys.executable, str(skills_dir / "trader-scanner" / "scan.py"), "universe"],
        cwd=workdir,
    )
    if rc != 0:
        raise RuntimeError(f"Failed to build universe: {err}")


def run_pipeline(args: argparse.Namespace) -> dict[str, Any]:
    workdir = Path(args.workdir).resolve()
    skills_dir = Path(args.skills_dir).resolve()
    (workdir / "trader").mkdir(parents=True, exist_ok=True)

    config_path = workdir / "trader" / "config.json"
    if not config_path.exists():
        example_cfg = skills_dir / "trader-budget" / "config.example.json"
        if example_cfg.exists():
            config_path.write_text(example_cfg.read_text())

    # 1. Market Clock
    _, clock, _ = run_json_cli(
        [sys.executable, str(skills_dir / "trader-alerts" / "alerts.py"), "clock", "--json"],
        cwd=workdir,
    )
    clock = clock or {}
    ny_time_str = str(clock.get("now_new_york", ""))
    market_open = bool(clock.get("open", False))
    hhmm = ny_time_str.split(" ")[-1] if " " in ny_time_str else "00:00"

    # Decide scan mode
    mode = args.mode
    if mode == "auto":
        mode = "orb" if (market_open and "09:50" <= hhmm <= "15:25") else "daily"

    if not args.symbols:
        ensure_universe(skills_dir, workdir)

    # 2. Scanner
    scan_cmd = [
        sys.executable,
        str(skills_dir / "trader-scanner" / "scan.py"),
        mode,
        "--json",
    ]
    if args.symbols:
        scan_cmd += ["--symbols", args.symbols]
    elif args.limit and mode == "daily":
        scan_cmd += ["--limit", str(args.limit)]
    elif args.limit and mode == "orb":
        scan_cmd += ["--limit", str(args.limit)]

    print(f"[2/7] Running {mode.upper()} chart scan...", file=sys.stderr)
    rc_scan, scan_data, scan_err = run_json_cli(scan_cmd, cwd=workdir, timeout=300)

    # Fallback: if auto chose orb and found 0 hits, try daily scan for plan-ahead candidates
    if mode == "orb" and (not scan_data or not scan_data.get("hits")) and args.mode == "auto":
        print("      0 ORB hits right now; falling back to daily scan for top setups...", file=sys.stderr)
        mode = "daily"
        scan_cmd = [
            sys.executable,
            str(skills_dir / "trader-scanner" / "scan.py"),
            "daily",
            "--json",
        ]
        if args.symbols:
            scan_cmd += ["--symbols", args.symbols]
        elif args.limit:
            scan_cmd += ["--limit", str(args.limit)]
        rc_scan, scan_data, scan_err = run_json_cli(scan_cmd, cwd=workdir, timeout=300)

    hits = (scan_data or {}).get("hits", [])
    if not hits:
        return {
            "status": "no_candidates",
            "clock": clock,
            "mode": mode,
            "scan": scan_data,
            "message": scan_err or "Scanner found 0 matching charts.",
            "candidates": [],
            "winner": None,
        }

    # Cap candidates to keep runtime fast and polite to Yahoo
    selected_hits = hits[: args.max_candidates]
    symbols = [str(h["symbol"]).upper() for h in selected_hits]
    print(f"[3/7] Checking breaking news for {len(symbols)} candidates: {', '.join(symbols)}", file=sys.stderr)

    # 3. News check (batch)
    news_cmd = [
        sys.executable,
        str(skills_dir / "trader-news" / "news.py"),
        "--tickers",
        *symbols,
        "--dry-run",
        "--json",
    ]
    if not args.with_sec:
        news_cmd.append("--no-sec")
    _, news_data, _ = run_json_cli(news_cmd, cwd=workdir, timeout=60)

    # 4-6. Evaluate each candidate through Entry -> Exit -> Time Machine
    candidates: list[CandidateResult] = []
    for idx, hit in enumerate(selected_hits, start=1):
        sym = str(hit["symbol"]).upper()
        setup_name = str(hit.get("setup") or hit.get("setups") or mode)
        cand = CandidateResult(
            symbol=sym,
            setup=setup_name,
            scanner_price=hit.get("price") or hit.get("close"),
        )
        cand.news_count, cand.news_move_pct, cand.red_flags, cand.positive_catalysts = (
            analyze_news_items(sym, news_data)
        )

        print(f"[4-6/7] ({idx}/{len(selected_hits)}) Evaluating {sym} (entry -> exit -> timemachine)...", file=sys.stderr)

        # Entry check
        _, entry_data, entry_err = run_json_cli(
            [
                sys.executable,
                str(skills_dir / "trader-entry" / "entry.py"),
                "check",
                sym,
                "--json",
            ],
            cwd=workdir,
            timeout=30,
        )
        if not entry_data:
            cand.skipped_reason = f"entry check failed: {entry_err}"
            candidates.append(cand)
            continue

        cand.entry_status = str(entry_data.get("status", "unknown"))
        or_info = entry_data.get("opening_range") or {}
        cand.or_high = or_info.get("high")
        cand.or_low = or_info.get("low")

        trig = entry_data.get("trigger")
        if cand.entry_status == "triggered" and isinstance(trig, dict):
            cand.entry_price = float(trig["price"])
            cand.entry_time = str(trig["time"])
        elif cand.or_high is not None and cand.or_low is not None:
            # Plan ahead slightly above the opening-range high
            cand.entry_price = round(float(cand.or_high) + 0.05, 2)
            cand.entry_time = last_closed_entry_time(entry_data)
        else:
            cand.skipped_reason = f"no opening range available ({entry_data.get('reason', cand.entry_status)})"
            candidates.append(cand)
            continue

        # Exit plan
        exit_cmd = [
            sys.executable,
            str(skills_dir / "trader-exit" / "exit.py"),
            "plan",
            "--symbol",
            sym,
            "--entry",
            f"{cand.entry_price:.2f}",
            "--or-high",
            f"{float(cand.or_high):.2f}",
            "--or-low",
            f"{float(cand.or_low):.2f}",
            "--stop",
            args.stop,
            "--target",
            args.target,
            "--json",
        ]
        rc_exit, exit_data, exit_err = run_json_cli(exit_cmd, cwd=workdir, timeout=30)
        if rc_exit != 0 or not exit_data:
            cand.skipped_reason = f"exit plan refused: {exit_err}"
            candidates.append(cand)
            continue

        cand.stop = float(exit_data["stop"])
        cand.target = float(exit_data["target"])
        cand.risk_per_share = float(exit_data["risk_per_share"])
        cand.reward_risk = float(exit_data["reward_risk"])
        cand.flat_by = str(exit_data.get("flat_by", "15:55"))

        # Time Machine simulation
        if not cand.entry_time:
            cand.skipped_reason = "no closed 5-minute bar yet for Time Machine"
            candidates.append(cand)
            continue

        tm_date = str(entry_data.get("date") or clock.get("date") or "")
        tm_cmd = [
            sys.executable,
            str(skills_dir / "trader-timemachine" / "timemachine.py"),
            "run",
            "--symbol",
            sym,
            "--date",
            tm_date,
            "--entry",
            f"{cand.entry_price:.2f}",
            "--stop",
            f"{cand.stop:.2f}",
            "--target",
            f"{cand.target:.2f}",
            "--entry-time",
            cand.entry_time,
            "--until",
            cand.flat_by,
            "--replays",
            str(args.replays),
            "--seed",
            str(args.seed),
            "--json",
        ]
        rc_tm, tm_data, tm_err = run_json_cli(tm_cmd, cwd=workdir, timeout=60)
        if rc_tm != 0 or not tm_data:
            cand.skipped_reason = f"timemachine failed: {tm_err}"
            candidates.append(cand)
            continue

        mc = tm_data.get("mc") or {}
        hist = tm_data.get("history") or {}
        cand.mc_p_target = mc.get("p_target")
        cand.mc_p_stop = mc.get("p_stop")
        cand.mc_p_neither = mc.get("p_neither")
        cand.mc_p_green = mc.get("p_green")
        cand.mc_avg_r = mc.get("avg_R")
        cand.mc_median_close = mc.get("median_close")
        cand.mc_p5_close = mc.get("p5_close")
        cand.mc_p95_close = mc.get("p95_close")
        cand.mc_verdict = str(tm_data.get("verdict", ""))
        cand.hist_fired = int(hist.get("fired", 0) or 0)
        cand.hist_avg_r = hist.get("avg_R")

        cand.score, cand.score_breakdown = score_candidate(cand)
        candidates.append(cand)

    # Sort candidates by score descending
    ranked = sorted(candidates, key=lambda x: x.score, reverse=True)
    valid_ranked = [c for c in ranked if c.skipped_reason is None]

    if not valid_ranked:
        return {
            "status": "no_valid_plans",
            "clock": clock,
            "mode": mode,
            "candidates": [asdict(c) for c in ranked],
            "winner": None,
        }

    winner = valid_ranked[0]
    print(f"[7/7] Sizing & risk-checking top candidate: {winner.symbol} (score {winner.score})", file=sys.stderr)

    # Write final plan.json for the winner
    run_cli(
        [
            sys.executable,
            str(skills_dir / "trader-exit" / "exit.py"),
            "plan",
            "--symbol",
            winner.symbol,
            "--entry",
            f"{winner.entry_price:.2f}",
            "--or-high",
            f"{float(winner.or_high):.2f}",
            "--or-low",
            f"{float(winner.or_low):.2f}",
            "--stop",
            args.stop,
            "--target",
            args.target,
            "--write",
        ],
        cwd=workdir,
    )

    # Refresh delayed quote -> trader/prices.json
    run_cli(
        [
            sys.executable,
            str(skills_dir / "trader-alerts" / "alerts.py"),
            "quote",
            winner.symbol,
            "--write",
        ],
        cwd=workdir,
    )

    # Budget sizing -> trader/orders.json
    size_cmd = [
        sys.executable,
        str(skills_dir / "trader-budget" / "size.py"),
        "--write",
        "--json",
    ]
    if args.budget is not None:
        size_cmd += ["--budget", str(args.budget)]
    _, size_data, size_err = run_json_cli(size_cmd, cwd=workdir)

    # Risk check -> trader/risk_verdicts.json
    _, risk_data, risk_err = run_json_cli(
        [sys.executable, str(skills_dir / "trader-risk" / "check.py"), "--json"],
        cwd=workdir,
    )

    # Broker ticket (display only — never auto-places)
    _, ticket_out, _ = run_cli(
        [sys.executable, str(skills_dir / "trader-broker" / "ticket.py"), "show"],
        cwd=workdir,
    )

    # Optional: register alerts for stop, target, flat-by
    alerts_out = ""
    if args.set_alerts:
        _, alerts_out, _ = run_cli(
            [sys.executable, str(skills_dir / "trader-alerts" / "alerts.py"), "add", "--from-plan"],
            cwd=workdir,
        )

    report = {
        "status": "ok",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "clock": clock,
        "mode": mode,
        "seed": args.seed,
        "replays": args.replays,
        "candidates": [asdict(c) for c in ranked],
        "winner": asdict(winner),
        "sizing": size_data,
        "sizing_error": size_err or None,
        "risk": risk_data,
        "risk_error": risk_err or None,
        "ticket_text": ticket_out.strip(),
        "alerts_text": alerts_out.strip() or None,
    }

    report_path = workdir / "trader" / "bot_report.json"
    report_path.write_text(json.dumps(report, indent=2))
    return report


def print_report(report: dict[str, Any]) -> None:
    status = report.get("status")
    clock = report.get("clock") or {}
    print("=" * 72)
    print(
        f"DAY TRADER BOT REPORT  |  NY: {clock.get('now_new_york', '?')}  |  "
        f"Mode: {report.get('mode', '?').upper()}  |  Status: {status}"
    )
    print("=" * 72)

    if status != "ok":
        print(report.get("message") or f"No tradeable setup found ({status}).")
        for c in report.get("candidates", []):
            print(f"  - {c['symbol']:<6} skipped: {c.get('skipped_reason')}")
        return

    print("\nRANKED CANDIDATES (seed %s, %s replays):" % (report["seed"], report["replays"]))
    print(f"{'Rank':<5}{'Sym':<7}{'Status':<10}{'Entry':>8}{'Stop':>8}{'Target':>8}{'AvgR':>8}{'HistR':>8}  {'Flags':<6}{'Score':>8}")
    print("-" * 78)
    for i, c in enumerate(report["candidates"], start=1):
        if c.get("skipped_reason"):
            print(f"{i:<5}{c['symbol']:<7}{'SKIP':<10}  {c['skipped_reason']}")
            continue
        avg_r = f"{c['mc_avg_r']:+.3f}" if c["mc_avg_r"] is not None else "n/a"
        hist_r = f"{c['hist_avg_r']:+.3f}" if c["hist_avg_r"] is not None else "n/a"
        flags = str(len(c["red_flags"])) if c["red_flags"] else "-"
        print(
            f"{i:<5}{c['symbol']:<7}{c['entry_status']:<10}"
            f"{c['entry_price']:>8.2f}{c['stop']:>8.2f}{c['target']:>8.2f}"
            f"{avg_r:>8}{hist_r:>8}  {flags:<6}{c['score']:>8.2f}"
        )

    w = report["winner"]
    print("\nTOP PICK:", w["symbol"], f"(score {w['score']})")
    print(f"  Entry:  ${w['entry_price']:.2f} ({w['entry_status']}; bar close {w['entry_time']})")
    print(f"  Stop:   ${w['stop']:.2f} | Target: ${w['target']:.2f} | Risk/sh: ${w['risk_per_share']:.2f} ({w['reward_risk']}R)")
    print(
        f"  Time Machine: target {w['mc_p_target']*100:.1f}% | stop {w['mc_p_stop']*100:.1f}% | "
        f"neither {w['mc_p_neither']*100:.1f}% | avg R {w['mc_avg_r']:+.3f}"
    )
    print(f"  Verdict: {w['mc_verdict']}")
    if w["red_flags"]:
        print(f"  WARNING - News red flags: {', '.join(w['red_flags'])}")

    sizing = (report.get("sizing") or {}).get("sizing") or {}
    if sizing:
        if sizing.get("refusal"):
            print(f"\nSIZING REFUSED: {sizing['refusal']}")
        else:
            print(
                f"\nSIZING: {sizing.get('qty')} shares (${sizing.get('cost', 0):.2f}, "
                f"max loss ${sizing.get('max_loss', 0):.2f}, bound by {sizing.get('bound_by')})"
            )

    risk = report.get("risk") or {}
    if risk.get("results"):
        r0 = risk["results"][0]
        print(f"RISK CHECK: {r0.get('verdict')} (paper={risk.get('paper')})")
        for reason in r0.get("reasons", []):
            print(f"  BLOCK reason: {reason}")
        for warn in r0.get("warnings", []):
            print(f"  warning: {warn}")

    if report.get("ticket_text"):
        print("\nORDER TICKET (APPROVAL REQUIRED — NOTHING PLACED):")
        print(report["ticket_text"])

    print("\nSaved full report to trader/bot_report.json")
    print("Note: Education & tooling only. Simulations are not predictions. Nothing was placed.")


def load_dotenv(workdir: Path) -> None:
    """Load KEY=VALUE pairs from workdir/.env into os.environ if not already set."""
    env_file = workdir / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def format_telegram_message(report: dict[str, Any]) -> str:
    """Build a concise plain-text/Markdown Telegram alert from a bot report."""
    w = report.get("winner") or {}
    clock = report.get("clock") or {}
    sizing = (report.get("sizing") or {}).get("sizing") or {}
    risk = report.get("risk") or {}
    r0 = (risk.get("results") or [{}])[0]

    verdict = r0.get("verdict", "UNKNOWN")
    status = str(w.get("entry_status", "unknown")).upper()
    sym = w.get("symbol", "?")
    lines = [
        f"Day Trader Bot | {sym} ({status}) | Risk: {verdict}",
        f"Time: {clock.get('now_new_york', '?')} ET | Mode: {str(report.get('mode', '?')).upper()} | Score: {w.get('score')}",
        f"Entry: ${w.get('entry_price', 0):.2f} | Stop: ${w.get('stop', 0):.2f} | Target: ${w.get('target', 0):.2f} ({w.get('reward_risk')}R)",
        f"Risk/sh: ${w.get('risk_per_share', 0):.2f} | Flat by: {w.get('flat_by', '15:55')} ET",
    ]
    if w.get("mc_p_target") is not None:
        lines.append(
            f"Time Machine: target {w['mc_p_target']*100:.1f}% | stop {w['mc_p_stop']*100:.1f}% | "
            f"avg R {w.get('mc_avg_r', 0):+.3f} (seed {report.get('seed', 19)})"
        )
    if sizing and not sizing.get("refusal"):
        lines.append(
            f"Size: {sizing.get('qty')} sh (${sizing.get('cost', 0):.2f}, max loss ${sizing.get('max_loss', 0):.2f})"
        )
    if w.get("red_flags"):
        lines.append(f"News flags: {', '.join(w['red_flags'])}")
    auto_order = report.get("auto_paper_order")
    if isinstance(auto_order, dict) and auto_order.get("id"):
        lines.append(
            f"PAPER ORDER PLACED (ID: {auto_order['id']}, status: {auto_order.get('status')}) — "
            f"entry + stop-loss ${w.get('stop', 0):.2f} + take-profit ${w.get('target', 0):.2f} set."
        )
    else:
        lines.append("Approval required — nothing was placed.")
    return "\n".join(lines)


def send_telegram_alert(
    report: dict[str, Any],
    workdir: Path,
    always: bool = False,
) -> dict[str, Any]:
    """
    Send a Telegram alert via Bot API if configured.
    By default, only sends when the winner is triggered and passed trader-risk,
    and deduplicates per (date, symbol, entry_time) in trader/telegram_sent.json.
    """
    load_dotenv(workdir)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"sent": False, "reason": "missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID"}

    if report.get("status") != "ok" or not report.get("winner"):
        return {"sent": False, "reason": "no valid winner"}

    w = report["winner"]
    risk_results = (report.get("risk") or {}).get("results") or []
    passed = bool(risk_results and risk_results[0].get("verdict") == "PASS")
    if not always and not (w.get("entry_status") == "triggered" and passed):
        return {"sent": False, "reason": "not triggered+PASS (use --telegram-always to override)"}

    # Deduplicate alerts so a 5-minute cron doesn't repeat the same trigger
    dedup_path = workdir / "trader" / "telegram_sent.json"
    sent_keys: list[str] = []
    if dedup_path.exists():
        try:
            sent_keys = json.loads(dedup_path.read_text())
        except json.JSONDecodeError:
            sent_keys = []

    date_str = str((report.get("clock") or {}).get("date", ""))
    dedup_key = f"{date_str}:{w.get('symbol')}:{w.get('entry_status')}:{w.get('entry_time')}"
    if not always and dedup_key in sent_keys:
        return {"sent": False, "reason": f"already sent ({dedup_key})"}

    text = format_telegram_message(report)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body_dict: dict[str, Any] = {"chat_id": chat_id, "text": text}
    # Attach Approve/Decline inline buttons if not already auto-placed
    if not report.get("auto_paper_order") and passed:
        sym = str(w.get("symbol", "")).upper()
        body_dict["reply_markup"] = {
            "inline_keyboard": [
                [
                    {"text": f"Approve Paper ({sym})", "callback_data": f"approve:{sym}"},
                    {"text": "Decline", "callback_data": f"decline:{sym}"},
                ]
            ]
        }
    payload = json.dumps(body_dict).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if body.get("ok"):
            if dedup_key not in sent_keys:
                sent_keys.append(dedup_key)
                dedup_path.write_text(json.dumps(sent_keys[-200:], indent=2))
            return {"sent": True, "key": dedup_key}
        return {"sent": False, "reason": str(body)}
    except urllib.error.URLError as exc:
        return {"sent": False, "reason": f"telegram request failed: {exc}"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_root = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="Day Trader Skill Orchestrator Bot")
    p.add_argument("--mode", choices=["auto", "orb", "daily"], default="auto", help="Scanner mode (default: auto)")
    p.add_argument("--symbols", help="Comma-separated tickers to scan instead of the full universe")
    p.add_argument("--limit", type=int, default=300, help="Max symbols from universe to scan (default: 300)")
    p.add_argument("--max-candidates", type=int, default=5, help="Top scanner hits to deeply evaluate (default: 5)")
    p.add_argument("--stop", default="or-mid", help="Exit stop rule: or-mid, or-low, pct:X, atr:K (default: or-mid)")
    p.add_argument("--target", default="2R", help="Exit target rule: 1R, 1.5R, 2R, price:X (default: 2R)")
    p.add_argument("--budget", type=float, default=None, help="Override config budget in USD")
    p.add_argument("--replays", type=int, default=10000, help="Time Machine Monte Carlo replays (default: 10000)")
    p.add_argument("--seed", type=int, default=19, help="Time Machine RNG seed (default: 19)")
    p.add_argument("--with-sec", action="store_true", help="Also fetch SEC EDGAR 8-K filings in trader-news")
    p.add_argument("--set-alerts", action="store_true", help="Register stop/target/flat-by alerts for the winner")
    p.add_argument("--telegram", action="store_true", help="Send Telegram alert when a triggered PASS trade is found")
    p.add_argument("--telegram-always", action="store_true", help="Send Telegram alert on every ok run (even waiting)")
    p.add_argument("--auto-paper", action="store_true", help="Auto-submit triggered PASS bracket orders to Alpaca Paper Trading")
    p.add_argument("--min-avg-r", type=float, default=0.05, help="Minimum Monte Carlo avg_R for --auto-paper (default 0.05)")
    p.add_argument("--watch", action="store_true", help="Loop continuously every --interval seconds until a PASS triggered trade is found")
    p.add_argument("--interval", type=int, default=300, help="Seconds between --watch cycles (default: 300)")
    p.add_argument("--skills-dir", default=str(default_root / "skills"), help="Path to day-trader-skill folder")
    p.add_argument("--workdir", default=str(default_root), help="Working directory where trader/ files live")
    p.add_argument("--json", action="store_true", help="Print JSON report instead of human summary")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    workdir = Path(args.workdir).resolve()
    while True:
        report = run_pipeline(args)

        winner = report.get("winner") or {}
        risk_results = (report.get("risk") or {}).get("results") or []
        passed = bool(risk_results and risk_results[0].get("verdict") == "PASS")
        orders = (report.get("sizing") or {}).get("orders") or []
        avg_r = winner.get("mc_avg_r")
        edge_ok = avg_r is not None and float(avg_r) >= args.min_avg_r

        if args.auto_paper and winner.get("entry_status") == "triggered" and passed and orders and edge_ok:
            load_dotenv(workdir)
            import alpaca_paper

            try:
                res = alpaca_paper.submit_paper_bracket(orders[0], workdir=workdir)
                report["auto_paper_order"] = res
                if not args.json:
                    print(f"[AUTO-PAPER] Placed bracket order {res.get('id')} ({res.get('status')})", file=sys.stderr)
            except Exception as exc:
                report["auto_paper_error"] = str(exc)
                if not args.json:
                    print(f"[AUTO-PAPER ERROR] {exc}", file=sys.stderr)

        if args.telegram or args.telegram_always:
            should_notify = args.telegram_always or (not args.auto_paper) or bool(report.get("auto_paper_order"))
            if should_notify:
                tg_res = send_telegram_alert(report, workdir=workdir, always=args.telegram_always)
                report["telegram"] = tg_res
                if not args.json:
                    print(f"[TELEGRAM] {tg_res}", file=sys.stderr)
            elif not args.json:
                print(
                    f"[TELEGRAM] skipped (auto-paper did not place order; avg_R={avg_r}, min={args.min_avg_r})",
                    file=sys.stderr,
                )

        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print_report(report)

        if not args.watch:
            return 0 if report.get("status") == "ok" else 1

        if winner.get("entry_status") == "triggered" and passed:
            print("\n[WATCH] Triggered PASS trade found. Stopping watch loop.", file=sys.stderr)
            return 0

        print(f"\n[WATCH] Sleeping {args.interval}s before next cycle...", file=sys.stderr)
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
