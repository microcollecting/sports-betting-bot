#!/usr/bin/env python3
"""
Fetch real 2026-27 historical boxscore data for NBA, NHL, and NCAAB
into research_data/ for walk-forward player-prop backtesting.
Uses only official/public free endpoints (ESPN API + NHL official API).
"""
import os, json, time, datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import pandas as pd

OUT_DIR = os.environ.get(
    "RESEARCH_DATA_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "research_data"),
)
os.makedirs(OUT_DIR, exist_ok=True)
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

SESSION = requests.Session()
SESSION.headers.update(H)

def get_json(url, timeout=12):
    for attempt in range(2):
        try:
            r = SESSION.get(url, timeout=timeout)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(0.3)
    return None

def parse_min(val):
    if not val or val in ("--", "DNP", ""):
        return 0.0
    s = str(val)
    if ":" in s:
        parts = s.split(":")
        try:
            return float(parts[0]) + float(parts[1]) / 60.0
        except Exception:
            return 0.0
    try:
        return float(s)
    except Exception:
        return 0.0

def parse_made_att(val):
    if not val or "-" not in str(val):
        return 0, 0
    a, b = str(val).split("-", 1)
    try:
        return int(a), int(b)
    except Exception:
        return 0, 0

# -------------------- 1. NBA (45 days: Nov 14 -> Dec 29, 2026) --------------------
def fetch_nba_day(date_str):
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_str}"
    sb = get_json(url)
    if not sb:
        return []
    event_ids = []
    for ev in sb.get("events", []):
        st = ev.get("status", {}).get("type", {}).get("completed", False)
        if st:
            event_ids.append((ev["id"], date_str))
    return event_ids

def fetch_nba_game(event_id, date_str):
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={event_id}"
    data = get_json(url)
    if not data:
        return []
    rows = []
    header = data.get("header", {})
    comps = header.get("competitions", [{}])[0]
    competitors = comps.get("competitors", [])
    team_scores = {}
    home_team = None
    for c in competitors:
        abbr = c.get("team", {}).get("abbreviation", "")
        sc = int(c.get("score", 0) or 0)
        team_scores[abbr] = sc
        if c.get("homeAway") == "home":
            home_team = abbr

    box = data.get("boxscore", {})
    players_groups = box.get("players", [])
    if len(players_groups) != 2:
        return []

    teams_in_game = [pg.get("team", {}).get("abbreviation", "") for pg in players_groups]
    for idx, pg in enumerate(players_groups):
        team = teams_in_game[idx]
        opp = teams_in_game[1 - idx]
        is_home = 1 if team == home_team else 0
        team_pts = team_scores.get(team, 0)
        opp_pts = team_scores.get(opp, 0)
        stats_blocks = pg.get("statistics", [])
        if not stats_blocks:
            continue
        sb0 = stats_blocks[0]
        labels = sb0.get("labels", [])
        lmap = {lbl: i for i, lbl in enumerate(labels)}
        for ath in sb0.get("athletes", []):
            a = ath.get("athlete", {})
            pid = str(a.get("id", ""))
            name = a.get("displayName", "")
            pos = a.get("position", {}).get("abbreviation", "")
            starter = 1 if ath.get("starter") else 0
            dnp = 1 if ath.get("didNotPlay") else 0
            reason = str(ath.get("reason", "") or "")
            st = ath.get("stats", [])
            if dnp or not st:
                rows.append({
                    "game_id": event_id, "date": date_str, "team": team, "opp": opp,
                    "is_home": is_home, "team_pts": team_pts, "opp_pts": opp_pts,
                    "player_id": pid, "player_name": name, "pos": pos,
                    "starter": starter, "dnp": 1, "dnp_reason": reason,
                    "min": 0.0, "pts": 0, "reb": 0, "ast": 0, "fgm": 0, "fga": 0,
                    "tpm": 0, "tpa": 0, "ftm": 0, "fta": 0, "stl": 0, "blk": 0, "tov": 0,
                })
                continue
            def g(col):
                i = lmap.get(col)
                return st[i] if i is not None and i < len(st) else ""
            fgm, fga = parse_made_att(g("FG"))
            tpm, tpa = parse_made_att(g("3PT"))
            ftm, fta = parse_made_att(g("FT"))
            def gi(col):
                try: return int(g(col))
                except: return 0
            rows.append({
                "game_id": event_id, "date": date_str, "team": team, "opp": opp,
                "is_home": is_home, "team_pts": team_pts, "opp_pts": opp_pts,
                "player_id": pid, "player_name": name, "pos": pos,
                "starter": starter, "dnp": 0, "dnp_reason": "",
                "min": parse_min(g("MIN")), "pts": gi("PTS"), "reb": gi("REB"), "ast": gi("AST"),
                "fgm": fgm, "fga": fga, "tpm": tpm, "tpa": tpa, "ftm": ftm, "fta": fta,
                "stl": gi("STL"), "blk": gi("BLK"), "tov": gi("TO"),
            })
    return rows

