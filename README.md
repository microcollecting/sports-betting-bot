---
title: Sports Betting Bot
emoji: ⭐
colorFrom: blue
colorTo: green
sdk: static
pinned: false
short_description: Top 5 NBA & NHL Player Props (bet365 Default + CLV)
---

# Top 5 Bets of the Day — Player Prop System

Focused daily player-prop dashboard for **NBA** and **NHL** (NCAAB player props are excluded due to Ohio's college player prop ban), defaulting to **bet365 Ohio** with multi-book comparison (DraftKings, FanDuel, Caesars, BetMGM, Fanatics).

## Model & Qualification Rules
- **NBA**: Two-stage minutes + rate/usage model incorporating ESPN injury reports, vacated teammate minutes, and starter promotions.
- **NHL**: Poisson model for Shots on Goal (SOG) and Points incorporating ESPN injuries, MoneyPuck iCF/60 & power-play usage, and DailyFaceoff line/PP1 combinations.
- **Strict Qualification Gate**:
  - **≥ 5.0%** probability edge over sportsbook break-even (**≥ 4.0%** with a confirmed catalyst: starter promotion, PP1 promotion, or ≥ 30 vacated teammate minutes).
  - **≥ 6.0%** required for higher-variance markets (**NBA AST** and **NHL PTS**).
  - **Max juice -125**.
  - **Correlation caps**: at most 1 prop per player and 2 per game.
  - **Ranking**: Expected Value (EV%) × 1.25 for catalyst-backed plays; surfaces only the top 3–5 bets (or fewer if fewer qualify).
- **Flat Staking**: 1 Unit = **1.5% of bankroll**.
- **CLV & Auto-Graded Track Record**: Logs every surfaced bet, captures pre-tip/puck-drop closing lines, grades completed games from ESPN / NHL boxscores, and exports real `.xlsx` workbooks.

## GitHub Actions
The Top 5 pipeline runs on GitHub Actions and pushes the static Space at [therealeg/sports-betting-bot](https://huggingface.co/spaces/therealeg/sports-betting-bot). Times below are America/New_York; cron is UTC, and a guard step skips runs that do not match the ET window so EST and EDT stay correct.

| Workflow | File | Cron (UTC) | ET equivalent |
| --- | --- | --- | --- |
| Daily grading | `.github/workflows/daily-grade.yml` | `17,41 8,9,10 * * *` | 4:00–6:59 AM ET window |
| Refresh picks | `.github/workflows/refresh.yml` | `2,7,17,22,32,37,47,52 * * * *` | About every 15 minutes from 7:00 AM to midnight ET |

Each refresh run grades if needed, rebuilds today's Top 5, then captures closing lines without grading a second time. Hugging Face is updated and state is committed back to this repo only when JSON outputs change (timestamps ignored) or ledger/game-log/notification state changes. Refresh and grading jobs share the `sbb-pipeline` concurrency group with `cancel-in-progress: false`, so overlapping pipeline runs queue. GitHub scheduled events are often delayed or dropped, so a successful refresh waits 15 minutes and then dispatches **Refresh picks** again while the ET window is open, unless a newer refresh already started. Daily grading also dispatches **Refresh picks** after 7:00 AM ET so the daytime chain can start.

Manual runs: GitHub → Actions → choose **Daily grading** or **Refresh picks** → **Run workflow**. Manual runs skip the ET hour guard. A push to `main` that changes code also starts **Refresh picks**.

Required secret: `HF_TOKEN` (Hugging Face write token). Optional repo variable: `NTFY_TOPIC` (defaults to `sbb-erik-c67f0b0c503d`). Subscribe to that topic in the ntfy app for new-pick alerts.

Local equivalent:
```bash
python3 pipeline.py --mode grade --push
python3 pipeline.py --mode refresh --push
```

## Box Refresh Commands
```bash
# Daily 4:00 AM ET or refresh (grades previous day's props, updates CLV/track record, refreshes today's Top 5, pushes to Space)
python3 sync_data.py --push

# Capture pre-game closing lines for CLV (safe to run every 15-30 min during game windows)
python3 props_engine.py --capture-close --push
```

## Price freshness
- Each card shows the feed's line update time, or the fetch time when the feed has none, and the minimum acceptable odds.
- Each refresh marks pregame pending picks **pulled/moved** if their line vanished or the price is worse than the minimum. These entries are not graded and are excluded from the track record. Picks whose games have started remain for grading.
- Single-sided bet365 prices more than 6 percentage points from the other books' no-vig consensus are marked **Soft line, may move fast**.

## Live browser pricing
- `data/live_model.json` contains the compressed precomputed model for every modeled player and market.
- The browser fetches current Action Network prices on load, when **Refresh prices** is pressed, and every two minutes while visible.
- Browser repricing does not change the box-side track record or CLV log.
- Parity check: `python3 check_live_parity.py data/live_model.json feed_nba.json feed_nhl.json`.
