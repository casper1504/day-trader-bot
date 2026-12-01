# trader-bot

An orchestrator for the 11-skill **Day Trader** pack. It runs the skills in the
order the pack was designed for and turns a chart into a **bracket order with a
stop-loss and a take-profit**:

```
scanner -> news -> entry -> exit -> budget -> risk -> broker
```

Default mode is **paper**: the bot records fills in its own ledger, watches the
stop and the target against delayed quotes, and closes the trade when either
one is touched or when `flat_by` arrives. No broker, no API keys, nothing can
lose money.

Live orders are possible only through `trade --live --confirm-live --yes`, one
symbol at a time, with your Alpaca keys in environment variables. The pack's
own rule is that a human approves every order; `session` never places live
orders.

---

## Engines

| `engine` | What executes | Where the SL/TP lives | Works with the laptop off? |
|---|---|---|---|
| `local` (default) | the bot's own ledger | `trader/state/paper.json` | no |
| `alpaca` | Alpaca **paper** account | at Alpaca, as a GTC bracket | **yes** |

`--engine alpaca` sends a real bracket order to `paper-api.alpaca.markets`.
Fake money, real mechanics: the stop-loss and take-profit are Alpaca orders, so
they trigger whether or not this machine is awake. The bot still scans, sizes
and risk-checks; Alpaca executes and holds the exits.

### Alpaca paper setup

1. Create a paper account at https://app.alpaca.markets and copy its API key.
2. Copy `.env.example` to `.env` in this folder and fill in both values.
   (Or set `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` in the environment.)
3. Check it, without ordering anything:

```powershell
C:\Python315\python.exe trader-bot\trader_bot.py doctor
```

`doctor` prints the endpoint, equity, buying power, day-trade count, market
clock, positions and open orders. It places nothing.

4. One tick, dry run, then for real:

```powershell
C:\Python315\python.exe trader-bot\trader_bot.py session --once --engine alpaca --dry-run
C:\Python315\python.exe trader-bot\trader_bot.py session --once --engine alpaca
```

The bot keeps `trader/portfolio.json` in sync with the Alpaca account, capped at
your `budget` (so the $5,000 rules still apply even if the paper account is
funded with $100,000). Brackets use `bracket_tif` (`gtc` by default) so the
stop survives a missed flat-by.

**PDT:** a margin account under $25,000 gets restricted on the 4th day trade in
5 business days. The bot reads `daytrade_count` from Alpaca and refuses new
entries at 3. Keep `max_trades_per_day` at 3 or lower.

---

## Requirements

- Python 3.10+ (`C:\Python315\python.exe` on this machine).
- The skills installed in `%USERPROFILE%\.claude\skills\` (the 11 `trader-*`
  folders). Override with `--skills-dir`.
- Internet for Yahoo quotes and bars.

## First run

```powershell
cd <repo>

# 1. create trader/config.json + trader/portfolio.json
python trader_bot.py setup --budget 5000 --max-loss 50

# 2. build the watchlist (pre-market, full universe ~10 min)
python trader_bot.py scan

# 3. one paper tick (safe to run any time)
python trader_bot.py session --once