# -------------------- 2. NHL (45 days: Nov 14 -> Dec 29, 2026) --------------------
def fetch_nhl_day(date_iso):
    url = f"https://api-web.nhle.com/v1/score/{date_iso}"
    d = get_json(url)
    if not d:
        return []
    gids = []
    for g in d.get("games", []):
        if g.get("gameState") in ("OFF", "FINAL") and g.get("gameType") == 2:
            gids.append((g["id"], date_iso))
    return gids

def fetch_nhl_game(game_id, date_iso):
    url = f"https://api-web.nhle.com/v1/gamecenter/{game_id}/boxscore"
    d = get_json(url)
    if not d:
        return []
    rows = []
    away_abbr = d.get("awayTeam", {}).get("abbrev", "")
    home_abbr = d.get("homeTeam", {}).get("abbrev", "")
    away_score = d.get("awayTeam", {}).get("score", 0)
    home_score = d.get("homeTeam", {}).get("score", 0)
    pbg = d.get("playerByGameStats", {})
    for side, team, opp, is_home, t_sc, o_sc in [
        ("awayTeam", away_abbr, home_abbr, 0, away_score, home_score),
        ("homeTeam", home_abbr, away_abbr, 1, home_score, away_score),
    ]:
        side_data = pbg.get(side, {})
        for grp, pos_grp in [("forwards", "F"), ("defense", "D")]:
            for p in side_data.get(grp, []):
                rows.append({
                    "game_id": str(game_id), "date": date_iso, "team": team, "opp": opp,
                    "is_home": is_home, "team_goals": t_sc, "opp_goals": o_sc,
                    "player_id": str(p.get("playerId", "")),
                    "player_name": p.get("name", {}).get("default", ""),
                    "pos": p.get("position", pos_grp), "pos_grp": pos_grp,
                    "toi": parse_min(p.get("toi", "0:00")),
                    "sog": int(p.get("sog", 0) or 0),
                    "goals": int(p.get("goals", 0) or 0),
                    "assists": int(p.get("assists", 0) or 0),
                    "points": int(p.get("points", 0) or 0),
                    "pp_goals": int(p.get("powerPlayGoals", 0) or 0),
                    "shifts": int(p.get("shifts", 0) or 0),
                })
    return rows

# -------------------- 3. NCAAB (20 days: Dec 10 -> Dec 29, 2026, top D1 games) --------------------
def fetch_ncaab_day(date_str):
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={date_str}&limit=100"
    sb = get_json(url)
    if not sb:
        return []
    event_ids = []
    for ev in sb.get("events", []):
        st = ev.get("status", {}).get("type", {}).get("completed", False)
        if st:
            event_ids.append((ev["id"], date_str))
    return event_ids[:15]  # cap 15/day for speed (~200-250 games)

