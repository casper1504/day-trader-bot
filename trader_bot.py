#!/usr/bin/env python3
"""trader_bot.py - an orchestrator and paper broker for the 11-skill Day Trader pack.

It chains the installed skills in the order the pack was designed for:

    scanner -> news -> entry -> exit -> budget -> risk -> broker

Two execution modes:

  paper  (default, and the only mode `session` uses)
         The bot records the fill with trader-broker's ticket.py, stores the
         bracket's stop-loss and take-profit in trader/state/paper.json, and
         closes the position when a quote touches either leg or when the
         flat-by time arrives. Nothing leaves this machine.

  live   (gated, single trade only)
         `trade --live --confirm-live --yes` builds the exact Alpaca bracket
         order and POSTs it. The pack's own rule is that a human approves every
         order; never run this unattended.

A stop is an order, not a promise: in a fast market it can fill below its
price. Nothing here is financial advice.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# --------------------------------------------------------------------------- constants

DEFAULT_SKILLS_DIR = Path.home() / ".claude" / "skills"
SKILLS = {
    "scanner": ("trader-scanner", "scan.py"),
    "news": ("trader-news", "news.py"),
    "entry": ("trader-entry", "entry.py"),
    "exit": ("trader-exit", "exit.py"),
    "timemachine": ("trader-timemachine", "timemachine.py"),
    "budget": ("trader-budget", "size.py"),
    "risk": ("trader-risk", "check.py"),
    "broker": ("trader-broker", "ticket.py"),
    "alerts": ("trader-alerts", "alerts.py"),
    "analyst": ("trader-analyst", "facts.py"),
}

CONFIG_DEFAULTS = {
    "budget": 5000,
    "cash_buffer_pct": 10,
    "max_position_pct": 75,
    "max_order_usd": 4000,
    "min_order_usd": 5,
    "max_loss_per_trade_usd": 50,
    "max_daily_loss_usd": 150,
    "max_trades_per_day": 3,
    "max_orders_per_day": 10,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "no_entries_before": "09:45",
    "no_entries_after": "15:30",
    "flat_by": "15:55",
    "fractional": False,
    "broker": "alpaca",
    "engine": "local",
    "bracket_tif": "gtc",
    "paper": True,
    "blocked": [],
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "pdt_guard": False,
    "sec_user_agent": "Day Trader Bot day-trader@example.com",
}

NYSE_HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}
NYSE_EARLY_CLOSE = {"2026-11-27", "2026-12-24", "2027-11-26"}

WORKDIR = Path.cwd()
SKILLS_DIR = DEFAULT_SKILLS_DIR


class BotError(Exception):
    pass


class DuplicateOrder(BotError):
    """Alpaca refused a client_order_id it has already seen.

    This is the guard that lets the laptop and the GitHub runner both be
    active: whichever submits first wins, the other is a no-op.
    """

    def __init__(self, client_order_id):
        super().__init__("duplicate client_order_id %s (already submitted today)" % client_order_id)
        self.client_order_id = client_order_id


# --------------------------------------------------------------------------- time (New York)

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def real_now_et():
    utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    return to_eastern(utc)


def parse_et(text):
    """A naive time is New York time, like the skills' --now."""
    if not text:
        return real_now_et()
    return datetime.datetime.fromisoformat(text.strip().replace("Z", ""))


def now_text(now_et):
    return now_et.strftime("%Y-%m-%d %H:%M")


def parse_hhmm(text):
    h, m = str(text).split(":")
    return datetime.time(int(h), int(m))


def is_market_day(d):
    return d.weekday() < 5 and d.isoformat() not in NYSE_HOLIDAYS


def market_close(d):
    return datetime.time(13, 0) if d.isoformat() in NYSE_EARLY_CLOSE else datetime.time(16, 0)


def is_market_open(now_et):
    if not is_market_day(now_et.date()):
        return False
    return datetime.time(9, 30) <= now_et.time() < market_close(now_et.date())


# --------------------------------------------------------------------------- files

def path(rel):
    return WORKDIR / rel


def read_json(rel, default=None):
    p = path(rel)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise BotError("%s is not valid JSON: %s" % (p, e))