# 4. see the book
python trader_bot.py status
```

`session --once` is the unit a scheduler should call. It does one pass:

1. close any open paper trade whose stop, target, or `flat_by` has hit;
2. if inside `09:45-15:30`, take the top watchlist hits by dollar volume;
3. ask `trader-entry` which of them broke the opening range;
4. for each trigger, run `trader-exit` (or-mid stop, 2R target), size with
   `trader-budget`, gate with `trader-risk`, and paper-fill the bracket;
5. add the pack's three alerts (stop, target, flat-by).

## Commands

| Command | What it does |
|---|---|
| `setup [--budget N] [--max-loss N] [--force]` | Write `trader/config.json` and `trader/portfolio.json`. |
| `scan [--mode daily\|orb] [--limit N] [--symbols A,B]` | Run `trader-scanner`. `orb` reads the existing watchlist. |
| `session --once [--dry-run] [--max-candidates N] [--news] [--engine local\|alpaca]` | One paper tick. This is the scheduler entry point. |
| `session [--interval 300] [--until 15:55]` | Same, looping until flat-by. |
| `trade SYM --auto [--news] [--timemachine]` | Full chain for one symbol, paper fill. |
| `trade SYM --entry E --stop S --target T` | Full chain from a plan you specify. |
| `trade SYM --live --confirm-live --yes` | Send the bracket to Alpaca. Human-gated. |
| `status [--engine alpaca]` | Cash, open trades with live P&L, closed trades, today's caps. |
| `doctor` | Alpaca keys, account, clock, positions, open orders. Places nothing. |
| `demo [--symbol AAPL]` | One paper trade from the last quote, to see the chain work. |
| `reset --yes` | Delete paper ledger, broker log, risk verdicts, portfolio. Config kept. |

Every command accepts `--now "2026-11-27 10:30"` (New York time) to replay a
past session, and `--workdir` / `--skills-dir` to point elsewhere.

## Money rules (`trader/config.json`)

Pack defaults: budget $5,000, max loss $50 per trade, $150 daily loss cap,
3 trades/day, minimum 1:1 reward:risk, no entries before 09:45 or after 15:30,
flat by 15:55, whole shares, long only, no margin.

The bot enforces the trade and daily-loss caps itself, because `trader-risk`
counts only orders recorded as *placed* — paper fills are invisible to it.

Sizing is the pack's: quantity = the smallest of max-loss, position cap, max
order, and available cash. With $5,000 / $50 / 2% stops that is usually about
one open position at a time.

## Files

| Path | Meaning |
|---|---|
| `trader/config.json` | Your rules. |
| `trader/portfolio.json` | Cash and positions (updated by `ticket.py fill`). |
| `trader/watchlist.json` | Scanner hits (daily). |
| `trader/candidates.json` | The shortlist this tick checked. |
| `trader/entry.json` | Latest `trader-entry` result (must be `triggered`). |
| `trader/plan.json` | Entry, stop, target, flat_by from `trader-exit`. |
| `trader/orders.json` | Proposed bracket from `trader-budget`. |
| `trader/prices.json` | Fresh delayed quotes. |
| `trader/state/risk.json` | Risk verdicts (`pass`, `block`, per-order fingerprints). |
| `trader/state/broker.json` | Ticket decisions and fill log. |
| `trader/state/paper.json` | The bot's own open/closed paper ledger with SL/TP. |

## Scheduling

### On this machine (needs it to stay awake)

These are the **fallback**: if GitHub's scheduler is late or disabled, the
laptop does the same job against the same Alpaca account. Running both at once
is safe — each entry carries `client_order_id` = `tb-YYYYMMDD-SYMBOL`, and
Alpaca rejects a duplicate, so only one position is ever opened per signal.

Two automations are installed (New York time, weekdays):

| When | Automation | Command |
|---|---|---|
| 08:30 | `Trader bot: pre-market watchlist scan` | `... scan --mode daily` |
| every 5 min, 09:00-15:55 | `Trader bot: paper session tick` | `... session --once` |

The session tick no-ops outside market hours, before 09:45, after the entry
cutoff (15:30, or 12:30 on a 1:00 p.m. early close), and after flat-by. It
opens at most one new position per tick, so a 5-minute schedule stays well
inside its budget. Paper only.

To run it by hand instead, use the same command:

```powershell
python trader_bot.py --workdir . session --once
```

### On GitHub Actions (laptop closed, runners do the work)

See [`cloud/README.md`](cloud/README.md). Two workflows: a pre-market scan that
commits `cloud/watchlist.json`, and two session blocks that cover
09:30–16:00 ET. The bracket's stop and target live at Alpaca, so they hold even
when no runner is up; only the *entry* can be late.

## Honest limits

- Yahoo quotes are delayed and unofficial; a stop can be touched and missed
  between ticks. Paper fills at the stop/target price are optimistic.
- `session` is a series of snapshots, not a streaming feed. A 5-minute tick can
  miss a spike through the stop.
- `trader-risk` does not see paper fills, so the bot mirrors the caps. If you
  change `max_trades_per_day` in config, the bot picks it up; it does not read
  a different ledger.
- Long side only, whole shares, one symbol per trade.
- This is not financial advice.
