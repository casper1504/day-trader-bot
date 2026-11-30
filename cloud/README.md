# Running the bot on GitHub Actions

Your laptop moves, so the bot runs on GitHub's runners instead. The trade-off is
fixed and unavoidable:

- **Exits are exact.** The bracket (entry + stop + target) is a GTC order living
  on Alpaca's servers. It fires whether or not anything is running.
- **Entries can be late.** GitHub's scheduler is best-effort; a run can start
  5–15 minutes after its cron time. The bot still enters, just further above the
  breakout level — and `trader-budget` shrinks the size or refuses on R:R when
  the entry is too far from the stop. Lateness costs size, not safety.

## One-time setup

1. **Push this folder to a GitHub repo.** Keep `trader-bot/` at the repo root,
   or edit `cloud/config.json`'s consumers if you nest it deeper.

2. **Make the repo public.** Public repos get unlimited Actions minutes. A
   private repo gives 2,000/month, and two 5-hour blocks a day need roughly
   10,000. The code is not secret; the keys live in repo secrets.

3. **Add the paper keys as secrets.** Repo → *Settings → Secrets and variables →
   Actions → New repository secret*:

   | Name | Value |
   |---|---|
   | `ALPACA_API_KEY` | your `PK...` paper key |
   | `ALPACA_SECRET_KEY` | its secret |

   Never commit them. `.env` is gitignored.

4. **Run the pre-market scan once by hand** so the first watchlist exists:
   *Actions → pre-market scan → Run workflow*. It takes 10–15 minutes and
   commits `cloud/watchlist.json`.

5. **Check the session job ran** on the next weekday. *Actions → paper session*.
   The log prints the Alpaca equity, day-trade count and market clock each tick.

## The two workflows

| File | When (UTC) | What |
|---|---|---|
| `scan.yml` | `37 11 * * 1-5` | full-universe scan, commits `cloud/watchlist.json` |
| `tick.yml` | `20 13` and `25 18 * * 1-5` | two blocks that together cover 09:30–16:00 ET |

Cron cannot see daylight saving, so the pair is chosen to cover the session in
both summer and winter. Block 1 idles harmlessly before the open in winter.

## What survives between runs

Only `cloud/watchlist.json`, committed by the scan. Everything else is rebuilt
from Alpaca on every tick by `alpaca_rebuild_state()`: open positions, today's
fills, the day-trade count and the risk already used. That is what keeps the
$5,000 sleeve and the 3-trade cap honest on a machine that starts empty.

## Two things that will bite you

**The 60-day disable.** GitHub turns off scheduled workflows after 60 days of
repo inactivity. The daily watchlist commit keeps the repo active, so this
should not fire — but if the session job stops running for no reason, check
*Actions* for a "scheduled workflows disabled" notice.

**A missed flat-by is survivable.** If both blocks fail to start, positions stay
open overnight with their GTC stop and target still live at Alpaca. The next
morning's first tick reconciles them: anything Alpaca closed is booked with its
fill price and reason.

## Cost

Public repo: free. Private repo: ~10,000 minutes/month against a 2,000-minute
allowance, so it will stop mid-month.