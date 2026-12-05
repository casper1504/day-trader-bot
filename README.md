# Day Trader Bot (v1)

Python orchestrator that chains the `day-trader-skill` CLI tools end-to-end to scan setups, filter breaking news, time entries, plan stops/targets, run 10,000-replay Time Machine simulations, rank candidates, and prepare a risk-checked **paper** order ticket.

> **Safety:** Never places live or paper orders automatically. Stops at a risk-checked ticket (`trader-risk` + `trader-broker`) requiring your explicit approval.

## Quick Start

```bash
# Run once (auto-selects intraday ORB scan after 9:50 AM ET, or daily scan otherwise)
python3 /home/antigravity/day-trader-bot/bot.py

# Scan a specific watchlist of tickers
python3 /home/antigravity/day-trader-bot/bot.py --symbols NVDA,AAPL,MSFT,AMD,TSLA,META,AMZN,GOOGL

# Watch continuously every 5 minutes until a triggered PASS setup is found
python3 /home/antigravity/day-trader-bot/bot.py --watch --interval 300 --set-alerts

# Output structured JSON
python3 /home/antigravity/day-trader-bot/bot.py --symbols NVDA,AMD,TSLA --json
```

## Configuration

Edit `trader/config.json` to adjust your account rules (`budget`, `max_loss_per_trade_usd`, `max_daily_loss_usd`, `flat_by`, `paper`, etc.).

## Pipeline Stages

1. **Market Clock** (`trader-alerts/alerts.py clock`)
2. **Chart Scanner** (`trader-scanner/scan.py orb` or `daily`)
3. **News & Red-Flag Filter** (`trader-news/news.py`)
4. **Entry Timer** (`trader-entry/entry.py check`)
5. **Exit Planner** (`trader-exit/exit.py plan`)
6. **Time Machine Simulation** (`trader-timemachine/timemachine.py run`)
7. **Ranking → Sizing → Risk Check → Paper Ticket** (`trader-budget`, `trader-risk`, `trader-broker`, `trader-alerts`)
