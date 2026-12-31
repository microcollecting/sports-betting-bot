#!/usr/bin/env python3
import os, time, datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
from fetch_data import fetch_nba_day, fetch_nba_game, fetch_nhl_day, fetch_nhl_game, OUT_DIR

t0 = time.time()
end = datetime.date(2026, 12, 29)
nba_dates = [(end - datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(70)]
nhl_dates = [(end - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(70)]

nba_events = []
with ThreadPoolExecutor(max_workers=14) as ex:
    for res in ex.map(fetch_nba_day, nba_dates):
        nba_events.extend(res)
nba_rows = []
with ThreadPoolExecutor(max_workers=18) as ex:
    for f in as_completed([ex.submit(fetch_nba_game, eid, d) for eid, d in nba_events]):
        nba_rows.extend(f.result())
df_nba = pd.DataFrame(nba_rows)
df_nba.to_csv(f"{OUT_DIR}/nba_gamelogs_2026.csv", index=False)
print(f"NBA 70d: {len(df_nba)} rows, {df_nba['game_id'].nunique()} games, dnp_rows={(df_nba['dnp']==1).sum()} ({time.time()-t0:.1f}s)")

t1 = time.time()
nhl_events = []
with ThreadPoolExecutor(max_workers=14) as ex:
    for res in ex.map(fetch_nhl_day, nhl_dates):
        nhl_events.extend(res)
nhl_rows = []
with ThreadPoolExecutor(max_workers=18) as ex:
    for f in as_completed([ex.submit(fetch_nhl_game, gid, d) for gid, d in nhl_events]):
        nhl_rows.extend(f.result())
df_nhl = pd.DataFrame(nhl_rows)
df_nhl.to_csv(f"{OUT_DIR}/nhl_gamelogs_2026.csv", index=False)
print(f"NHL 70d: {len(df_nhl)} rows, {df_nhl['game_id'].nunique()} games ({time.time()-t1:.1f}s)")