def write_json(rel, data):
    p = path(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def load_config():
    cfg = dict(CONFIG_DEFAULTS)
    cfg.update(read_json("trader/config.json", {}) or {})
    return cfg


def load_paper():
    return read_json("trader/state/paper.json", {"open": [], "closed": []}) or {"open": [], "closed": []}


def save_paper(state):
    write_json("trader/state/paper.json", state)


# --------------------------------------------------------------------------- skill runner

def skill_path(name):
    folder, script = SKILLS[name]
    p = SKILLS_DIR / folder / script
    if not p.exists():
        raise BotError(
            "skill script not found: %s\n"
            "Install the Day Trader skills into %s (see the README), or pass --skills-dir."
            % (p, SKILLS_DIR)
        )
    return p


def run_skill(name, args, quiet=False, allow_fail=False):
    """Run one skill script in WORKDIR. Returns (code, stdout, stderr)."""
    p = skill_path(name)
    cmd = [sys.executable, str(p)] + [str(a) for a in args]
    r = subprocess.run(cmd, cwd=str(WORKDIR), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out, err = (r.stdout or "").strip(), (r.stderr or "").strip()
    if not quiet:
        if out:
            print(out)
        if err:
            print(err, file=sys.stderr)
    if r.returncode != 0 and not allow_fail:
        raise BotError("%s %s failed (exit %d)\n%s"
                       % (p.name, " ".join(map(str, args)), r.returncode, err or out))
    return r.returncode, out, err


# --------------------------------------------------------------------------- workspace

def setup_workspace(cfg_overrides=None, force=False):
    (WORKDIR / "trader" / "state").mkdir(parents=True, exist_ok=True)
    cfg_path = path("trader/config.json")
    if force or not cfg_path.exists():
        cfg = dict(CONFIG_DEFAULTS)
        cfg.update(cfg_overrides or {})
        write_json("trader/config.json", cfg)
    else:
        cfg = load_config()
    pf = path("trader/portfolio.json")
    if not pf.exists():
        write_json("trader/portfolio.json", {"cash": float(cfg.get("budget") or 0), "positions": []})
    return cfg


# --------------------------------------------------------------------------- quotes

def quote(symbol, now_et=None, quiet=True):
    """Fetch a delayed quote through trader-alerts and return the price, or None.

    The pinned clock is deliberately NOT forwarded: a quote is the latest price,
    and trader-alerts waits for data newer than a pinned time, which hangs when
    you replay a past session.
    """
    args = ["quote", symbol.upper(), "--write"]
    run_skill("alerts", args, quiet=quiet, allow_fail=True)
    doc = read_json("trader/prices.json", {}) or {}
    prices = doc.get("prices", doc) if isinstance(doc, dict) else {}
    try:
        return float(prices.get(symbol.upper()))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- paper broker

def paper_open(order, trade_date, cfg, now_et=None):
    """Record the bracket entry as a local paper fill and store its SL/TP."""
    sym = str(order["symbol"]).upper()
    qty = int(float(order["qty"]))
    plan = order.get("plan") or {}
    entry = float(plan.get("entry") or order.get("limit_price") or 0)
    stop = float(order["stop_loss_stop_price"])
    target = float(order["take_profit_limit_price"])
    flat_by = plan.get("flat_by") or cfg.get("flat_by", "15:55")
    if entry <= 0:
        raise BotError("the bracket order has no usable entry price")
    if stop >= entry or target <= entry:
        raise BotError("the bracket is malformed: entry %.2f, stop %.2f, target %.2f"
                       % (entry, stop, target))
    fill_args = ["fill", "--symbol", sym, "--side", "buy", "--qty", str(qty),
                 "--price", "%.2f" % entry, "--date", trade_date]
    if now_et:
        fill_args += ["--now", now_text(now_et)]
    run_skill("broker", fill_args)
    risk = round((entry - stop) * qty, 2)
    state = load_paper()
    state["open"].append({
        "symbol": sym, "qty": qty, "entry": round(entry, 2), "stop": round(stop, 2),
        "target": round(target, 2), "risk": risk, "flat_by": flat_by, "date": trade_date,
        "opened_at": (now_et or real_now_et()).strftime("%Y-%m-%d %H:%M"),
        "why": order.get("why", ""),
    })
    save_paper(state)
    print("\nPAPER FILL: bought %d %s at %.2f. Stop %.2f, target %.2f, risk $%.2f, flat by %s."
          % (qty, sym, entry, stop, target, risk, flat_by))
    return state["open"][-1]


def manage_positions(cfg, now_et, force_flat=False, quiet=False):
    """One pass over open paper trades: close on stop, target, or flat-by."""
    state = load_paper()
    closed_any = False
    for t in list(state["open"]):
        price = quote(t["symbol"], now_et=now_et, quiet=quiet)
        exit_price, reason = None, None
        if price is not None:
            if price <= t["stop"]:
                exit_price, reason = t["stop"], "stop-loss"
            elif price >= t["target"]:
                exit_price, reason = t["target"], "take-profit"
            elif force_flat or now_et.time() >= parse_hhmm(t["flat_by"]):
                exit_price, reason = price, "flat-by"
        elif force_flat:
            exit_price, reason = t["entry"], "flat-by (no quote)"
        if exit_price is None:
            if not quiet:
                print("  %s %s: holding (stop %.2f / target %.2f%s)"
                      % (t["symbol"], "%.2f" % price if price else "?", t["stop"], t["target"],
                         ", no quote" if price is None else ""))
            continue
        run_skill("broker", ["fill", "--symbol", t["symbol"], "--side", "sell",
                             "--qty", str(t["qty"]), "--price", "%.2f" % exit_price,
                             "--date", now_et.date().isoformat(),
                             "--now", now_text(now_et)], quiet=quiet)
        pnl = round((exit_price - t["entry"]) * t["qty"], 2)
        t.update({"exit": round(exit_price, 2), "exit_reason": reason, "pnl": pnl,
                  "closed_at": now_et.strftime("%Y-%m-%d %H:%M")})
        state["open"].remove(t)
        state["closed"].append(t)
        closed_any = True
        print("\nPAPER CLOSE: sold %d %s at %.2f (%s). P&L %+.2f."
              % (t["qty"], t["symbol"], exit_price, reason, pnl))
    if closed_any:
        save_paper(state)
    return closed_any


# --------------------------------------------------------------------------- ledger rules

def today_trades(state, today):
    return [t for t in (state["open"] + state["closed"]) if t.get("date") == today]


def risk_used(state, today):
    return round(sum(float(t.get("risk") or 0) for t in today_trades(state, today)), 2)


def can_take_more(cfg, state, today):
    """The bot's own caps. trader-risk cannot see paper fills, so enforce here."""
    trades = today_trades(state, today)
    cap = int(cfg.get("max_trades_per_day") or 0)
    if cap and len(trades) >= cap:
        return False, "%d of %d trades already taken today" % (len(trades), cap)
    daily = float(cfg.get("max_daily_loss_usd") or 0)
    used = risk_used(state, today)
    per = float(cfg.get("max_loss_per_trade_usd") or 0)
    if daily and per and used + per > daily + 0.005:
        return False, "$%.2f at risk today plus $%.2f would pass the $%.2f daily cap" % (used, per, daily)
    return True, ""


def candidates(state, today, limit):
    """Top watchlist hits by dollar volume, skipping what we already traded."""
    doc = read_json("trader/watchlist.json", {}) or {}
    hits = [h for h in (doc.get("hits") or []) if isinstance(h, dict) and h.get("symbol")]

    def score(h):
        try:
            return float(h.get("price") or 0) * float(h.get("volume") or 0)
        except (TypeError, ValueError):
            return 0.0

    hits.sort(key=score, reverse=True)
    taken = {t["symbol"] for t in state["open"]}
    taken |= {t["symbol"] for t in today_trades(state, today)}
    out = []
    for h in hits:
        s = str(h["symbol"]).upper()
        if s in taken or s in out:
            continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- Alpaca broker

ALPACA_PAPER = "https://paper-api.alpaca.markets"
ALPACA_LIVE = "https://api.alpaca.markets"


def load_dotenv():
    """Read ALPACA_* from trader-bot/.env or ./.env when they are not already set."""
    for p in (Path(__file__).resolve().parent / ".env", WORKDIR / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def alpaca_creds():
    load_dotenv()
    key = os.environ.get("ALPACA_API_KEY")
    secret = os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise BotError(
            "no Alpaca keys. Set ALPACA_API_KEY and ALPACA_SECRET_KEY in the environment, or "
            "copy trader-bot/.env.example to trader-bot/.env and fill them in. "
            "Never paste keys into the chat.")
    return key, secret


def alpaca_base(cfg):
    return ALPACA_PAPER if cfg.get("paper", True) else ALPACA_LIVE


def alpaca(method, path, body=None, cfg=None):
    cfg = cfg or load_config()
    key, secret = alpaca_creds()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        alpaca_base(cfg) + path, data=data, method=method,
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                 "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(detail).get("message") or detail
        except ValueError:
            msg = detail
        raise BotError("Alpaca %s %s -> HTTP %d: %s" % (method, path, e.code, msg))
    except urllib.error.URLError as e:
        raise BotError("cannot reach Alpaca: %s" % e.reason)
    return json.loads(raw) if raw.strip() else {}


def alpaca_account(cfg):
    return alpaca("GET", "/v2/account", cfg=cfg)


def alpaca_positions(cfg):
    return alpaca("GET", "/v2/positions", cfg=cfg)


def alpaca_open_orders(cfg):
    return alpaca("GET", "/v2/orders?status=open&limit=500", cfg=cfg)


def alpaca_clock(cfg):
    return alpaca("GET", "/v2/clock", cfg=cfg)


def _parse_utc(iso):
    """Alpaca timestamps look like 2026-11-30T15:31:02.123456789Z.

    Returns naive UTC, which is what to_eastern() expects.
    """
    if not iso:
        return None
    text = str(iso).strip().replace("Z", "")
    if "." in text:
        head, frac = text.split(".", 1)
        text = head + "." + frac[:6]
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return when


def _leg_prices(order):
    """(stop, target) from a bracket parent's nested legs."""
    stop = target = None
    for leg in order.get("legs") or []:
        kind = str(leg.get("type") or "")
        if kind.startswith("stop") and leg.get("stop_price"):
            stop = float(leg["stop_price"])
        elif kind == "limit" and leg.get("limit_price"):
            target = float(leg["limit_price"])
    return stop, target


def alpaca_orders_since(days, cfg):
    since = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return alpaca("GET", "/v2/orders?status=all&direction=desc&limit=500&nested=true&after="
                  + since, cfg=cfg)


def alpaca_rebuild_state(cfg, now_et, positions=None):
    """Rebuild the local ledger and the pack's ticket log from Alpaca.

    A GitHub Actions runner starts with no files, so the caps in this file and
    the ones inside trader-risk would otherwise see zero trades every run and
    happily open a fourth. Alpaca already knows what filled, so read it there.
    """
    today = now_et.date().isoformat()
    if positions is None:
        positions = alpaca_positions(cfg)
    live = {str(p.get("symbol") or "").upper(): p for p in positions}
    orders = alpaca_orders_since(10, cfg)
    flat_by = cfg.get("flat_by", "15:55")

    buys, sells = [], []
    for o in orders:
        if o.get("status") != "filled":
            continue
        side = str(o.get("side") or "").lower()
        qty = float(o.get("filled_qty") or 0)
        px = float(o.get("filled_avg_price") or 0)
        if side not in ("buy", "sell") or qty <= 0 or px <= 0:
            continue
        stop, target = _leg_prices(o)
        row = {"symbol": str(o.get("symbol") or "").upper(), "qty": int(qty), "px": px,
               "at": _parse_utc(o.get("filled_at") or o.get("submitted_at")),
               "stop": stop, "target": target}
        (buys if side == "buy" else sells).append(row)
        # nested=true hides bracket children under the parent, so a stop or
        # take-profit fill only exists inside legs. Without this the ledger
        # never sees those exits and reports every stopped trade as pnl 0.
        for leg in o.get("legs") or []:
            if str(leg.get("side") or "").lower() != "sell":
                continue
            if str(leg.get("status") or "") != "filled":
                continue
            lqty = float(leg.get("filled_qty") or qty)
            lpx = float(leg.get("filled_avg_price") or 0)
            if lqty <= 0 or lpx <= 0:
                continue
            sells.append({"symbol": str(leg.get("symbol") or o.get("symbol") or "").upper(),
                          "qty": lqty, "px": lpx,
                          "at": _parse_utc(leg.get("filled_at") or leg.get("submitted_at")),
                          "stop": None, "target": None})

    floor = datetime.datetime.min
    buys.sort(key=lambda r: r["at"] or floor)
    sells.sort(key=lambda r: r["at"] or floor)

    ledger = {"open": [], "closed": [], "source": "alpaca"}
    log = {"orders": []}
    used = set()

    def stamp(when):
        return when.strftime("%Y-%m-%d %H:%M") if when else ""

    for b in buys:
        day = to_eastern(b["at"]).date().isoformat() if b["at"] else today
        exit_row, idx = None, None
        for i, s in enumerate(sells):
            if i in used or s["symbol"] != b["symbol"] or not s["at"] or not b["at"]:
                continue
            if s["at"] >= b["at"]:
                exit_row, idx = s, i
                break
        if idx is not None:
            used.add(idx)

        stop, target = float(b["stop"] or 0), float(b["target"] or 0)
        risk = round((b["px"] - stop) * b["qty"], 2) if stop else 0.0
        row = {"symbol": b["symbol"], "qty": b["qty"], "entry": round(b["px"], 2),
               "stop": round(stop, 2), "target": round(target, 2), "risk": risk,
               "flat_by": flat_by, "date": day, "opened_at": stamp(b["at"])}
        if exit_row is None and b["symbol"] in live:
            ledger["open"].append(row)
        else:
            out = exit_row["px"] if exit_row else b["px"]
            reason = "broker"
            # Flat-by first: our 15:55 market sell can land below the stop
            # (MU on Dec 2) and the price heuristic would mislabel it.
            if exit_row and exit_row["at"]:
                if to_eastern(exit_row["at"]).time() >= parse_hhmm(flat_by):
                    reason = "flat-by"
            if reason == "broker" and stop and out <= stop + 0.02:
                reason = "stop-loss"
            elif reason == "broker" and target and out >= target - 0.02:
                reason = "take-profit"
            row.update({"exit": round(out, 2), "exit_reason": reason,
                        "pnl": round((out - b["px"]) * b["qty"], 2),
                        "closed_at": stamp(exit_row["at"]) if exit_row else ""})
            ledger["closed"].append(row)

        rec = {"at": b["at"].strftime("%Y-%m-%dT%H:%M:%SZ") if b["at"] else "",
               "date": day, "symbol": b["symbol"], "side": "buy",
               "qty": str(b["qty"]), "price": b["px"],
               "plain": "BUY %d %s at %.2f" % (b["qty"], b["symbol"], b["px"])}
        if day == today:
            # status "placed" is what trader-risk counts against the daily caps.
            rec.update({"status": "placed", "kind": "entry", "max_loss": risk or None})
        else:
            rec["status"] = "filled"
        log["orders"].append(rec)

    for s in sells:
        day = to_eastern(s["at"]).date().isoformat() if s["at"] else today
        log["orders"].append({
            "at": s["at"].strftime("%Y-%m-%dT%H:%M:%SZ") if s["at"] else "",
            "date": day, "status": "filled", "symbol": s["symbol"], "side": "sell",
            "qty": str(s["qty"]), "price": s["px"],
            "plain": "SELL %d %s at %.2f" % (s["qty"], s["symbol"], s["px"])})

    # A position opened before the order window still has to be visible.
    covered = {r["symbol"] for r in ledger["open"]}
    for sym, p in live.items():
        if sym in covered:
            continue
        qty = int(float(p.get("qty") or 0))
        entry = float(p.get("avg_entry_price") or 0)
        if qty <= 0 or entry <= 0:
            continue
        print("WARNING: %s position predates the order window; stop/target unknown." % sym)
        ledger["open"].append({"symbol": sym, "qty": qty, "entry": round(entry, 2),
                               "stop": 0.0, "target": 0.0, "risk": 0.0,
                               "flat_by": flat_by, "date": today, "opened_at": ""})

    save_paper(ledger)
    write_json("trader/state/broker.json", log)
    return ledger


def alpaca_sync_portfolio(cfg):
    """Write trader/portfolio.json from the Alpaca account, capped at your budget."""
    acct = alpaca_account(cfg)
    positions = alpaca_positions(cfg)
    budget = float(cfg.get("budget") or 0)
    equity = float(acct.get("equity") or 0)
    sleeve = min(budget, equity) if budget else equity
    invested = 0.0
    rows = []
    for p in positions:
        qty = float(p.get("qty") or 0)
        if qty <= 0:
            continue
        avg = float(p.get("avg_entry_price") or 0)
        cost = round(qty * avg, 2)
        invested += cost
        rows.append({"ticker": p["symbol"], "shares": qty,
                     "lots": [{"id": "%s-1" % p["symbol"],
                               "date": real_now_et().date().isoformat(),
                               "shares": qty, "cost": cost}]})
    cash = round(max(sleeve - invested, 0.0), 2)
    write_json("trader/portfolio.json", {"cash": cash, "positions": rows, "source": "alpaca",
                                         "equity": round(equity, 2),
                                         "buying_power": acct.get("buying_power")})
    return acct, positions


def alpaca_submit_bracket(order, cfg, client_order_id=None):
    """Send the pack's bracket as a real Alpaca bracket order.

    client_order_id makes the submission idempotent: Alpaca rejects a second
    order with the same id, so the laptop and the GitHub runner cannot both
    enter the same trade on the same day.
    """
    qty = int(float(order["qty"]))
    if qty <= 0:
        raise BotError("qty is zero; nothing to send")
    body = {
        "symbol": str(order["symbol"]).upper(),
        "qty": str(qty),
        "side": "buy",
        "type": "market",
        "time_in_force": str(cfg.get("bracket_tif") or "gtc").lower(),
        "order_class": "bracket",
        "take_profit": {"limit_price": "%.2f" % float(order["take_profit_limit_price"])},
        "stop_loss": {"stop_price": "%.2f" % float(order["stop_loss_stop_price"])},
    }
    if client_order_id:
        body["client_order_id"] = client_order_id
    try:
        return alpaca("POST", "/v2/orders", body, cfg=cfg)
    except BotError as e:
        low = str(e).lower()
        if "client_order_id" in low or "already exists" in low or "duplicate" in low:
            raise DuplicateOrder(client_order_id or "?") from None
        if "time_in_force" in low or "bracket" in low:
            body["time_in_force"] = "day"
            return alpaca("POST", "/v2/orders", body, cfg=cfg)
        raise


def alpaca_wait(order_id, cfg, timeout=25):
    """Poll one order until it is filled, dead, or the timeout passes."""
    deadline = time.time() + timeout
    last = {}
    while True:
        last = alpaca("GET", "/v2/orders/" + order_id, cfg=cfg)
        if last.get("status") in ("filled", "canceled", "expired", "rejected"):
            return last
        if time.time() >= deadline:
            return last
        time.sleep(1.5)


def alpaca_close(symbol, cfg, qty=None):
    """Cancel the bracket's legs and close the position. Returns the closing order."""
    try:
        for o in alpaca("GET", "/v2/orders?status=open&symbols=%s&limit=100" % symbol, cfg=cfg):
            try:
                alpaca("DELETE", "/v2/orders/" + o["id"], cfg=cfg)
            except BotError:
                pass
    except BotError:
        pass
    path = "/v2/positions/" + symbol + ("?qty=%s" % qty if qty else "")
    return alpaca("DELETE", path, cfg=cfg)


def live_execute(order, cfg, confirm_live, yes):
    if not (confirm_live and yes):
        raise BotError("live execution needs BOTH --confirm-live and --yes. Refusing.")
    if not cfg.get("paper", True):
        print("WARNING: config paper=false; this is the LIVE Alpaca endpoint.")
    sent = alpaca_submit_bracket(order, cfg)
    filled = alpaca_wait(sent["id"], cfg)
    print("\nORDER SENT (%s): id=%s status=%s filled=%s @ %s"
          % ("paper endpoint" if cfg.get("paper", True) else "LIVE endpoint",
             sent.get("id"), filled.get("status"), filled.get("filled_qty"),
             filled.get("filled_avg_price")))
    return filled


# --------------------------------------------------------------------------- the pipeline

def plan_manual(symbol, entry, stop, target, now_et):
    args = ["plan", "--symbol", symbol, "--entry", "%.4f" % entry,
            "--stop", "price:%.4f" % stop, "--target", "price:%.4f" % target, "--write"]
    if now_et:
        args += ["--now", now_text(now_et)]
    run_skill("exit", args)


def pipeline(symbol, a, cfg, now_et=None):
    """entry -> exit -> (timemachine) -> budget -> risk -> broker. Returns the order or None."""
    symbol = symbol.upper()
    pin = ["--now", now_text(now_et)] if now_et else []

    if getattr(a, "news", False):
        print("\n--- trader-news %s ---" % symbol)
        run_skill("news", ["--tickers", symbol, "--no-sec"] + pin, allow_fail=True)

    if getattr(a, "entry", None) is not None and getattr(a, "stop", None) is not None \
            and getattr(a, "target", None) is not None:
        print("\n--- trader-exit (manual plan) ---")
        plan_manual(symbol, a.entry, a.stop, a.target, now_et)
    elif getattr(a, "auto", False):
        print("\n--- trader-entry %s ---" % symbol)
        code, out, err = run_skill("entry", ["check", symbol, "--write"] + pin, allow_fail=True)
        ent = read_json("trader/entry.json", {}) or {}
        if code != 0 or ent.get("status") != "triggered":
            print("No entry trigger for %s (%s)." % (symbol, ent.get("status") or "no data"))
            return None
        print("\n--- trader-exit ---")
        run_skill("exit", ["plan", "--stop", "or-mid", "--target", "2R", "--write"] + pin)
    else:
        if not path("trader/plan.json").exists():
            raise BotError("no trader/plan.json: pass --auto, or --entry/--stop/--target, "
                           "or run trader-exit first")

    if getattr(a, "timemachine", False):
        print("\n--- trader-timemachine ---")
        run_skill("timemachine", ["run", "--write"] + pin, allow_fail=True)

    # A fresh price is what sizing and the risk check need.
    quote(symbol, now_et=now_et)

    print("\n--- trader-budget ---")
    run_skill("budget", ["--write"] + pin)

    orders = (read_json("trader/orders.json", {}) or {}).get("orders", [])
    if not orders:
        print("\nSizing refused: no order was written (check the report above).")
        return None

    print("\n--- trader-risk ---")
    run_skill("risk", pin)

    risk = read_json("trader/state/risk.json", {}) or {}
    if int(risk.get("pass", 0)) < 1:
        print("\nRisk did not pass; no order will be placed.")
        return None

    print("\n--- trader-broker (ticket) ---")
    run_skill("broker", ["show"] + pin, allow_fail=True)

    return orders[0]


def prepare_order(symbol, cfg, now_et, with_news=False):
    """entry -> exit -> budget -> risk for one symbol. Returns (order, reason)."""
    pin = ["--now", now_text(now_et)] if now_et else []
    symbol = symbol.upper()

    if with_news:
        run_skill("news", ["--tickers", symbol, "--no-sec"] + pin, quiet=True, allow_fail=True)

    run_skill("entry", ["check", symbol, "--write"] + pin, quiet=True, allow_fail=True)
    ent = read_json("trader/entry.json", {}) or {}
    if ent.get("status") != "triggered" or str(ent.get("symbol", "")).upper() != symbol:
        return None, "no trigger (%s)" % (ent.get("status") or "no data")

    run_skill("exit", ["plan", "--stop", "or-mid", "--target", "2R", "--write"] + pin,
              quiet=True, allow_fail=True)
    plan = read_json("trader/plan.json", {}) or {}
    if str(plan.get("symbol", "")).upper() != symbol:
        return None, "trader-exit did not write a plan"

    quote(symbol, now_et=now_et)
    run_skill("budget", ["--write"] + pin, quiet=True, allow_fail=True)
    orders = (read_json("trader/orders.json", {}) or {}).get("orders", [])
    if not orders:
        return None, "sizing refused (see trader-budget)"

    run_skill("risk", pin, quiet=True, allow_fail=True)
    risk = read_json("trader/state/risk.json", {}) or {}
    if int(risk.get("pass", 0)) < 1:
        blocked = [r for r in risk.get("results", []) if r.get("verdict") == "BLOCK"]
        why = "; ".join(blocked[0].get("reasons", [])[:2]) if blocked else "no reason recorded"
        return None, "risk blocked: %s" % why
    return orders[0], "ready"


def ledger_open(sym, qty, entry, stop, target, flat_by, now_et, order_id=None, why=""):
    """Append a fill to the bot's own ledger (the risk and reporting mirror)."""
    risk = round((entry - stop) * qty, 2)
    state = load_paper()
    state["open"].append({
        "symbol": sym, "qty": qty, "entry": round(entry, 2), "stop": round(stop, 2),
        "target": round(target, 2), "risk": risk, "flat_by": flat_by,
        "date": now_et.date().isoformat(), "opened_at": now_et.strftime("%Y-%m-%d %H:%M"),
        "order_id": order_id, "why": why})
    save_paper(state)
    return state["open"][-1]


def open_one(symbol, cfg, now_et, dry_run=False, with_news=False):
    """Local paper fill. Returns (trade, reason)."""
    order, reason = prepare_order(symbol, cfg, now_et, with_news=with_news)
    if order is None:
        return None, reason
    if dry_run:
        print("DRY RUN: %s %s x%s entry %.2f stop %.2f target %.2f would be paper-filled."
              % (order["symbol"], order["side"], order["qty"], float(order["plan"]["entry"]),
                 float(order["stop_loss_stop_price"]), float(order["take_profit_limit_price"])))
        return order, "dry run"
    trade = paper_open(order, now_et.date().isoformat(), cfg, now_et)
    # The pack's three alerts: stop, target, flat-by.
    run_skill("alerts", ["add", "--from-plan", "--plan", "trader/plan.json",
                         "--config", "trader/config.json", "--date", now_et.date().isoformat()],
              quiet=True, allow_fail=True)
    return trade, "opened"


def alpaca_open_one(symbol, cfg, now_et, dry_run=False, with_news=False):
    """Send a real bracket to Alpaca (paper endpoint by default). Returns (trade, reason)."""
    order, reason = prepare_order(symbol, cfg, now_et, with_news=with_news)
    if order is None:
        return None, reason
    if dry_run:
        print("DRY RUN: Alpaca bracket %s buy x%s entry~%.2f stop %.2f target %.2f (%s)."
              % (order["symbol"], order["qty"], float(order["plan"]["entry"]),
                 float(order["stop_loss_stop_price"]), float(order["take_profit_limit_price"]),
                 cfg.get("bracket_tif", "gtc")))
        return order, "dry run"

    cid = "tb-%s-%s" % (now_et.date().strftime("%Y%m%d"), symbol.upper())
    try:
        sent = alpaca_submit_bracket(order, cfg, client_order_id=cid)
    except DuplicateOrder:
        print("  %s: already submitted today by the other runner; skipping." % symbol)
        return None, "duplicate: already placed today"
    filled = alpaca_wait(sent["id"], cfg)
    if filled.get("status") != "filled":
        try:
            alpaca("DELETE", "/v2/orders/" + sent["id"], cfg=cfg)
        except BotError:
            pass
        return None, "order %s %s, not filled" % (sent.get("id"), filled.get("status"))

    qty = int(float(filled.get("filled_qty") or order["qty"]))
    px = float(filled.get("filled_avg_price") or order["plan"]["entry"])
    stop = float(order["stop_loss_stop_price"])
    target = float(order["take_profit_limit_price"])
    flat_by = (order.get("plan") or {}).get("flat_by") or cfg.get("flat_by", "15:55")

    run_skill("broker", ["fill", "--symbol", order["symbol"], "--side", "buy",
                         "--qty", str(qty), "--price", "%.2f" % px,
                         "--date", now_et.date().isoformat(),
                         "--now", now_text(now_et)], quiet=True, allow_fail=True)
    trade = ledger_open(order["symbol"].upper(), qty, px, stop, target, flat_by,
                        now_et, order_id=sent["id"], why=order.get("why", ""))
    print("\nALPACA FILL: bought %d %s at %.2f (order %s). Stop %.2f, target %.2f, risk $%.2f, flat by %s."
          % (qty, trade["symbol"], px, sent["id"], stop, target, trade["risk"], flat_by))
    return trade, "opened"


# --------------------------------------------------------------------------- session tick

def local_tick(cfg, now_et, dry_run=False, max_candidates=8, with_news=False, verbose=True):
    state = load_paper()
    today = now_et.date().isoformat()
    print("\n=== %s ET | %s ===" % (now_et.strftime("%a %Y-%m-%d %H:%M"),
                                   "market open" if is_market_open(now_et) else "market closed"))

    # 1. Manage what is open. Always runs, even outside the entry window.
    close_t = market_close(now_et.date())
    flat_cut = (datetime.datetime.combine(now_et.date(), close_t)
                - datetime.timedelta(minutes=5)).time()
    tick_flat = min(parse_hhmm(cfg.get("flat_by", "15:55")), flat_cut)
    entry_cut = min(parse_hhmm(cfg.get("no_entries_after", "15:30")),
                    (datetime.datetime.combine(now_et.date(), close_t)
                     - datetime.timedelta(minutes=30)).time())
    force_flat = now_et.time() >= tick_flat
    manage_positions(cfg, now_et, force_flat=force_flat, quiet=not verbose)
    state = load_paper()

    if not is_market_day(now_et.date()):
        print("Not a trading day; nothing to do.")
        return
    if force_flat:
        print("Past flat-by (%s); no new entries." % tick_flat.strftime("%H:%M"))
        return

    # 2. Entries only inside the window and only if the ledger allows.
    before = parse_hhmm(cfg.get("no_entries_before", "09:45"))
    if not (before <= now_et.time() < entry_cut):
        print("Outside the entry window %s-%s; managing only."
              % (before.strftime("%H:%M"), entry_cut.strftime("%H:%M")))
        return

    ok, why = can_take_more(cfg, state, today)
    if not ok:
        print("No new entries: %s." % why)
        return

    syms = candidates(state, today, max_candidates)
    if not syms:
        print("No candidates left in trader/watchlist.json (run the scanner, or everything is traded).")
        return

    # Check them one at a time and stop at the first fill: one new position per
    # tick keeps a 5-minute schedule well inside its budget.
    print("Looking for an ORB trigger in: %s" % ", ".join(syms))
    for sym in syms:
        state = load_paper()
        ok, why = can_take_more(cfg, state, today)
        if not ok:
            print("Stopping: %s." % why)
            return
        if sym in {t["symbol"] for t in state["open"]}:
            continue
        trade, reason = open_one(sym, cfg, now_et, dry_run=dry_run, with_news=with_news)
        print("  %s: %s" % (sym, reason))
        if trade is not None:
            return
        if reason.startswith("risk blocked"):
            low = reason.lower()
            if any(k in low for k in ("window", "cash", "daily", "trades",
                                      "position", "margin", "size")):
                print("Account-wide block; stopping this tick.")
                return
    print("No breakout yet. Waiting.")


def alpaca_reconcile(state, cfg, now_et, quiet=False):
    """Mark ledger trades the broker already closed (stop, target, manual)."""
    try:
        live = {p["symbol"] for p in alpaca_positions(cfg)}
    except BotError:
        return False
    changed = False
    for t in list(state["open"]):
        if t["symbol"] in live:
            continue
        px, reason = None, "broker"
        try:
            hist = alpaca("GET", "/v2/orders?status=closed&symbols=%s&limit=50&direction=desc"
                          % t["symbol"], cfg=cfg)
            sells = [o for o in hist if o.get("side") == "sell" and o.get("status") == "filled"]
            if sells:
                px = float(sells[0].get("filled_avg_price") or 0) or None
                if px is not None:
                    if px <= float(t["stop"]) + 0.02:
                        reason = "stop-loss"
                    elif px >= float(t["target"]) - 0.02:
                        reason = "take-profit"
        except BotError:
            pass
        if px is None:
            px, reason = float(t["entry"]), "broker (no fill found)"
        pnl = round((px - float(t["entry"])) * int(t["qty"]), 2)
        t.update({"exit": round(px, 2), "exit_reason": reason, "pnl": pnl,
                  "closed_at": now_et.strftime("%Y-%m-%d %H:%M")})
        state["open"].remove(t)
        state["closed"].append(t)
        changed = True
        if not quiet:
            print("BROKER CLOSE: %s %d at %.2f (%s). P&L %+.2f."
                  % (t["symbol"], t["qty"], px, reason, pnl))
    if changed:
        save_paper(state)
    return changed


def _alpaca_flat(t, cfg, now_et, dry_run=False, quiet=False):
    """Cancel the bracket and close the position at the broker."""
    sym = t["symbol"]
    if dry_run:
        print("DRY RUN: would close %s at the broker." % sym)
        return False
    try:
        res = alpaca_close(sym, cfg)
    except BotError as e:
        print("  could not close %s: %s" % (sym, e))
        return False
    oid = res.get("id") if isinstance(res, dict) else None
    px = None
    if oid:
        filled = alpaca_wait(oid, cfg, timeout=20)
        px = float(filled.get("filled_avg_price") or 0) or None
    if px is None:
        px = quote(sym, now_et=now_et) or float(t.get("entry") or 0)
    state = load_paper()
    for row in list(state["open"]):
        if row["symbol"] != sym:
            continue
        pnl = round((px - float(row["entry"])) * int(row["qty"]), 2)
        row.update({"exit": round(px, 2), "exit_reason": "flat-by", "pnl": pnl,
                    "closed_at": now_et.strftime("%Y-%m-%d %H:%M")})
        state["open"].remove(row)
        state["closed"].append(row)
        save_paper(state)
        run_skill("broker", ["fill", "--symbol", sym, "--side", "sell",
                             "--qty", str(row["qty"]), "--price", "%.2f" % px,
                             "--date", now_et.date().isoformat(),
                             "--now", now_text(now_et)], quiet=quiet, allow_fail=True)
        print("FLAT BY CLOSE: sold %d %s at %.2f. P&L %+.2f." % (row["qty"], sym, px, pnl))
        return True
    print("FLAT BY: closed %s at the broker (no ledger row)." % sym)
    return True


def alpaca_tick(cfg, now_et, dry_run=False, max_candidates=8, with_news=False, verbose=True):
    acct, positions = alpaca_sync_portfolio(cfg)
    clock = alpaca_clock(cfg)
    state = alpaca_rebuild_state(cfg, now_et, positions)
    today = now_et.date().isoformat()
    equity = float(acct.get("equity") or 0)
    print("\n=== %s ET | %s | Alpaca %s | equity $%.2f | day trades %s ==="
          % (now_et.strftime("%a %Y-%m-%d %H:%M"),
             "market open" if clock.get("is_open") else "market closed",
             "PAPER" if cfg.get("paper", True) else "LIVE",
             equity, acct.get("daytrade_count")))

    if alpaca_reconcile(state, cfg, now_et, quiet=not verbose):
        state = load_paper()

    if not clock.get("is_open"):
        if positions:
            print("Market closed with %d position(s) open: %s. The bracket's %s stop/target "
                  "still protects them."
                  % (len(positions), ", ".join(p["symbol"] for p in positions),
                     str(cfg.get("bracket_tif", "gtc")).upper()))
        else:
            print("Market closed; nothing to do.")
        return

    # 1. Flat-by: close positions whose trade says so, plus any orphan.
    flat_by = cfg.get("flat_by", "15:55")
    live = {p["symbol"]: p for p in positions}
    for t in list(load_paper()["open"]):
        if t["symbol"] in live and now_et.time() >= parse_hhmm(t.get("flat_by") or flat_by):
            _alpaca_flat(t, cfg, now_et, dry_run=dry_run, quiet=not verbose)
    known = {t["symbol"] for t in load_paper()["open"]}
    for sym, p in live.items():
        if sym not in known and now_et.time() >= parse_hhmm(flat_by):
            _alpaca_flat({"symbol": sym, "qty": int(float(p.get("qty") or 0)),
                          "entry": float(p.get("avg_entry_price") or 0),
                          "stop": 0, "target": 0}, cfg, now_et,
                         dry_run=dry_run, quiet=not verbose)

    close_t = market_close(now_et.date())
    tick_flat = min(parse_hhmm(flat_by),
                    (datetime.datetime.combine(now_et.date(), close_t)
                     - datetime.timedelta(minutes=5)).time())
    entry_cut = min(parse_hhmm(cfg.get("no_entries_after", "15:30")),
                    (datetime.datetime.combine(now_et.date(), close_t)
                     - datetime.timedelta(minutes=30)).time())
    if now_et.time() >= tick_flat:
        print("Past flat-by (%s); no new entries." % tick_flat.strftime("%H:%M"))
        return
    before = parse_hhmm(cfg.get("no_entries_before", "09:45"))
    if not (before <= now_et.time() < entry_cut):
        print("Outside the entry window %s-%s; managing only."
              % (before.strftime("%H:%M"), entry_cut.strftime("%H:%M")))
        return

    # 2. PDT guard: Alpaca enforces it on margin accounts under $25k.
    dt_count = int(acct.get("daytrade_count") or 0)
    if equity < 25000 and dt_count >= 3:
        print("PDT guard: %d day trades in the last 5 days on a $%.0f account; a 4th "
              "would restrict it. No new entries." % (dt_count, equity))
        return

    ok, why = can_take_more(cfg, load_paper(), today)
    if not ok:
        print("No new entries: %s." % why)
        return

    syms = candidates(load_paper(), today, max_candidates)
    if not syms:
        print("No candidates left in trader/watchlist.json.")
        return

    print("Looking for an ORB trigger in: %s" % ", ".join(syms))
    for sym in syms:
        state = load_paper()
        ok, why = can_take_more(cfg, state, today)
        if not ok:
            print("Stopping: %s." % why)
            return
        if sym in {t["symbol"] for t in state["open"]}:
            continue
        trade, reason = alpaca_open_one(sym, cfg, now_et, dry_run=dry_run,
                                        with_news=with_news)
        print("  %s: %s" % (sym, reason))
        if trade is not None:
            return
        if reason.startswith("risk blocked"):
            low = reason.lower()
            if any(k in low for k in ("window", "cash", "daily", "trades",
                                      "position", "margin", "size")):
                print("Account-wide block; stopping this tick.")
                return
    print("No breakout yet. Waiting.")


def tick(cfg, now_et, dry_run=False, max_candidates=8, with_news=False, verbose=True,
         engine=None):
    eng = (engine or cfg.get("engine") or "local").lower()
    if eng == "alpaca":
        if not cfg.get("paper", True) and not os.environ.get("TRADER_BOT_ALLOW_LIVE"):
            raise BotError("engine alpaca with paper=false is the LIVE endpoint. "
                           "Set TRADER_BOT_ALLOW_LIVE=1 only if you truly mean real money.")
        return alpaca_tick(cfg, now_et, dry_run=dry_run, max_candidates=max_candidates,
                           with_news=with_news, verbose=verbose)
    return local_tick(cfg, now_et, dry_run=dry_run, max_candidates=max_candidates,
                      with_news=with_news, verbose=verbose)


# --------------------------------------------------------------------------- commands

def cmd_setup(a):
    cfg = setup_workspace({
        "budget": a.budget,
        "max_loss_per_trade_usd": a.max_loss,
        "paper": not a.live,
    }, force=a.force)
    print("Workspace ready in %s" % WORKDIR)
    print("  trader/config.json      budget $%s, max loss $%s/trade, paper=%s"
          % (cfg["budget"], cfg["max_loss_per_trade_usd"], cfg["paper"]))
    print("  trader/portfolio.json   starting cash $%s" % cfg["budget"])
    print("  trader/state/           paper.json, broker.json, risk.json")
    print("\nNext: python trader_bot.py scan   then   python trader_bot.py session --once")
    return 0


def cmd_scan(a):
    setup_workspace()
    if a.symbols:
        run_skill("scanner", ["daily", "--symbols", a.symbols])
    else:
        # A fresh machine (or a GitHub runner) has no symbol list yet, and the
        # daily scan refuses to guess one.
        if not path("trader/universe.txt").exists():
            print("No symbol universe yet; building it from Nasdaq Trader first.")
            ucode, _o, uerr = run_skill("scanner", ["universe"], quiet=True, allow_fail=True)
            if ucode != 0 or not path("trader/universe.txt").exists():
                raise BotError("could not build trader/universe.txt (exit %d)%s"
                               % (ucode, ": " + uerr.strip() if uerr.strip() else ""))
        args = [a.mode]
        if a.limit:
            args += ["--limit", a.limit]
        if a.mode == "orb":
            args += ["--watchlist", "trader/watchlist.json"]
        # The scanner exits 1 on "no setups", which is a quiet day rather than a
        # fault. Only a watchlist it never wrote counts as a real failure.
        out = path("trader/watchlist.json")
        start = time.time()
        code, _o, _e = run_skill("scanner", args, allow_fail=True)
        if code != 0 and not (out.exists() and out.stat().st_mtime >= start):
            raise BotError("scanner failed (exit %d)" % code)
    return 0


def cmd_trade(a):
    cfg = setup_workspace()
    now_et = parse_et(a.now) if a.now else None
    order = pipeline(a.symbol, a, cfg, now_et)
    if order is None:
        return 1
    if a.live:
        live_execute(order, cfg, a.confirm_live, a.yes)
        return 0
    if a.dry_run:
        print("\nDRY RUN: paper order not filled.")
        return 0
    eff_now = now_et or real_now_et()
    paper_open(order, eff_now.date().isoformat(), cfg, eff_now)
    return 0


def cmd_session(a):
    cfg = setup_workspace()
    if a.once:
        now_et = parse_et(a.now) if a.now else real_now_et()
        tick(cfg, now_et, dry_run=a.dry_run, max_candidates=a.max_candidates,
             with_news=a.news, engine=a.engine)
        return 0
    print("Paper session running every %ds until %s (Ctrl+C to stop)." % (a.interval, a.until))
    eng = (a.engine or cfg.get("engine") or "local").lower()
    if eng == "alpaca":
        try:
            clock = alpaca_clock(cfg)
            nxt = _parse_utc(clock.get("next_open"))
            if not clock.get("is_open") and nxt and to_eastern(nxt).date() > real_now_et().date():
                print("Market closed until %s; nothing to do today." % clock.get("next_open"))
                return 0
        except BotError as e:
            print("Clock check skipped: %s" % e)
    started = time.time()
    while True:
        now_et = parse_et(a.now) if a.now else real_now_et()
        tick(cfg, now_et, dry_run=a.dry_run, max_candidates=a.max_candidates,
             with_news=a.news, engine=a.engine)
        if now_et.time() >= parse_hhmm(a.until):
            print("\nFlat-by reached; forcing anything still open flat.")
            tick(cfg, now_et, dry_run=a.dry_run, max_candidates=0, engine=a.engine)
            break
        if a.max_hours and time.time() - started >= float(a.max_hours) * 3600:
            print("\nMax runtime %sh reached; handing off to the next job." % a.max_hours)
            break
        time.sleep(a.interval)
    return 0


def cmd_status(a):
    setup_workspace()
    cfg = load_config()
    if getattr(a, "engine", None):
        cfg["engine"] = a.engine
    pf = read_json("trader/portfolio.json", {}) or {}
    state = load_paper()
    now_et = parse_et(a.now) if a.now else real_now_et()
    print("Account: %s | cash $%s | paper=%s"
          % ("PAPER" if cfg.get("paper", True) else "LIVE", pf.get("cash"), cfg.get("paper", True)))
    if (cfg.get("engine") or "local") == "alpaca":
        try:
            acct = alpaca_account(cfg)
            print("Alpaca: equity $%s | cash $%s | day trades %s | PDT %s"
                  % (acct.get("equity"), acct.get("cash"), acct.get("daytrade_count"),
                     acct.get("pattern_day_trader")))
        except BotError as e:
            print("Alpaca: %s" % e)
    print("Open paper trades:")
    if not state["open"]:
        print("  none")
    for t in state["open"]:
        price = quote(t["symbol"], now_et=now_et)
        unreal = "?" if price is None else "%+.2f" % ((price - t["entry"]) * t["qty"])
        print("  %s %d @ %.2f | stop %.2f | target %.2f | now %s | unrealized %s"
              % (t["symbol"], t["qty"], t["entry"], t["stop"], t["target"],
                 "?" if price is None else "%.2f" % price, unreal))
    realized = round(sum(t.get("pnl", 0) for t in state["closed"]), 2)
    print("\nClosed paper trades: %d | realized P&L %+.2f" % (len(state["closed"]), realized))
    for t in state["closed"][-10:]:
        print("  %s %d %.2f -> %.2f (%s) %+.2f"
              % (t["symbol"], t["qty"], t["entry"], t["exit"], t["exit_reason"], t["pnl"]))
    print("\nToday: %d trades, $%.2f at risk (caps: %s trades, $%s)"
          % (len(today_trades(state, now_et.date().isoformat())),
             risk_used(state, now_et.date().isoformat()),
             cfg.get("max_trades_per_day"), cfg.get("max_daily_loss_usd")))
    return 0


def cmd_doctor(a):
    """Check Alpaca keys, account, clock, positions. Places nothing."""
    cfg = setup_workspace()
    print("Config engine: %s | endpoint: %s%s"
          % (cfg.get("engine", "local"), alpaca_base(cfg),
             " (paper)" if cfg.get("paper", True) else " (LIVE)"))
    acct = alpaca_account(cfg)
    print("Account %s | %s | %s"
          % (acct.get("account_number"), acct.get("account_type"), acct.get("status")))
    print("Equity $%s | cash $%s | buying power $%s"
          % (acct.get("equity"), acct.get("cash"), acct.get("buying_power")))
    print("Day trades (5d): %s | pattern day trader: %s"
          % (acct.get("daytrade_count"), acct.get("pattern_day_trader")))
    try:
        clock = alpaca_clock(cfg)
        print("Market: %s | next open %s | next close %s"
              % ("OPEN" if clock.get("is_open") else "closed",
                 clock.get("next_open"), clock.get("next_close")))
    except BotError as e:
        print("Clock: %s" % e)
    positions = alpaca_positions(cfg)
    print("Positions: %d" % len(positions))
    for p in positions:
        print("  %-6s %8s @ %-10s P&L %s"
              % (p.get("symbol"), p.get("qty"), p.get("avg_entry_price"),
                 p.get("unrealized_pl")))
    orders = alpaca_open_orders(cfg)
    print("Open orders: %d" % len(orders))
    for o in orders[:20]:
        print("  %-6s %-4s %8s %-12s %s"
              % (o.get("symbol"), o.get("side"), o.get("qty"), o.get("type"),
                 o.get("status")))
    budget = float(cfg.get("budget") or 0)
    equity = float(acct.get("equity") or 0)
    print("Rule sleeve: $%.2f (config budget) | bracket TIF: %s"
          % (budget, cfg.get("bracket_tif", "gtc")))
    if budget and equity < budget:
        print("  NOTE: account equity is below the budget; sizing will use the account.")
    if equity < 25000:
        print("  PDT: a 4th day trade in 5 business days would restrict this margin account.")
    print("\nNothing was ordered.")
    return 0


def cmd_demo(a):
    """One full trade on real recent data, paper only, so you can see it work."""
    cfg = setup_workspace()
    sym = a.symbol.upper()
    now_et = parse_et(a.now) if a.now else real_now_et()
    price = quote(sym, now_et=now_et)
    if price is None:
        raise BotError("could not get a quote for %s; check your network or try another symbol" % sym)
    entry = round(price, 2)
    stop = round(entry * (1 - a.stop_pct / 100.0), 2)
    target = round(entry + (entry - stop) * a.r_multiple, 2)
    print("DEMO plan for %s from the last quote %.2f: entry %.2f, stop %.2f (-%.1f%%), "
          "target %.2f (%.1fR)." % (sym, price, entry, stop, a.stop_pct, target, a.r_multiple))
    ns = argparse.Namespace(news=False, timemachine=a.timemachine, auto=False,
                            entry=entry, stop=stop, target=target)
    order = pipeline(sym, ns, cfg, now_et)
    if order is None:
        return 1
    if a.dry_run:
        print("\nDRY RUN: paper order not filled.")
        return 0
    paper_open(order, now_et.date().isoformat(), cfg, now_et)
    print("\nDemo trade is open in the paper ledger. Run: python trader_bot.py status")
    return 0


def cmd_reset(a):
    if not a.yes:
        raise BotError("this deletes trader/state/paper.json, broker.json, risk.json and "
                       "trader/portfolio.json; pass --yes")
    for rel in ("trader/state/paper.json", "trader/state/broker.json", "trader/state/risk.json",
                "trader/portfolio.json"):
        p = path(rel)
        if p.exists():
            p.unlink()
    setup_workspace()
    print("Paper state reset. Config kept.")
    return 0


# --------------------------------------------------------------------------- CLI

def build_parser():
    ap = argparse.ArgumentParser(
        description="Orchestrate the Day Trader skills and paper-trade brackets with SL/TP.")
    ap.add_argument("--workdir", default=None, help="where trader/ lives (default: current folder)")
    ap.add_argument("--skills-dir", default=None, help="where the trader-* skills are installed")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("setup", help="create trader/ config and portfolio")
    p.add_argument("--budget", type=float, default=5000)
    p.add_argument("--max-loss", type=float, default=50, dest="max_loss")
    p.add_argument("--live", action="store_true", help="write paper=false (you can change it back)")
    p.add_argument("--force", action="store_true", help="overwrite an existing config")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("scan", help="run trader-scanner")
    p.add_argument("--symbols", help="comma-separated, like AAPL,MSFT")
    p.add_argument("--mode", choices=["daily", "orb"], default="daily")
    p.add_argument("--limit", type=int, help="daily: scan only the first N symbols")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("session", help="the paper session: watchlist -> ORB -> size -> risk -> fill -> manage")
    p.add_argument("--once", action="store_true", help="one tick (for a scheduler)")
    p.add_argument("--interval", type=int, default=300)
    p.add_argument("--until", default="15:55")
    p.add_argument("--max-hours", type=float, default=0, dest="max_hours",
                   help="stop looping after this many hours (0 = never); GitHub caps a job at 6h")
    p.add_argument("--max-candidates", type=int, default=8, dest="max_candidates")
    p.add_argument("--news", action="store_true", help="check headlines for a symbol before entering")
    p.add_argument("--engine", choices=["local", "alpaca"], default=None,
                   help="local paper simulation (default) or real Alpaca paper orders")
    p.add_argument("--now", help='pin New York time, e.g. "2026-11-27 10:30"')
    p.add_argument("--dry-run", action="store_true", help="find and size but do not fill")
    p.set_defaults(func=cmd_session)

    p = sub.add_parser("trade", help="run the full chain for one symbol")
    p.add_argument("symbol")
    p.add_argument("--auto", action="store_true", help="use trader-entry to wait for the trigger")
    p.add_argument("--entry", type=float)
    p.add_argument("--stop", type=float)
    p.add_argument("--target", type=float)
    p.add_argument("--news", action="store_true", help="run trader-news first")
    p.add_argument("--timemachine", action="store_true", help="run the 10,000-replay check")
    p.add_argument("--now", help='pin New York time, like "2026-11-27 10:30"')
    p.add_argument("--live", action="store_true", help="send to Alpaca (needs --confirm-live --yes)")
    p.add_argument("--confirm-live", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="show the order but do not fill it")
    p.set_defaults(func=cmd_trade)

    p = sub.add_parser("status", help="portfolio, open/closed paper trades, today's caps")
    p.add_argument("--now")
    p.add_argument("--engine", choices=["local", "alpaca"], default=None)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("doctor", help="check Alpaca keys, account, clock and positions (places nothing)")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("demo", help="one full paper trade on real recent data")
    p.add_argument("--symbol", default="AAPL")
    p.add_argument("--stop-pct", type=float, default=2.0, dest="stop_pct")
    p.add_argument("--r-multiple", type=float, default=2.0, dest="r_multiple")
    p.add_argument("--timemachine", action="store_true")
    p.add_argument("--now")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("reset", help="delete paper state and start fresh")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_reset)
    return ap


def main(argv=None):
    global WORKDIR, SKILLS_DIR
    a = build_parser().parse_args(argv)
    if a.workdir:
        WORKDIR = Path(a.workdir).expanduser().resolve()
    if a.skills_dir:
        SKILLS_DIR = Path(a.skills_dir).expanduser().resolve()
    try:
        return a.func(a) or 0
    except BotError as e:
        print("trader_bot: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