def fetch_ncaab_game(event_id, date_str):
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/summary?event={event_id}"
    data = get_json(url)
    if not data:
        return []
    rows = []
    header = data.get("header", {})
    comps = header.get("competitions", [{}])[0]
    competitors = comps.get("competitors", [])
    team_scores = {}
    home_team = None
    for c in competitors:
        tid = str(c.get("team", {}).get("id", ""))
        sc = int(c.get("score", 0) or 0)
        team_scores[tid] = sc
        if c.get("homeAway") == "home":
            home_team = tid
    box = data.get("boxscore", {})
    players_groups = box.get("players", [])
    if len(players_groups) != 2:
        return []
    tids = [str(pg.get("team", {}).get("id", "")) for pg in players_groups]
    tabbrs = [pg.get("team", {}).get("abbreviation", "") for pg in players_groups]
    for idx, pg in enumerate(players_groups):
        tid, team = tids[idx], tabbrs[idx]
        opp_tid, opp = tids[1 - idx], tabbrs[1 - idx]
        is_home = 1 if tid == home_team else 0
        stats_blocks = pg.get("statistics", [])
        if not stats_blocks:
            continue
        sb0 = stats_blocks[0]
        labels = sb0.get("labels", [])
        lmap = {lbl: i for i, lbl in enumerate(labels)}
        for ath in sb0.get("athletes", []):
            a = ath.get("athlete", {})
            pid = str(a.get("id", ""))
            name = a.get("displayName", "")
            starter = 1 if ath.get("starter") else 0
            dnp = 1 if ath.get("didNotPlay") else 0
            st = ath.get("stats", [])
            if dnp or not st:
                continue
            def g(col):
                i = lmap.get(col)
                return st[i] if i is not None and i < len(st) else ""
            fgm, fga = parse_made_att(g("FG"))
            def gi(col):
                try: return int(g(col))
                except: return 0
            rows.append({
                "game_id": event_id, "date": date_str, "team_id": tid, "team": team,
                "opp_id": opp_tid, "opp": opp, "is_home": is_home,
                "team_pts": team_scores.get(tid, 0), "opp_pts": team_scores.get(opp_tid, 0),
                "player_id": pid, "player_name": name, "starter": starter,
                "min": parse_min(g("MIN")), "pts": gi("PTS"), "reb": gi("REB"), "ast": gi("AST"),
                "fga": fga,
            })
    return rows

def main():
    t0 = time.time()
    end = datetime.date(2026, 12, 29)
    nba_dates = [(end - datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(45)]
    nhl_dates = [(end - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(45)]
    ncaab_dates = [(end - datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(25)]

    # Fetch NBA event lists
    nba_events = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(fetch_nba_day, nba_dates):
            nba_events.extend(res)
    print(f"NBA completed games found (45d): {len(nba_events)}")

    nba_rows = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        futs = [ex.submit(fetch_nba_game, eid, d) for eid, d in nba_events]
        for f in as_completed(futs):
            nba_rows.extend(f.result())
    df_nba = pd.DataFrame(nba_rows)
    df_nba.to_csv(f"{OUT_DIR}/nba_gamelogs_2026.csv", index=False)
    print(f"Saved NBA: {len(df_nba)} rows, {df_nba['game_id'].nunique()} games, {df_nba['player_id'].nunique()} players ({time.time()-t0:.1f}s)")

    # Fetch NHL event lists
    t1 = time.time()
    nhl_events = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(fetch_nhl_day, nhl_dates):
            nhl_events.extend(res)
    print(f"NHL completed games found (45d): {len(nhl_events)}")

    nhl_rows = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        futs = [ex.submit(fetch_nhl_game, gid, d) for gid, d in nhl_events]
        for f in as_completed(futs):
            nhl_rows.extend(f.result())
    df_nhl = pd.DataFrame(nhl_rows)
    df_nhl.to_csv(f"{OUT_DIR}/nhl_gamelogs_2026.csv", index=False)
    print(f"Saved NHL: {len(df_nhl)} rows, {df_nhl['game_id'].nunique()} games, {df_nhl['player_id'].nunique()} players ({time.time()-t1:.1f}s)")

    # Fetch NCAAB event lists
    t2 = time.time()
    ncaab_events = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(fetch_ncaab_day, ncaab_dates):
            ncaab_events.extend(res)
    print(f"NCAAB completed games sampled (25d): {len(ncaab_events)}")

    ncaab_rows = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        futs = [ex.submit(fetch_ncaab_game, eid, d) for eid, d in ncaab_events]
        for f in as_completed(futs):
            ncaab_rows.extend(f.result())
    df_ncaab = pd.DataFrame(ncaab_rows)
    df_ncaab.to_csv(f"{OUT_DIR}/ncaab_gamelogs_2026.csv", index=False)
    print(f"Saved NCAAB: {len(df_ncaab)} rows, {df_ncaab['game_id'].nunique()} games, {df_ncaab['player_id'].nunique()} players ({time.time()-t2:.1f}s)")

if __name__ == "__main__":
    main()
