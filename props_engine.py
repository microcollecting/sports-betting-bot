#!/usr/bin/env python3
"""
Top 5 Player Props Engine (NBA Two-Stage + NHL Poisson) with CLV Tracking & Auto-Grading.

Runs on the box (HF Space is sdk: static with no Python runtime) and writes:
  - data/top5_props.json   (today's Top 5 + multi-book candidates for browser book-switching)
  - data/clv_summary.json  (prop track record: W-L-P, units, ROI%, CLV stats, recent log)
  - history/prop_bet_log.csv (persistent backend ledger; never wiped by sync_data.py)

Usage:
  python3 props_engine.py                  # Refresh today's picks, grade past days, update JSONs
  python3 props_engine.py --capture-close  # Capture pre-tip/puck-drop closing lines for CLV (safe to run every 15-30m)
  python3 props_engine.py --grade          # Grade completed past prop bets from ESPN/NHL boxscores
  python3 props_engine.py --push           # Push data/top5_props.json & data/clv_summary.json to HF Space
"""
import argparse
import csv
import io
import json
import math
import os
import pathlib
import re
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
HISTORY_DIR = ROOT / "history"
LOG_CSV = HISTORY_DIR / "prop_bet_log.csv"
RESEARCH_DATA_DIR = pathlib.Path(os.environ.get("RESEARCH_DATA_DIR", str(ROOT / "research_data")))
ET = ZoneInfo("America/New_York")

BOOK_ID_TO_NAME = {
    1971: "bet365",
    2031: "DraftKings",
    2028: "FanDuel",
    2029: "Caesars",
    1665: "BetMGM",
    2096: "BetRivers",
    2400: "Fanatics",
}
AN_BOOK_IDS = "1971,2031,2028,2029,1665,2400"
AN_FEED_LIMIT = 5000  # limit=1000 silently truncated the NBA feed once it grew past 1000 props

# Qualification rules (exact spec)
MIN_EDGE_BASE = 0.05          # >= 5.0% prob edge over break-even
MIN_EDGE_CATALYST = 0.04      # >= 4.0% with confirmed catalyst
MIN_EDGE_HIGH_VAR = 0.06      # >= 6.0% for NBA AST & NHL PTS
MAX_JUICE = -125              # Reject odds worse than -125 (e.g. -130)
MAX_PER_PLAYER = 1
MAX_PER_GAME = 2
TOP_K = 5
CATALYST_EV_MULT = 1.25
UNIT_PCT_BANKROLL = 1.0       # 1u = 1.0% of bankroll (tiered stakes: 1.0% / 1.5% / 2.0%)

LOG_FIELDS = [
    "bet_id", "date", "sport", "player", "team", "opp", "matchup", "start_utc",
    "market", "side", "line", "book", "open_odds", "open_prob", "model_prob",
    "edge_prob", "ev_pct", "model_proj", "catalyst", "catalyst_text",
    "units", "close_line", "close_odds", "close_prob", "clv_prob_pp",
    "clv_cents", "close_captured_at_utc", "actual", "result", "net_units",
    "graded_at_utc", "logged_at_utc",
    "min_odds", "price_as_of_utc", "pulled_at_utc", "pulled_reason",
    "first_line", "first_odds", "close_source",
]
CONSENSUS_BOOKS = ("DraftKings", "FanDuel", "Caesars", "BetMGM")
STAR_USAGE_TIER = {("nba", "PTS"): 24.0, ("nba", "REB"): 9.0, ("nba", "AST"): 6.0}
# Walk-forward mean residual (actual − proj) on cached 2026 NBA logs, last 10 dates.
STAR_BIAS_LIFT = {("nba", "PTS"): 0.89, ("nba", "REB"): 0.18, ("nba", "AST"): 0.92}
PULLED_RESULT = "pulled/moved"


def http_get_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def http_get_json(url: str, timeout: int = 20):
    return json.loads(http_get_text(url, timeout=timeout))


def norm_name(name: str) -> str:
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii")
    s = s.lower().strip()
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b\.?", "", s)
    s = re.sub(r"[^a-z0-9 ]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def abbrev_key(name: str) -> str:
    n = norm_name(name)
    parts = n.split()
    if len(parts) >= 2:
        return f"{parts[0][0]} {parts[-1]}"
    return n


def norm_team_nba(abbr: str) -> str:
    m = {
        "GS": "GSW", "NO": "NOP", "NY": "NYK", "SA": "SAS", "UTAH": "UTA",
        "WSH": "WAS", "BRK": "BKN", "PHO": "PHX", "CHA": "CHA", "CHO": "CHA",
        "BKN": "BKN", "NOP": "NOP", "NYK": "NYK", "SAS": "SAS", "GSW": "GSW",
    }
    a = (abbr or "").upper().strip()
    return m.get(a, a)


def norm_team_nhl(abbr: str) -> str:
    m = {
        "LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL", "WAS": "WSH",
        "CLB": "CBJ", "MON": "MTL", "VEG": "VGK", "UTAH": "UTA",
    }
    a = (abbr or "").upper().strip()
    return m.get(a, a)


def american_to_decimal(odds: float) -> float:
    o = float(odds)
    if o > 0:
        return 1.0 + o / 100.0
    return 1.0 + 100.0 / abs(o)


def american_to_breakeven(odds: float) -> float:
    o = float(odds)
    if o > 0:
        return 100.0 / (o + 100.0)
    return abs(o) / (abs(o) + 100.0)


def calc_ev(model_prob: float, odds: float) -> float:
    dec = american_to_decimal(odds)
    return model_prob * dec - 1.0


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def poisson_sf(k_line: float, lam: float) -> float:
    if lam <= 0:
        return 0.0
    k = int(math.floor(k_line))
    cdf = 0.0
    term = math.exp(-lam)
    cdf += term
    for i in range(1, k + 1):
        term *= lam / i
        cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


def apply_star_bias_correction(pred_val: float, season_avg: float, sport: str, market: str) -> float:
    """Lift high-usage NBA projections that ridge/season features shrink toward the mean."""
    thresh = STAR_USAGE_TIER.get((sport, market))
    lift = STAR_BIAS_LIFT.get((sport, market))
    if thresh is None or lift is None:
        return pred_val
    if float(season_avg) >= thresh:
        return pred_val + lift
    return pred_val


def probability_to_american(p: float) -> int:
    p = min(0.98, max(0.02, float(p)))
    if p < 0.5:
        return int(round(100.0 * (1.0 - p) / p))
    return int(round(-100.0 * p / (1.0 - p)))


def ridge_fit_predict(X_tr: np.ndarray, y_tr: np.ndarray, X_te: np.ndarray, alpha: float = 80.0):
    mu = X_tr.mean(axis=0)
    sd = X_tr.std(axis=0)
    sd[sd < 1e-8] = 1.0
    Z_tr = (X_tr - mu) / sd
    Z_te = (X_te - mu) / sd
    n, p = Z_tr.shape
    Z_tr_b = np.column_stack([np.ones(n), Z_tr])
    Z_te_b = np.column_stack([np.ones(Z_te.shape[0]), Z_te])
    reg = np.eye(p + 1) * alpha
    reg[0, 0] = 0.0
    w = np.linalg.solve(Z_tr_b.T @ Z_tr_b + reg, Z_tr_b.T @ y_tr)
    pred_tr = Z_tr_b @ w
    resid_sd = float(np.std(y_tr - pred_tr))
    return Z_te_b @ w, resid_sd


def today_et_str() -> str:
    return datetime.now(ET).strftime("%Y-%m-%d")


def fmt_et_time(iso_utc: str) -> str:
    if not iso_utc:
        return ""
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(ET)
        return dt.strftime("%-I:%M %p ET")
    except Exception:
        return ""


def parse_utc(iso_utc: str):
    if not iso_utc:
        return None
    try:
        return datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def fmt_american(odds) -> str:
    n = int(round(float(odds)))
    return f"+{n}" if n > 0 else str(n)


def minimum_odds_for(p_win: float, req_edge: float):
    """Worst integer American odds at which the edge still meets the pick's gate."""
    p = float(p_win) - float(req_edge)
    if p <= 0.0:
        return None
    if p >= 1.0:
        return MAX_JUICE
    if p < 0.5:
        raw = 100.0 * (1.0 - p) / p
    else:
        raw = -100.0 * p / (1.0 - p)
    # Round toward better odds for the bettor so the displayed price still clears the gate.
    odds = int(math.ceil(raw - 1e-7))
    if -100 < odds < 100:
        odds = 100 if p >= 0.5 or odds == 0 else odds
    return max(odds, MAX_JUICE)


def game_started(start_utc: str, status: str = "", now=None) -> bool:
    now = now or datetime.now(timezone.utc)
    st = str(status or "").lower()
    if st and st not in ("scheduled", "pre", "pregame", "pre-game", "not_started", "unknown"):
        return True
    dt = parse_utc(start_utc) if start_utc else None
    if dt is not None and dt <= now:
        return True
    return False


# ==============================================================================
# LIVE DATA FETCHERS
# ==============================================================================
def fetch_an_props(league_id: int, sport: str) -> dict:
    """
    Fetch live player props from Action Network v2 endpoint.
    Returns dict with games_by_id, players_by_id, and grouped_props:
      key = (norm_player_name, market_code) -> {
        player_name, team, opp, matchup, start_utc, event_id, is_home,
        books: { book_name: { "over": {line, odds}, "under": {line, odds} } }
      }
    """
    url = (
        f"https://api.actionnetwork.com/web/v2/leagues/{league_id}"
        f"/projections/available?bookIds={AN_BOOK_IDS}&limit=5000"
    )
    data = http_get_json(url, timeout=25)
    fetched_at = datetime.now(timezone.utc).isoformat()
    truncated = len(data.get("playerProps", []) or []) >= AN_FEED_LIMIT
    if truncated:
        print(f"[WARN] Action Network {sport} feed returned the maximum {AN_FEED_LIMIT} props; response may be truncated")
    if not isinstance(data, dict) or not isinstance(data.get("playerProps", []), list):
        raise RuntimeError(f"Unexpected Action Network response for {sport}; keeping existing picks")
    if "playerProps" not in data:
        # An empty slate may omit props; refuse to treat an unexpected payload as pulled lines.
        raise RuntimeError(f"Action Network response for {sport} has no playerProps; keeping existing picks")
    norm_tm = norm_team_nba if sport == "nba" else norm_team_nhl

    games_by_id = {}
    for g in data.get("games", []):
        gid = g.get("id")
        teams_map = {t.get("id"): norm_tm(t.get("abbr", "")) for t in g.get("teams", [])}
        away_id = g.get("away_team_id")
        home_id = g.get("home_team_id")
        away_abbr = teams_map.get(away_id, "")
        home_abbr = teams_map.get(home_id, "")
        start_utc = g.get("start_time", "")
        # Filter to today's ET slate (or within next 28 hours)
        dt_utc = parse_utc(start_utc)
        game_date_et = dt_utc.astimezone(ET).strftime("%Y-%m-%d") if dt_utc else today_et_str()
        games_by_id[gid] = {
            "event_id": gid,
            "away_id": away_id,
            "home_id": home_id,
            "away": away_abbr,
            "home": home_abbr,
            "matchup": f"{away_abbr} @ {home_abbr}" if away_abbr and home_abbr else "",
            "start_utc": start_utc,
            "game_date_et": game_date_et,
            "status": g.get("status", ""),
            "lineups": g.get("lineups") or {},
        }

    players_by_id = {}
    for p in data.get("players", []):
        players_by_id[p.get("id")] = {
            "full_name": p.get("full_name") or p.get("abbr") or "",
            "team_id": p.get("team_id"),
            "pos": p.get("primary_position") or p.get("position") or "",
        }

    market_map_nba = {"Pts": "PTS", "Rebs": "REB", "Ast": "AST"}
    market_map_nhl = {"SOG": "SOG", "Pts": "PTS"}
    mmap = market_map_nba if sport == "nba" else market_map_nhl

    today_et = today_et_str()
    grouped = {}
    books_seen = set()

    for prop in data.get("playerProps", []):
        disp = prop.get("custom_pick_type_display_name", "")
        if disp not in mmap:
            continue
        mkt = mmap[disp]
        pid = prop.get("player_id")
        pinfo = players_by_id.get(pid, {})
        pname = pinfo.get("full_name") or prop.get("player_abbr") or ""
        if not pname:
            continue
        nname = norm_name(pname)
        tid = prop.get("team_id") or pinfo.get("team_id")

        for ln in prop.get("lines", []):
            if ln.get("is_alt_market") or ln.get("is_live"):
                continue
            line_status = str(ln.get("line_status") or "").strip().lower()
            if line_status in ("suspended", "closed", "inactive", "disabled", "removed", "cancelled", "canceled", "frozen", "locked", "unavailable"):
                continue
            bid = ln.get("book_id")
            bname = BOOK_ID_TO_NAME.get(bid)
            if not bname:
                continue
            ev_id = ln.get("event_id")
            ginfo = games_by_id.get(ev_id)
            if not ginfo:
                continue
            # Keep only today's ET games (or scheduled games for today)
            if ginfo["game_date_et"] != today_et:
                continue
            side = str(ln.get("side", "")).lower()
            if side not in ("over", "under"):
                continue
            val = ln.get("value")
            odds = ln.get("odds")
            if val is None or odds is None:
                continue
            try:
                val_f = float(val)
                odds_i = int(round(float(odds)))
            except Exception:
                continue

            is_home = (tid == ginfo["home_id"])
            team_abbr = ginfo["home"] if is_home else ginfo["away"]
            opp_abbr = ginfo["away"] if is_home else ginfo["home"]

            key = (nname, mkt)
            if key not in grouped:
                grouped[key] = {
                    "sport": sport,
                    "player": pname,
                    "norm_player": nname,
                    "pos": pinfo.get("pos", ""),
                    "team": team_abbr,
                    "opp": opp_abbr,
                    "is_home": 1 if is_home else 0,
                    "matchup": ginfo["matchup"],
                    "event_id": ev_id,
                    "start_utc": ginfo["start_utc"],
                    "game_date_et": ginfo["game_date_et"],
                    "market": mkt,
                    "books": {},
                }
            bdict = grouped[key]["books"].setdefault(bname, {})
            updated = ln.get("updated_at")
            updated_dt = None
            if updated:
                try:
                    updated_dt = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
                    if updated_dt.tzinfo is None:
                        updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    updated_dt = None
            quote = {
                "line": val_f,
                "odds": odds_i,
                "price_as_of_utc": updated_dt.astimezone(timezone.utc).isoformat() if updated_dt else fetched_at,
                "price_time_source": "feed" if updated_dt else "fetch",
            }
            bdict.setdefault("_quotes_" + side, []).append(quote)
            # If multiple lines exist for same book/side, keep the one closest to -110
            prev = bdict.get(side)
            if prev is None or abs(odds_i + 110) < abs(prev["odds"] + 110):
                bdict[side] = quote
            books_seen.add(bname)

    return {
        "games": games_by_id,
        "grouped": grouped,
        "books_seen": sorted(books_seen),
        "fetched_at_utc": fetched_at,
        "truncated": truncated,
    }


def fetch_espn_injuries(sport: str) -> dict:
    """
    Returns { norm_player_name: { status, weight, team, comment } }
    weight = 1.0 for Out / IR / Suspended, 0.75 for Doubtful, 0.0 otherwise.
    """
    path = "basketball/nba" if sport == "nba" else "hockey/nhl"
    url = f"https://site.api.espn.com/apis/site/v2/sports/{path}/injuries"
    out = {}
    try:
        data = http_get_json(url, timeout=15)
        for t in data.get("injuries", []):
            tname = t.get("displayName", "")
            for inj in t.get("injuries", []):
                st = str(inj.get("status", "")).strip()
                st_l = st.lower()
                if any(k in st_l for k in ("out", "inj", "ir", "susp")):
                    wt = 1.0
                elif "doubtful" in st_l:
                    wt = 0.75
                else:
                    wt = 0.0
                ath = inj.get("athlete") or {}
                pname = ath.get("displayName") or ath.get("fullName") or ""
                if pname:
                    key_nm = abbrev_key(pname) if sport == "nhl" else norm_name(pname)
                    out[key_nm] = {
                        "player": pname,
                        "status": st,
                        "weight": wt,
                        "team_name": tname,
                        "comment": str(inj.get("shortComment", ""))[:120],
                    }
    except Exception as e:
        print(f"[WARN] ESPN {sport} injuries fetch failed: {e}")
    return out


def fetch_moneypuck_skaters() -> dict:
    """
    Fetch MoneyPuck 2026 regular-season skaters CSV -> { norm_name: { icf60, pp_toi_pg, pp_share } }
    """
    out = {}
    for yr in (2026, 2025):
        try:
            url = f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{yr}/regular/skaters.csv"
            txt = http_get_text(url, timeout=25)
            df = pd.read_csv(io.StringIO(txt))
            all_df = df[df["situation"] == "all"].copy()
            pp_df = df[df["situation"] == "5on4"].copy()
            pp_map = {}
            for r in pp_df.itertuples(index=False):
                gp = max(1, int(getattr(r, "games_played", 1) or 1))
                icetime = float(getattr(r, "icetime", 0.0) or 0.0)
                pp_map[abbrev_key(getattr(r, "name", ""))] = (icetime / 60.0) / gp
            for r in all_df.itertuples(index=False):
                nm = abbrev_key(getattr(r, "name", ""))
                icetime = float(getattr(r, "icetime", 0.0) or 0.0)
                sa = float(getattr(r, "I_F_shotAttempts", 0.0) or 0.0)
                icf60 = (sa / icetime * 3600.0) if icetime > 60 else 0.0
                pp_min_pg = pp_map.get(nm, 0.0)
                out[nm] = {
                    "icf60": round(icf60, 2),
                    "pp_min_pg": round(pp_min_pg, 2),
                    "is_pp1": pp_min_pg >= 2.3,
                }
            print(f"[MoneyPuck] Loaded {len(out)} skaters (season {yr})")
            return out
        except Exception as e:
            print(f"[WARN] MoneyPuck {yr} failed: {e}")
    return out


def fetch_dailyfaceoff_pp1(teams: list) -> set:
    """
    Best-effort scrape of DailyFaceoff PP1 / Line-1 players for today's NHL teams.
    Gracefully returns empty set if site blocks or layout changes.
    """
    pp1_players = set()
    slug_map = {
        "ANA": "anaheim-ducks", "BOS": "boston-bruins", "BUF": "buffalo-sabres",
        "CGY": "calgary-flames", "CAR": "carolina-hurricanes", "CHI": "chicago-blackhawks",
        "COL": "colorado-avalanche", "CBJ": "columbus-blue-jackets", "DAL": "dallas-stars",
        "DET": "detroit-red-wings", "EDM": "edmonton-oilers", "FLA": "florida-panthers",
        "LAK": "los-angeles-kings", "MIN": "minnesota-wild", "MTL": "montreal-canadiens",
        "NSH": "nashville-predators", "NJD": "new-jersey-devils", "NYI": "new-york-islanders",
        "NYR": "new-york-rangers", "OTT": "ottawa-senators", "PHI": "philadelphia-flyers",
        "PIT": "pittsburgh-penguins", "SJS": "san-jose-sharks", "SEA": "seattle-kraken",
        "STL": "st-louis-blues", "TBL": "tampa-bay-lightning", "TOR": "toronto-maple-leafs",
        "UTA": "utah-hockey-club", "VAN": "vancouver-canucks", "VGK": "vegas-golden-knights",
        "WSH": "washington-capitals", "WPG": "winnipeg-jets",
    }
    for tm in sorted(set(teams)):
        slug = slug_map.get(tm)
        if not slug:
            continue
        try:
            html = http_get_text(f"https://www.dailyfaceoff.com/teams/{slug}/line-combinations", timeout=8)
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html)
            if not m:
                continue
            nd = json.loads(m.group(1))
            players = (
                nd.get("props", {})
                .get("pageProps", {})
                .get("combinations", {})
                .get("players", [])
            )
            for p in players:
                grp = str(p.get("groupIdentifier", "")).lower()
                if grp in ("pp1", "f1"):
                    nm = p.get("name") or ""
                    if nm:
                        pp1_players.add((abbrev_key(nm), grp))
        except Exception:
            continue
    return pp1_players


# ==============================================================================
# INCREMENTAL GAMELOG UPDATER (keeps historical CSVs fresh past Dec 29)
# ==============================================================================
def update_nba_gamelogs_if_needed(csv_path: pathlib.Path) -> pd.DataFrame:
    df = pd.read_csv(csv_path)
    df["date"] = df["date"].astype(str)
    last_dt = datetime.strptime(df["date"].max(), "%Y%m%d").date()
    yesterday = (datetime.now(ET) - timedelta(days=1)).date()
    if last_dt >= yesterday:
        return df

    new_rows = []
    cur = last_dt + timedelta(days=1)
    while cur <= yesterday:
        ymd = cur.strftime("%Y%m%d")
        try:
            sb = http_get_json(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={ymd}", timeout=15)
            for ev in sb.get("events", []):
                st = ev.get("status", {}).get("type", {})
                if not st.get("completed"):
                    continue
                gid = ev.get("id")
                summ = http_get_json(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={gid}", timeout=15)
                comp = (summ.get("header", {}).get("competitions") or [{}])[0]
                comps = comp.get("competitors", [])
                if len(comps) != 2:
                    continue
                scores = {}
                home_tm = ""
                for c in comps:
                    ab = norm_team_nba(c.get("team", {}).get("abbreviation", ""))
                    scores[ab] = int(float(c.get("score", 0) or 0))
                    if c.get("homeAway") == "home":
                        home_tm = ab
                tms = list(scores.keys())
                for pb in summ.get("boxscore", {}).get("players", []):
                    tm = norm_team_nba(pb.get("team", {}).get("abbreviation", ""))
                    opp = [x for x in tms if x != tm][0] if len(tms) == 2 else ""
                    for stat_grp in pb.get("statistics", []):
                        labels = stat_grp.get("labels", [])
                        idx = {lb: i for i, lb in enumerate(labels)}
                        for ath in stat_grp.get("athletes", []):
                            a = ath.get("athlete", {})
                            vals = ath.get("stats", [])
                            dnp = 1 if (ath.get("didNotPlay") or not vals) else 0
                            def gval(k, default=0.0):
                                i = idx.get(k)
                                if i is None or i >= len(vals):
                                    return default
                                raw = str(vals[i])
                                if "-" in raw and k in ("FG", "3PT", "FT"):
                                    return float(raw.split("-")[1])
                                try:
                                    return float(raw)
                                except Exception:
                                    return default
                            def gmade(k):
                                i = idx.get(k)
                                if i is None or i >= len(vals):
                                    return 0.0
                                raw = str(vals[i])
                                return float(raw.split("-")[0]) if "-" in raw else 0.0
                            new_rows.append({
                                "game_id": gid, "date": ymd, "team": tm, "opp": opp,
                                "is_home": 1 if tm == home_tm else 0,
                                "team_pts": scores.get(tm, 0), "opp_pts": scores.get(opp, 0),
                                "player_id": a.get("id", ""), "player_name": a.get("displayName", ""),
                                "pos": (a.get("position") or {}).get("abbreviation", ""),
                                "starter": 1 if ath.get("starter") else 0, "dnp": dnp,
                                "min": 0.0 if dnp else gval("MIN"),
                                "pts": 0.0 if dnp else gval("PTS"),
                                "reb": 0.0 if dnp else gval("REB"),
                                "ast": 0.0 if dnp else gval("AST"),
                                "stl": 0.0 if dnp else gval("STL"),
                                "blk": 0.0 if dnp else gval("BLK"),
                                "tov": 0.0 if dnp else gval("TO"),
                                "fga": 0.0 if dnp else gval("FG"),
                                "fgm": 0.0 if dnp else gmade("FG"),
                                "fta": 0.0 if dnp else gval("FT"),
                                "fg3m": 0.0 if dnp else gmade("3PT"),
                            })
        except Exception as e:
            print(f"[WARN] NBA gamelog update {ymd}: {e}")
        cur += timedelta(days=1)

    if new_rows:
        add_df = pd.DataFrame(new_rows)
        for col in df.columns:
            if col not in add_df.columns:
                add_df[col] = 0
        df = pd.concat([df, add_df[df.columns]], ignore_index=True)
        df.drop_duplicates(subset=["game_id", "player_id"], keep="last", inplace=True)
        df.to_csv(csv_path, index=False)
        print(f"[NBA] Appended {len(new_rows)} new boxscore rows through {yesterday}")
    return df


def update_nhl_gamelogs_if_needed(csv_path: pathlib.Path) -> pd.DataFrame:
    df = pd.read_csv(csv_path)
    df["date"] = df["date"].astype(str)
    last_dt = datetime.strptime(df["date"].max(), "%Y-%m-%d").date()
    yesterday = (datetime.now(ET) - timedelta(days=1)).date()
    if last_dt >= yesterday:
        return df

    new_rows = []
    cur = last_dt + timedelta(days=1)
    while cur <= yesterday:
        ymd = cur.strftime("%Y-%m-%d")
        try:
            sc = http_get_json(f"https://api-web.nhle.com/v1/score/{ymd}", timeout=15)
            for g in sc.get("games", []):
                if g.get("gameState") not in ("FINAL", "OFF"):
                    continue
                gid = g.get("id")
                box = http_get_json(f"https://api-web.nhle.com/v1/gamecenter/{gid}/boxscore", timeout=15)
                away_ab = norm_team_nhl(box.get("awayTeam", {}).get("abbrev", ""))
                home_ab = norm_team_nhl(box.get("homeTeam", {}).get("abbrev", ""))
                away_sc = int(box.get("awayTeam", {}).get("score", 0) or 0)
                home_sc = int(box.get("homeTeam", {}).get("score", 0) or 0)
                pbg = box.get("playerByGameStats", {})
                for side_key, tm, opp, is_h, tg, og in [
                    ("awayTeam", away_ab, home_ab, 0, away_sc, home_sc),
                    ("homeTeam", home_ab, away_ab, 1, home_sc, away_sc),
                ]:
                    side_obj = pbg.get(side_key, {})
                    for grp_key, pgrp in [("forwards", "F"), ("defense", "D")]:
                        for pl in side_obj.get(grp_key, []):
                            toi_s = str(pl.get("toi", "0:00"))
                            parts = toi_s.split(":")
                            toi_m = int(parts[0]) + int(parts[1]) / 60.0 if len(parts) == 2 else 0.0
                            nm = (pl.get("name") or {}).get("default", "")
                            new_rows.append({
                                "game_id": gid, "date": ymd, "team": tm, "opp": opp,
                                "is_home": is_h, "team_goals": tg, "opp_goals": og,
                                "player_id": pl.get("playerId", ""), "player_name": nm,
                                "pos": pl.get("position", pgrp), "pos_grp": pgrp,
                                "toi": round(toi_m, 2),
                                "sog": float(pl.get("sog", 0) or 0),
                                "goals": float(pl.get("goals", 0) or 0),
                                "assists": float(pl.get("assists", 0) or 0),
                                "points": float(pl.get("points", 0) or 0),
                                "pp_goals": float(pl.get("powerPlayGoals", 0) or 0),
                            })
        except Exception as e:
            print(f"[WARN] NHL gamelog update {ymd}: {e}")
        cur += timedelta(days=1)

    if new_rows:
        add_df = pd.DataFrame(new_rows)
        for col in df.columns:
            if col not in add_df.columns:
                add_df[col] = 0
        df = pd.concat([df, add_df[df.columns]], ignore_index=True)
        df.drop_duplicates(subset=["game_id", "player_id"], keep="last", inplace=True)
        df.to_csv(csv_path, index=False)
        print(f"[NHL] Appended {len(new_rows)} new boxscore rows through {yesterday}")
    return df


# ==============================================================================
# MODEL 1: NBA TWO-STAGE (MINUTES + RATE/USAGE)
# ==============================================================================
def build_nba_candidates(an_nba: dict, nba_inj: dict) -> list:
    csv_path = RESEARCH_DATA_DIR / "nba_gamelogs_2026.csv"
    df = update_nba_gamelogs_if_needed(csv_path)
    df["date"] = df["date"].astype(str)
    df["dt"] = pd.to_datetime(df["date"], format="%Y%m%d")
    df["team"] = df["team"].map(norm_team_nba)
    df["opp"] = df["opp"].map(norm_team_nba)
    df["norm_name"] = df["player_name"].map(norm_name)
    df["pos_grp"] = df["pos"].map(lambda x: "G" if str(x) in ("PG", "SG", "G") else ("C" if str(x) == "C" else "F"))
    df = df.sort_values(["dt", "game_id", "team", "player_id"]).reset_index(drop=True)

    played = df[df["dnp"] == 0].copy()
    tgame = played.groupby(["game_id", "dt", "date", "team", "opp"], as_index=False).agg(
        team_pts=("team_pts", "first"), opp_pts=("opp_pts", "first"),
        team_fga=("fga", "sum"), team_fta=("fta", "sum"), team_tov=("tov", "sum"),
    )
    tgame["pace_proxy"] = tgame["team_fga"] + 0.44 * tgame["team_fta"] + tgame["team_tov"]
    tgame = tgame.sort_values(["team", "dt"]).reset_index(drop=True)
    for col in ["team_pts", "opp_pts", "pace_proxy"]:
        tgame[f"roll_{col}"] = tgame.groupby("team")[col].transform(lambda s: s.shift(1).expanding(min_periods=3).mean())
    tgame["prev_dt"] = tgame.groupby("team")["dt"].shift(1)
    tgame["is_b2b"] = ((tgame["dt"] - tgame["prev_dt"]).dt.days.fillna(3) == 1).astype(int)

    opp_allowed = tgame[["game_id", "team", "roll_opp_pts", "roll_pace_proxy"]].rename(
        columns={"team": "opp", "roll_opp_pts": "opp_pts_allowed_roll", "roll_pace_proxy": "opp_pace_roll"}
    )
    opp_ra = played.groupby(["game_id", "dt", "opp"], as_index=False).agg(reb_allowed=("reb", "sum"), ast_allowed=("ast", "sum"))
    opp_ra = opp_ra.sort_values(["opp", "dt"]).reset_index(drop=True)
    opp_ra["opp_reb_allowed_roll"] = opp_ra.groupby("opp")["reb_allowed"].transform(lambda s: s.shift(1).expanding(min_periods=3).mean())
    opp_ra["opp_ast_allowed_roll"] = opp_ra.groupby("opp")["ast_allowed"].transform(lambda s: s.shift(1).expanding(min_periods=3).mean())

    played = played.sort_values(["player_id", "dt", "game_id"]).reset_index(drop=True)
    for stat in ["min", "pts", "reb", "ast", "fga", "starter"]:
        played[f"s_{stat}"] = played.groupby("player_id")[stat].transform(lambda s: s.shift(1).expanding(min_periods=1).mean())
        played[f"l10_{stat}"] = played.groupby("player_id")[stat].transform(lambda s: s.shift(1).rolling(10, min_periods=1).mean())
        played[f"l5_{stat}"] = played.groupby("player_id")[stat].transform(lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    played["prior_gp"] = played.groupby("player_id").cumcount()

    # Historical vacated teammate minutes
    team_game_dates = tgame[["game_id", "dt", "team"]].drop_duplicates()
    played_set = played.groupby(["game_id", "team"])["player_id"].apply(set).to_dict()
    vac_rows = []
    for team, grp in played[["player_id", "team", "dt", "pos_grp", "min", "fga"]].groupby("team"):
        t_games = team_game_dates[team_game_dates["team"] == team].sort_values("dt")
        for r in t_games.itertuples(index=False):
            gid, dt = r.game_id, r.dt
            win = grp[(grp["dt"] < dt) & (grp["dt"] >= dt - pd.Timedelta(days=18))]
            if win.empty:
                vac_rows.append({"game_id": gid, "team": team, "vac_min": 0.0, "vac_fga": 0.0, "vac_min_G": 0.0, "vac_min_F": 0.0, "vac_min_C": 0.0})
                continue
            p_agg = win.groupby(["player_id", "pos_grp"], as_index=False).agg(avg_min=("min", "mean"), avg_fga=("fga", "mean"), gp=("min", "count"))
            active = played_set.get((gid, team), set())
            absent = p_agg[(~p_agg["player_id"].isin(active)) & (p_agg["avg_min"] >= 14.0) & (p_agg["gp"] >= 2)]
            vac_rows.append({
                "game_id": gid, "team": team,
                "vac_min": float(absent["avg_min"].sum()),
                "vac_fga": float(absent["avg_fga"].sum()),
                "vac_min_G": float(absent[absent["pos_grp"] == "G"]["avg_min"].sum()),
                "vac_min_F": float(absent[absent["pos_grp"] == "F"]["avg_min"].sum()),
                "vac_min_C": float(absent[absent["pos_grp"] == "C"]["avg_min"].sum()),
            })
    df_vac = pd.DataFrame(vac_rows)

    m = played.merge(tgame[["game_id", "team", "roll_pace_proxy", "is_b2b"]], on=["game_id", "team"], how="left")
    m = m.merge(opp_allowed, on=["game_id", "opp"], how="left")
    m = m.merge(opp_ra[["game_id", "opp", "opp_reb_allowed_roll", "opp_ast_allowed_roll"]], on=["game_id", "opp"], how="left")
    m = m.merge(df_vac, on=["game_id", "team"], how="left")
    m["same_pos_vac_min"] = np.where(m["pos_grp"] == "G", m["vac_min_G"], np.where(m["pos_grp"] == "C", m["vac_min_C"], m["vac_min_F"]))
    m["starter_promo"] = ((m["starter"] == 1) & (m["s_starter"] < 0.45)).astype(float)
    m["starter_demote"] = ((m["starter"] == 0) & (m["s_starter"] > 0.65)).astype(float)
    m["min_trend"] = m["l5_min"] - m["s_min"]

    train = m[(m["prior_gp"] >= 5) & (m["s_min"] >= 14.0) & m["opp_pts_allowed_roll"].notna() & m["opp_reb_allowed_roll"].notna()].copy()

    min_feats = [
        "s_min", "l10_min", "l5_min", "min_trend", "s_starter", "starter",
        "starter_promo", "starter_demote", "is_home", "is_b2b",
        "vac_min", "same_pos_vac_min", "vac_fga",
    ]
    # Fit Stage 1 (minutes) on all historical training rows
    X_min_tr = train[min_feats].fillna(0.0).values
    y_min_tr = train["min"].values
    pred_min_tr, _ = ridge_fit_predict(X_min_tr, y_min_tr, X_min_tr, alpha=80.0)
    train["pred_min"] = np.clip(pred_min_tr, 8.0, 44.0)

    # Latest team stats & B2B for today
    today_dt = pd.Timestamp(today_et_str())
    latest_team = tgame.sort_values("dt").groupby("team").last().to_dict("index")
    latest_opp_ra = opp_ra.sort_values("dt").groupby("opp").last().to_dict("index")

    # Compute today's vacated minutes per team from ESPN injuries + last 18d gamelogs
    recent_cut = played["dt"].max() - pd.Timedelta(days=18)
    recent_pl = played[played["dt"] >= recent_cut]
    today_vac = {}
    for tm, grp in recent_pl.groupby("team"):
        p_agg = grp.groupby(["norm_name", "player_name", "pos_grp"], as_index=False).agg(
            avg_min=("min", "mean"), avg_fga=("fga", "mean"), avg_starter=("starter", "mean"), gp=("min", "count")
        )
        v_min = v_fga = v_G = v_F = v_C = v_starter_G = v_starter_F = v_starter_C = 0.0
        out_names = []
        for r in p_agg.itertuples(index=False):
            if r.avg_min < 12.0 or r.gp < 2:
                continue
            inj = nba_inj.get(r.norm_name)
            if inj and inj["weight"] > 0:
                w = inj["weight"]
                v_min += r.avg_min * w
                v_fga += r.avg_fga * w
                if r.pos_grp == "G":
                    v_G += r.avg_min * w
                    if r.avg_starter >= 0.5:
                        v_starter_G += r.avg_min * w
                elif r.pos_grp == "C":
                    v_C += r.avg_min * w
                    if r.avg_starter >= 0.5:
                        v_starter_C += r.avg_min * w
                else:
                    v_F += r.avg_min * w
                    if r.avg_starter >= 0.5:
                        v_starter_F += r.avg_min * w
                out_names.append(f"{r.player_name} ({inj['status']}, {r.avg_min:.0f}m)")
        today_vac[tm] = {
            "vac_min": v_min, "vac_fga": v_fga,
            "G": v_G, "F": v_F, "C": v_C,
            "starter_G": v_starter_G, "starter_F": v_starter_F, "starter_C": v_starter_C,
            "out_names": out_names,
        }

    # Latest per-player profile from full season gamelogs
    player_profiles = {}
    for nm, grp in played.groupby("norm_name"):
        grp = grp.sort_values(["dt", "game_id"])
        gp = len(grp)
        if gp < 5:
            continue
        last_r = grp.iloc[-1]
        l10 = grp.tail(10)
        l5 = grp.tail(5)
        player_profiles[nm] = {
            "team": last_r["team"],
            "pos_grp": last_r["pos_grp"],
            "gp": gp,
            "s_min": float(grp["min"].mean()), "l10_min": float(l10["min"].mean()), "l5_min": float(l5["min"].mean()),
            "s_pts": float(grp["pts"].mean()), "l10_pts": float(l10["pts"].mean()), "l5_pts": float(l5["pts"].mean()),
            "s_reb": float(grp["reb"].mean()), "l10_reb": float(l10["reb"].mean()), "l5_reb": float(l5["reb"].mean()),
            "s_ast": float(grp["ast"].mean()), "l10_ast": float(l10["ast"].mean()), "l5_ast": float(l5["ast"].mean()),
            "s_fga": float(grp["fga"].mean()),
            "s_starter": float(grp["starter"].mean()),
            "l5_starter": float(l5["starter"].mean()),
        }

    # Build feature rows for today's prop players
    mkt_to_stat = {"PTS": "pts", "REB": "reb", "AST": "ast"}
    today_rows = []
    for (nname, mkt), pdata in an_nba["grouped"].items():
        if mkt not in mkt_to_stat:
            continue
        prof = player_profiles.get(nname)
        if not prof or prof["s_min"] < 14.0:
            continue
        # Skip players who are themselves Out/Doubtful
        self_inj = nba_inj.get(nname)
        if self_inj and self_inj["weight"] >= 0.75:
            continue

        tm = pdata["team"] or prof["team"]
        opp = pdata["opp"]
        tv = today_vac.get(tm, {"vac_min": 0.0, "vac_fga": 0.0, "G": 0.0, "F": 0.0, "C": 0.0, "starter_G": 0.0, "starter_F": 0.0, "starter_C": 0.0, "out_names": []})
        pg = prof["pos_grp"]
        same_pos_vac = tv.get(pg, 0.0)
        same_pos_starter_vac = tv.get(f"starter_{pg}", 0.0)

        # Starter promo detection: bench player stepping into starting role (recent l5_starter jump or >=24 vacated same-pos starter mins)
        expected_starter = 1.0 if (prof["l5_starter"] >= 0.6 or (prof["s_starter"] < 0.45 and same_pos_starter_vac >= 24.0 and prof["s_min"] >= 18.0)) else (1.0 if prof["s_starter"] >= 0.5 else 0.0)
        starter_promo = 1.0 if (expected_starter == 1.0 and prof["s_starter"] < 0.45) else 0.0
        starter_demote = 1.0 if (expected_starter == 0.0 and prof["s_starter"] > 0.65) else 0.0

        tm_info = latest_team.get(tm, {})
        opp_info = latest_team.get(opp, {})
        opp_ra_info = latest_opp_ra.get(opp, {})
        last_tm_dt = tm_info.get("dt")
        is_b2b = 1.0 if (last_tm_dt is not None and (today_dt - last_tm_dt).days == 1) else 0.0

        catalyst_reasons = []
        if starter_promo >= 1.0:
            catalyst_reasons.append("Starter promotion")
        if tv["vac_min"] >= 30.0:
            catalyst_reasons.append(f"{tv['vac_min']:.0f} vacated team min")
        if tv["out_names"] and (tv["vac_min"] >= 30.0 or starter_promo >= 1.0):
            catalyst_reasons.append("Out: " + ", ".join(tv["out_names"][:2]))
        has_catalyst = (starter_promo >= 1.0) or (tv["vac_min"] >= 30.0)

        today_rows.append({
            "pdata": pdata,
            "stat": mkt_to_stat[mkt],
            "mkt": mkt,
            "prof": prof,
            "has_catalyst": has_catalyst,
            "catalyst_text": " · ".join(catalyst_reasons) if catalyst_reasons else "",
            "vac_min": round(tv["vac_min"], 1),
            "starter_promo": int(starter_promo),
            "feats": {
                "s_min": prof["s_min"], "l10_min": prof["l10_min"], "l5_min": prof["l5_min"],
                "min_trend": prof["l5_min"] - prof["s_min"],
                "s_starter": prof["s_starter"], "starter": expected_starter,
                "starter_promo": starter_promo, "starter_demote": starter_demote,
                "is_home": float(pdata["is_home"]), "is_b2b": is_b2b,
                "vac_min": tv["vac_min"], "same_pos_vac_min": same_pos_vac, "vac_fga": tv["vac_fga"],
                "roll_pace_proxy": float(tm_info.get("roll_pace_proxy", 98.0) or 98.0),
                "opp_pts_allowed_roll": float(opp_info.get("roll_opp_pts", 114.0) or 114.0),
                "opp_pace_roll": float(opp_info.get("roll_pace_proxy", 98.0) or 98.0),
                "opp_reb_allowed_roll": float(opp_ra_info.get("opp_reb_allowed_roll", 44.0) or 44.0),
                "opp_ast_allowed_roll": float(opp_ra_info.get("opp_ast_allowed_roll", 26.0) or 26.0),
                "s_pts": prof["s_pts"], "l10_pts": prof["l10_pts"], "l5_pts": prof["l5_pts"],
                "s_reb": prof["s_reb"], "l10_reb": prof["l10_reb"], "l5_reb": prof["l5_reb"],
                "s_ast": prof["s_ast"], "l10_ast": prof["l10_ast"], "l5_ast": prof["l5_ast"],
                "s_fga": prof["s_fga"],
            },
        })

    if not today_rows:
        return []

    # Predict Stage-1 minutes for today's rows
    X_min_te = np.array([[r["feats"][f] for f in min_feats] for r in today_rows], dtype=float)
    pred_min_te, _ = ridge_fit_predict(X_min_tr, y_min_tr, X_min_te, alpha=80.0)
    pred_min_te = np.clip(pred_min_te, 8.0, 44.0)
    for i, r in enumerate(today_rows):
        r["feats"]["pred_min"] = float(pred_min_te[i])

    # Fit Stage-2 per stat and evaluate candidates
    candidates = []
    for stat, mkt in [("pts", "PTS"), ("reb", "REB"), ("ast", "AST")]:
        sub_idx = [i for i, r in enumerate(today_rows) if r["stat"] == stat]
        if not sub_idx:
            continue
        train["rate_stat"] = train[f"s_{stat}"] / train["s_min"].clip(1.0)
        train["proj_rate_x_min"] = train["rate_stat"] * train["pred_min"]
        st_feats = [
            f"s_{stat}", f"l10_{stat}", f"l5_{stat}", "pred_min", "proj_rate_x_min",
            "s_fga", "is_home", "is_b2b", "roll_pace_proxy", "opp_pts_allowed_roll",
            "opp_pace_roll", "opp_reb_allowed_roll", "opp_ast_allowed_roll",
            "vac_min", "same_pos_vac_min", "vac_fga", "starter_promo",
        ]
        X_st_tr = train[st_feats].fillna(0.0).values
        y_st_tr = train[stat].values

        X_st_te_list = []
        for idx in sub_idx:
            f = today_rows[idx]["feats"]
            f["proj_rate_x_min"] = (f[f"s_{stat}"] / max(1.0, f["s_min"])) * f["pred_min"]
            X_st_te_list.append([f[k] for k in st_feats])
        X_st_te = np.array(X_st_te_list, dtype=float)
        preds, resid_sd = ridge_fit_predict(X_st_tr, y_st_tr, X_st_te, alpha=100.0)
        resid_sd = max(1.2, resid_sd)

        for j, idx in enumerate(sub_idx):
            r = today_rows[idx]
            pred_val = max(0.2, float(preds[j]))
            pred_val = apply_star_bias_correction(pred_val, r["feats"][f"s_{stat}"], "nba", mkt)
            cand = evaluate_candidate(
                pdata=r["pdata"],
                pred_val=pred_val,
                resid_sd=resid_sd,
                is_poisson=False,
                has_catalyst=r["has_catalyst"],
                catalyst_text=r["catalyst_text"],
                extra={
                    "pred_min": round(r["feats"]["pred_min"], 1),
                    "s_min": round(r["feats"]["s_min"], 1),
                    "vac_min": r["vac_min"],
                    "starter_promo": r["starter_promo"],
                },
            )
            if cand:
                candidates.append(cand)
    return candidates


# ==============================================================================
# MODEL 2: NHL POISSON (SOG & PTS + MONEYPUCK + DAILYFACEOFF)
# ==============================================================================
def build_nhl_candidates(an_nhl: dict, nhl_inj: dict, mp_map: dict, df_pp1: set) -> list:
    csv_path = RESEARCH_DATA_DIR / "nhl_gamelogs_2026.csv"
    df = update_nhl_gamelogs_if_needed(csv_path)
    df["dt"] = pd.to_datetime(df["date"])
    df["team"] = df["team"].map(norm_team_nhl)
    df["opp"] = df["opp"].map(norm_team_nhl)
    df["norm_name"] = df["player_name"].map(abbrev_key)
    df = df.sort_values(["dt", "game_id", "team", "player_id"]).reset_index(drop=True)

    tgame = df.groupby(["game_id", "dt", "date", "team", "opp"], as_index=False).agg(team_sog=("sog", "sum"))
    tgame = tgame.sort_values(["team", "dt"]).reset_index(drop=True)
    tgame["roll_team_sog"] = tgame.groupby("team")["team_sog"].transform(lambda s: s.shift(1).expanding(min_periods=3).mean())
    tgame["prev_dt"] = tgame.groupby("team")["dt"].shift(1)
    tgame["is_b2b"] = ((tgame["dt"] - tgame["prev_dt"]).dt.days.fillna(3) == 1).astype(int)

    opp_sog = df.groupby(["game_id", "dt", "opp"], as_index=False).agg(sog_allowed=("sog", "sum"), goals_allowed=("goals", "sum"))
    opp_sog = opp_sog.sort_values(["opp", "dt"]).reset_index(drop=True)
    opp_sog["opp_sog_allowed_roll"] = opp_sog.groupby("opp")["sog_allowed"].transform(lambda s: s.shift(1).expanding(min_periods=3).mean())
    opp_sog["opp_goals_allowed_roll"] = opp_sog.groupby("opp")["goals_allowed"].transform(lambda s: s.shift(1).expanding(min_periods=3).mean())

    df = df.sort_values(["player_id", "dt", "game_id"]).reset_index(drop=True)
    for stat in ["toi", "sog", "points"]:
        df[f"s_{stat}"] = df.groupby("player_id")[stat].transform(lambda s: s.shift(1).expanding(min_periods=1).mean())
        df[f"l10_{stat}"] = df.groupby("player_id")[stat].transform(lambda s: s.shift(1).rolling(10, min_periods=1).mean())
        df[f"l5_{stat}"] = df.groupby("player_id")[stat].transform(lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    df["prior_gp"] = df.groupby("player_id").cumcount()
    df["is_fwd"] = (df["pos_grp"] == "F").astype(float)

    team_game_dates = tgame[["game_id", "dt", "team"]].drop_duplicates()
    played_set = df.groupby(["game_id", "team"])["player_id"].apply(set).to_dict()
    vac_rows = []
    for team, grp in df[["player_id", "team", "dt", "pos_grp", "toi", "sog"]].groupby("team"):
        t_games = team_game_dates[team_game_dates["team"] == team].sort_values("dt")
        for r in t_games.itertuples(index=False):
            gid, dt = r.game_id, r.dt
            win = grp[(grp["dt"] < dt) & (grp["dt"] >= dt - pd.Timedelta(days=16))]
            if win.empty:
                vac_rows.append({"game_id": gid, "team": team, "vac_toi": 0.0, "vac_sog": 0.0, "vac_toi_F": 0.0, "vac_toi_D": 0.0})
                continue
            p_agg = win.groupby(["player_id", "pos_grp"], as_index=False).agg(avg_toi=("toi", "mean"), avg_sog=("sog", "mean"), gp=("toi", "count"))
            active = played_set.get((gid, team), set())
            absent = p_agg[(~p_agg["player_id"].isin(active)) & (p_agg["avg_toi"] >= 15.0) & (p_agg["gp"] >= 2)]
            vac_rows.append({
                "game_id": gid, "team": team,
                "vac_toi": float(absent["avg_toi"].sum()),
                "vac_sog": float(absent["avg_sog"].sum()),
                "vac_toi_F": float(absent[absent["pos_grp"] == "F"]["avg_toi"].sum()),
                "vac_toi_D": float(absent[absent["pos_grp"] == "D"]["avg_toi"].sum()),
            })
    df_vac = pd.DataFrame(vac_rows)

    m = df.merge(tgame[["game_id", "team", "roll_team_sog", "is_b2b"]], on=["game_id", "team"], how="left")
    m = m.merge(opp_sog[["game_id", "opp", "opp_sog_allowed_roll", "opp_goals_allowed_roll"]], on=["game_id", "opp"], how="left")
    m = m.merge(df_vac, on=["game_id", "team"], how="left")
    m["same_pos_vac_toi"] = np.where(m["pos_grp"] == "F", m["vac_toi_F"], m["vac_toi_D"])
    m["toi_trend"] = m["l5_toi"] - m["s_toi"]
    m["sog_per_60"] = (m["s_sog"] / m["s_toi"].clip(1.0)) * 60.0

    train = m[(m["prior_gp"] >= 5) & (m["s_toi"] >= 13.0) & m["opp_sog_allowed_roll"].notna()].copy()

    today_dt = pd.Timestamp(today_et_str())
    latest_team = tgame.sort_values("dt").groupby("team").last().to_dict("index")
    latest_opp = opp_sog.sort_values("dt").groupby("opp").last().to_dict("index")

    recent_cut = df["dt"].max() - pd.Timedelta(days=16)
    recent_pl = df[df["dt"] >= recent_cut]
    today_vac = {}
    for tm, grp in recent_pl.groupby("team"):
        p_agg = grp.groupby(["norm_name", "player_name", "pos_grp"], as_index=False).agg(
            avg_toi=("toi", "mean"), avg_sog=("sog", "mean"), gp=("toi", "count")
        )
        vt = vs = vF = vD = 0.0
        out_names = []
        for r in p_agg.itertuples(index=False):
            if r.avg_toi < 14.0 or r.gp < 2:
                continue
            inj = nhl_inj.get(r.norm_name)
            if inj and inj["weight"] > 0:
                w = inj["weight"]
                vt += r.avg_toi * w
                vs += r.avg_sog * w
                if r.pos_grp == "F":
                    vF += r.avg_toi * w
                else:
                    vD += r.avg_toi * w
                out_names.append(f"{r.player_name} ({inj['status']})")
        today_vac[tm] = {"vac_toi": vt, "vac_sog": vs, "F": vF, "D": vD, "out_names": out_names}

    player_profiles = {}
    for nm, grp in df.groupby("norm_name"):
        grp = grp.sort_values(["dt", "game_id"])
        if len(grp) < 5:
            continue
        last_r = grp.iloc[-1]
        l10 = grp.tail(10)
        l5 = grp.tail(5)
        player_profiles[nm] = {
            "team": last_r["team"], "pos_grp": last_r["pos_grp"],
            "is_fwd": 1.0 if last_r["pos_grp"] == "F" else 0.0,
            "s_toi": float(grp["toi"].mean()), "l10_toi": float(l10["toi"].mean()), "l5_toi": float(l5["toi"].mean()),
            "s_sog": float(grp["sog"].mean()), "l10_sog": float(l10["sog"].mean()), "l5_sog": float(l5["sog"].mean()),
            "s_points": float(grp["points"].mean()), "l10_points": float(l10["points"].mean()), "l5_points": float(l5["points"].mean()),
        }

    mkt_to_stat = {"SOG": "sog", "PTS": "points"}
    today_rows = []
    for (nname, mkt), pdata in an_nhl["grouped"].items():
        if mkt not in mkt_to_stat:
            continue
        akey = abbrev_key(pdata["player"])
        prof = player_profiles.get(akey)
        if not prof or prof["s_toi"] < 13.0:
            continue
        self_inj = nhl_inj.get(akey)
        if self_inj and self_inj["weight"] >= 0.75:
            continue

        tm = pdata["team"] or prof["team"]
        opp = pdata["opp"]
        tv = today_vac.get(tm, {"vac_toi": 0.0, "vac_sog": 0.0, "F": 0.0, "D": 0.0, "out_names": []})
        tm_info = latest_team.get(tm, {})
        opp_info = latest_opp.get(opp, {})
        last_tm_dt = tm_info.get("dt")
        is_b2b = 1.0 if (last_tm_dt is not None and (today_dt - last_tm_dt).days == 1) else 0.0
        toi_trend = prof["l5_toi"] - prof["s_toi"]
        mp = mp_map.get(akey, {})
        in_pp1_df = (akey, "pp1") in df_pp1
        in_f1_df = (akey, "f1") in df_pp1
        pp1_promo = in_pp1_df and (mp.get("pp_min_pg", 0.0) < 2.2)

        catalyst_reasons = []
        if pp1_promo:
            catalyst_reasons.append("PP1 promotion")
        elif in_f1_df and toi_trend >= 1.5:
            catalyst_reasons.append(f"Line-1 + TOI trend +{toi_trend:.1f}m")
        if tv["vac_toi"] >= 30.0:
            catalyst_reasons.append(f"{tv['vac_toi']:.0f} vacated TOI")
            if tv["out_names"]:
                catalyst_reasons.append("Out: " + ", ".join(tv["out_names"][:2]))
        has_catalyst = pp1_promo or (tv["vac_toi"] >= 30.0) or (in_f1_df and toi_trend >= 1.5)

        today_rows.append({
            "pdata": pdata,
            "stat": mkt_to_stat[mkt],
            "mkt": mkt,
            "has_catalyst": has_catalyst,
            "catalyst_text": " · ".join(catalyst_reasons) if catalyst_reasons else "",
            "icf60": mp.get("icf60", 0.0),
            "pp_min_pg": mp.get("pp_min_pg", 0.0),
            "vac_toi": round(tv["vac_toi"], 1),
            "feats": {
                "s_sog": prof["s_sog"], "l10_sog": prof["l10_sog"], "l5_sog": prof["l5_sog"],
                "s_points": prof["s_points"], "l10_points": prof["l10_points"], "l5_points": prof["l5_points"],
                "sog_per_60": (prof["s_sog"] / max(1.0, prof["s_toi"])) * 60.0,
                "s_toi": prof["s_toi"], "l10_toi": prof["l10_toi"], "l5_toi": prof["l5_toi"],
                "is_fwd": prof["is_fwd"], "is_home": float(pdata["is_home"]), "is_b2b": is_b2b,
                "roll_team_sog": float(tm_info.get("roll_team_sog", 29.0) or 29.0),
                "opp_sog_allowed_roll": float(opp_info.get("opp_sog_allowed_roll", 29.0) or 29.0),
                "opp_goals_allowed_roll": float(opp_info.get("opp_goals_allowed_roll", 3.0) or 3.0),
                "toi_trend": toi_trend,
                "vac_toi": tv["vac_toi"], "vac_sog": tv["vac_sog"],
                "same_pos_vac_toi": tv.get(prof["pos_grp"], 0.0),
            },
        })

    if not today_rows:
        return []

    candidates = []
    for stat, mkt in [("sog", "SOG"), ("points", "PTS")]:
        sub_idx = [i for i, r in enumerate(today_rows) if r["stat"] == stat]
        if not sub_idx:
            continue
        feats = [
            f"s_{stat}", f"l10_{stat}", f"l5_{stat}", "sog_per_60", "s_toi", "l10_toi", "l5_toi",
            "is_fwd", "is_home", "is_b2b", "roll_team_sog", "opp_sog_allowed_roll",
            "opp_goals_allowed_roll", "toi_trend", "vac_toi", "vac_sog", "same_pos_vac_toi",
        ]
        X_tr = train[feats].fillna(0.0).values
        y_tr = train[stat].values
        X_te = np.array([[today_rows[i]["feats"][f] for f in feats] for i in sub_idx], dtype=float)
        preds, _ = ridge_fit_predict(X_tr, y_tr, X_te, alpha=100.0)

        for j, idx in enumerate(sub_idx):
            r = today_rows[idx]
            lam = max(0.08, float(preds[j]))
            # Mild MoneyPuck iCF/60 & PP1 confirmation nudge for SOG (capped at +/-5%)
            if stat == "sog" and r["icf60"] > 0:
                icf_nudge = max(-0.04, min(0.05, (r["icf60"] - 14.0) * 0.004))
                lam = max(0.08, lam * (1.0 + icf_nudge))
            cand = evaluate_candidate(
                pdata=r["pdata"],
                pred_val=lam,
                resid_sd=1.0,
                is_poisson=True,
                has_catalyst=r["has_catalyst"],
                catalyst_text=r["catalyst_text"],
                extra={
                    "s_toi": round(r["feats"]["s_toi"], 1),
                    "l5_toi": round(r["feats"]["l5_toi"], 1),
                    "icf60": r["icf60"],
                    "vac_toi": r["vac_toi"],
                },
            )
            if cand:
                candidates.append(cand)
    return candidates



# ==============================================================================
# PROBABILITY CALIBRATION (empirical OOS residual CDF + Platt) + MARKET SHRINK
# Params fitted by research/fit_calibration.py on walk-forward
# out-of-sample predictions of this exact model (oos_walkforward.py).
# ==============================================================================
CALIB_PATH = HISTORY_DIR / "calibration_params.json"
# Market blend weight on the calibrated model. The log-loss-optimal weight versus the
# rolling-average proxy market is ~0.85, but that proxy is far weaker than a sportsbook
# (model and proxy disagree by <0.8 sd on >99% of rows), so it cannot price large
# model-vs-book gaps. LIVE_MODEL_WEIGHT is the conservative book-facing weight.
PROXY_FIT_WEIGHT = 0.85
LIVE_MODEL_WEIGHT = 0.35
HALF_HOLD = 0.0238
STALE_EDGE_PCT = 12.0
ROLE_REVIEW_EDGE_PCT = 4.0  # role checks start here; >12% additionally forces a verify warning
_CALIB = None


def load_calibration() -> dict:
    global _CALIB
    if _CALIB is None:
        try:
            raw = json.loads(CALIB_PATH.read_text(encoding="utf-8"))
            for m in raw["markets"].values():
                m["resid_model"] = np.sort(np.asarray(m["resid_model"], dtype=float))
            _CALIB = raw
        except Exception as e:
            print(f"[WARN] calibration params unavailable ({e}); using raw probabilities")
            _CALIB = {}
    return _CALIB


def _logit(pv: float) -> float:
    pv = min(max(pv, 1e-4), 1 - 1e-4)
    return math.log(pv / (1 - pv))


def calibrated_p_over(sport: str, market: str, line: float, mu: float, raw_p_over: float) -> float:
    prm = load_calibration().get("markets", {}).get(f"{sport}_{market}")
    if not prm:
        return raw_p_over
    res = prm["resid_model"]
    n = len(res)
    idx = int(np.searchsorted(res, line - mu, side="right"))
    emp = (n - idx + 0.5) / (n + 1.0)
    a, b = prm["platt"]
    z = a + b * _logit(emp)
    return 1.0 / (1.0 + math.exp(-z))


def _two_sided_novig(sd: dict, line: float, side: str) -> float | None:
    opp = "under" if side == "over" else "over"
    if side in sd and opp in sd and abs(sd[side]["line"] - line) < 1e-6 and abs(sd[opp]["line"] - line) < 1e-6:
        a = american_to_breakeven(sd[side]["odds"])
        c = american_to_breakeven(sd[opp]["odds"])
        return a / (a + c)
    return None


def market_novig_for_side(books: dict, line: float, side: str, side_odds: int) -> tuple:
    # No-vig market probability for the given side at the given line.
    # Prefer a two-sided bet365 pair; otherwise the no-vig consensus of DK/FD/Caesars/BetMGM
    # books that post both sides at the same line. Cross-book pairs are used only when a
    # two-sided price exists somewhere. Half-hold on a one-sided price is the last resort.
    opp = "under" if side == "over" else "over"
    b365 = _two_sided_novig(books.get("bet365") or {}, line, side)
    if b365 is not None:
        return float(b365), "same-book pair"
    pairs = []
    for b in CONSENSUS_BOOKS:
        nv = _two_sided_novig(books.get(b) or {}, line, side)
        if nv is not None:
            pairs.append(nv)
    if pairs:
        return float(np.mean(pairs)), "consensus two-sided"
    so = [american_to_breakeven(sd[side]["odds"]) for sd in books.values() if side in sd and abs(sd[side]["line"] - line) < 1e-6]
    oo = [american_to_breakeven(sd[opp]["odds"]) for sd in books.values() if opp in sd and abs(sd[opp]["line"] - line) < 1e-6]
    if so and oo:
        a = float(np.mean(so)); c = float(np.mean(oo))
        return a / (a + c), "cross-book pair"
    return max(0.02, american_to_breakeven(side_odds) - HALF_HOLD), "devig posted side"


# ==============================================================================
# QUALIFICATION & RANKING
# ==============================================================================
SOFT_LINE_GAP = 0.06


def soft_line_check(pdata: dict, side: str, line: float, odds: int,
                    pred_val: float, resid_sd: float, is_poisson: bool) -> dict:
    """Compare a single-sided bet365 price with other books only, after removing vig."""
    out = {
        "soft_line": False,
        "soft_line_gap_pct": None,
        "consensus_novig_prob": None,
        "consensus_books": [],
    }
    books = pdata["books"]
    mine = books.get("bet365") or {}
    opp = "under" if side == "over" else "over"
    if opp in mine and abs(float(mine[opp]["line"]) - line) < 1e-6:
        return out  # two-sided bet365 market
    sport, market = pdata["sport"], pdata["market"]

    def devig(o):
        return min(0.98, max(0.02, american_to_breakeven(o) - HALF_HOLD))

    def base_over(l):
        raw = poisson_sf(l, pred_val) if is_poisson else 1.0 - norm_cdf((l - pred_val) / max(resid_sd, 1e-6))
        return calibrated_p_over(sport, market, l, pred_val, raw)

    def quote_for_side(q, q_side):
        fair = devig(q["odds"])
        return fair if q_side == side else 1.0 - fair

    def at_line(q, l):
        return q is not None and abs(float(q["line"]) - l) < 1e-6

    estimates = []
    used = []
    target_base = base_over(line)

    def adjusted_estimates(same_only):
        est, names = [], []
        for b, sd in books.items():
            if b == "bet365":
                continue
            a, c = sd.get(side), sd.get(opp)
            available = [(q, k) for q, k in ((a, side), (c, opp)) if q]
            if same_only:
                available = [(q, k) for q, k in available if at_line(q, line)]
            elif not available:
                continue
            if not available:
                continue
            if len(available) == 2 and at_line(c, float(a["line"])):
                ia = american_to_breakeven(a["odds"])
                ic = american_to_breakeven(c["odds"])
                l = float(a["line"])
                fair = ia / (ia + ic)
            else:
                q, k = min(available, key=lambda x: abs(float(x[0]["line"]) - line))
                l = float(q["line"])
                fair = quote_for_side(q, k)
            if abs(l - line) > 1e-6:
                if abs(l - line) > max(1.5 * float(resid_sd), 1.5):
                    continue
                delta = target_base - base_over(l)
                fair += delta if side == "over" else -delta
                fair = min(0.98, max(0.02, fair))
            est.append(fair)
            names.append(b)
        return est, names

    estimates, used = adjusted_estimates(True)
    if not estimates:
        estimates, used = adjusted_estimates(False)
    if not estimates:
        return out
    consensus = float(np.median(estimates))
    gap = consensus - devig(odds)
    out.update({
        "soft_line": bool(abs(gap) > SOFT_LINE_GAP),
        "soft_line_gap_pct": round(gap * 100.0, 2),
        "consensus_novig_prob": round(consensus * 100.0, 2),
        "consensus_books": used,
    })
    return out


def stake_pct_for(edge_prob_pct: float, has_catalyst: bool) -> float:
    """Tiered bankroll stake capped at 1-2%: <6%->1.0%, 6-9%->1.5%, >=9%->2.0%; catalyst +1 tier (max 2.0%)."""
    if edge_prob_pct < 6.0:
        tier = 0
    elif edge_prob_pct < 9.0:
        tier = 1
    else:
        tier = 2
    if has_catalyst:
        tier = min(2, tier + 1)
    return [1.0, 1.5, 2.0][tier]


def min_edge_for(sport: str, market: str, has_catalyst: bool) -> float:
    if (sport == "nba" and market == "AST") or (sport == "nhl" and market == "PTS"):
        return MIN_EDGE_HIGH_VAR
    return MIN_EDGE_CATALYST if has_catalyst else MIN_EDGE_BASE


_LIVE_MODEL_INPUTS = None


def evaluate_candidate(pdata: dict, pred_val: float, resid_sd: float, is_poisson: bool,
                       has_catalyst: bool, catalyst_text: str, extra: dict, catalyst_side: str = "OVER") -> dict | None:
    """
    Evaluate Over & Under across every available sportsbook for this player+market.
    Returns candidate dict if at least one book has a qualifying offer (so browser
    book-switching can dynamically re-rank), with full per-book pricing attached.
    """
    sport = pdata["sport"]
    market = pdata["market"]
    if _LIVE_MODEL_INPUTS is not None:
        _LIVE_MODEL_INPUTS.append({
            "pdata": pdata, "pred_val": float(pred_val), "resid_sd": float(resid_sd),
            "is_poisson": bool(is_poisson), "has_catalyst": bool(has_catalyst),
            "catalyst_text": catalyst_text, "extra": extra, "catalyst_side": catalyst_side,
        })
    # Evaluate each book's best side (catalyst applies only when side matches catalyst_side)
    book_offers = {}
    any_qualifies = False
    best_overall_score = -999.0
    best_side_overall = "OVER"

    for bname, sides in pdata["books"].items():
        best_for_book = None
        for side_key in ("over", "under"):
            s_obj = sides.get(side_key)
            if not s_obj:
                continue
            side_u = side_key.upper()
            side_has_cat = bool(has_catalyst and (side_u == catalyst_side))
            req_edge = min_edge_for(sport, market, side_has_cat)
            line = float(s_obj["line"])
            odds = int(s_obj["odds"])
            if is_poisson:
                p_over = poisson_sf(line, pred_val)
            else:
                p_over = 1.0 - norm_cdf((line - pred_val) / resid_sd)
            raw_win = p_over if side_key == "over" else (1.0 - p_over)
            cal_over = calibrated_p_over(sport, market, line, pred_val, p_over)
            cal_win = cal_over if side_key == "over" else (1.0 - cal_over)
            mkt_win, mkt_src = market_novig_for_side(pdata["books"], line, side_key, odds)
            w = LIVE_MODEL_WEIGHT
            p_win = w * cal_win + (1.0 - w) * mkt_win
            be = american_to_breakeven(odds)
            edge = p_win - be
            ev = calc_ev(p_win, odds)
            passes_juice = (odds >= MAX_JUICE)
            qualifies = passes_juice and (edge >= req_edge) and (ev > 0)
            rank_score = ev * (CATALYST_EV_MULT if side_has_cat else 1.0)
            offer = {
                "book": bname,
                "side": side_u,
                "line": line,
                "odds": odds,
                "breakeven": round(be * 100.0, 2),
                "model_prob": round(p_win * 100.0, 2),
                "raw_model_prob": round(raw_win * 100.0, 2),
                "calibrated_model_prob": round(cal_win * 100.0, 2),
                "market_novig_prob": round(mkt_win * 100.0, 2),
                "market_novig_source": mkt_src,
                "edge_prob": round(edge * 100.0, 2),
                "ev_pct": round(ev * 100.0, 2),
                "rank_score": round(rank_score * 100.0, 3),
                "passes_juice": passes_juice,
                "qualifies": qualifies,
                "has_catalyst": side_has_cat,
                "req_edge_pct": round(req_edge * 100.0, 1),
                "stake_pct": stake_pct_for(edge * 100.0, side_has_cat),
                "min_odds": minimum_odds_for(p_win, req_edge),
                "price_as_of_utc": s_obj.get("price_as_of_utc") or datetime.now(timezone.utc).isoformat(),
                "price_time_source": s_obj.get("price_time_source") or "fetch",
            }
            offer["price_as_of_et"] = fmt_et_time(offer["price_as_of_utc"])
            if bname == "bet365":
                offer.update(soft_line_check(pdata, side_key, line, odds, pred_val, resid_sd, is_poisson))
            if best_for_book is None or (
                (offer["qualifies"], offer["rank_score"]) > (best_for_book["qualifies"], best_for_book["rank_score"])
            ):
                best_for_book = offer
        if best_for_book:
            book_offers[bname] = best_for_book
            if best_for_book["qualifies"]:
                any_qualifies = True
            if best_for_book["rank_score"] > best_overall_score:
                best_overall_score = best_for_book["rank_score"]
                best_side_overall = best_for_book["side"]

    if not any_qualifies:
        return None

    return {
        "sport": sport,
        "player": pdata["player"],
        "norm_player": pdata["norm_player"],
        "pos": pdata["pos"],
        "team": pdata["team"],
        "opp": pdata["opp"],
        "matchup": pdata["matchup"],
        "event_id": pdata["event_id"],
        "start_utc": pdata["start_utc"],
        "start_et": fmt_et_time(pdata["start_utc"]),
        "game_date_et": pdata["game_date_et"],
        "market": market,
        "model_proj": round(pred_val, 2),
        "resid_sd": round(resid_sd, 2),
        "is_poisson": is_poisson,
        "has_catalyst": bool(has_catalyst and best_side_overall == catalyst_side),
        "catalyst_text": catalyst_text if (has_catalyst and best_side_overall == catalyst_side) else "",
        "catalyst_side": catalyst_side,
        "req_edge_pct": round(min_edge_for(sport, market, bool(has_catalyst and best_side_overall == catalyst_side)) * 100.0, 1),
        "best_side": best_side_overall,
        "extra": extra,
        "books": book_offers,
    }



def _recent_form_tables() -> dict:
    out = {}
    try:
        nba = pd.read_csv(RESEARCH_DATA_DIR / "nba_gamelogs_2026.csv")
        nba = nba[nba["dnp"] == 0].copy()
        nba["key"] = nba["player_name"].map(norm_name)
        nba = nba.sort_values(["key", "date"])
        out["nba"] = {k: g for k, g in nba.groupby("key")}
    except Exception as e:
        print(f"[WARN] NBA form table: {e}")
        out["nba"] = {}
    try:
        nhl = pd.read_csv(RESEARCH_DATA_DIR / "nhl_gamelogs_2026.csv")
        nhl["key"] = nhl["player_name"].map(abbrev_key)
        nhl = nhl.sort_values(["key", "date"])
        out["nhl"] = {k: g for k, g in nhl.groupby("key")}
    except Exception as e:
        print(f"[WARN] NHL form table: {e}")
        out["nhl"] = {}
    return out


def review_large_edges(candidates: list) -> list:
    # Post-calibration edge > 12% is treated as a likely stale-data flag.
    # Re-check last-5 minutes/role and role-split production. Exclude when a role
    # difference explains the model-vs-line gap; otherwise keep with a verify warning.
    forms = _recent_form_tables()
    stat_col = {("nba", "PTS"): "pts", ("nba", "REB"): "reb", ("nba", "AST"): "ast",
                ("nhl", "SOG"): "sog", ("nhl", "PTS"): "points"}
    min_col = {"nba": "min", "nhl": "toi"}
    kept = []
    for c in candidates:
        sport, market = c["sport"], c["market"]
        key = c["norm_player"] if sport == "nba" else abbrev_key(c["player"])
        g = forms.get(sport, {}).get(key)
        any_ok = False
        notes = []
        excluded_notes = []
        for bname, o in c["books"].items():
            o.setdefault("verify", False)
            o.setdefault("review_note", "")
            o.setdefault("excluded", False)
            if not o.get("qualifies"):
                continue
            if o["edge_prob"] < ROLE_REVIEW_EDGE_PCT:
                any_ok = True
                continue
            side = o["side"]
            reasons = []
            explained = False
            if g is None or len(g) < 5:
                reasons.append("insufficient game log to verify role")
            else:
                mc = min_col[sport]
                sc = stat_col[(sport, market)]
                season_min = float(g[mc].mean())
                l5 = g.tail(5)
                l5_min = float(l5[mc].mean())
                season_stat = float(g[sc].mean())
                l5_stat = float(l5[sc].mean())
                last = g.iloc[-1]
                role_bits = [f"min season {season_min:.1f} / L5 {l5_min:.1f} / last {float(last[mc]):.1f}",
                             f"{market} season {season_stat:.1f} / L5 {l5_stat:.1f}"]
                if sport == "nba" and "starter" in g.columns:
                    st = g[g["starter"] == 1]
                    bn = g[g["starter"] == 0]
                    role_bits.append(f"starter rate season {g['starter'].mean():.2f} / L5 {l5['starter'].mean():.2f}")
                    if len(st) >= 3 and len(bn) >= 3:
                        st_stat = float(st[sc].mean()); bn_stat = float(bn[sc].mean())
                        st_min = float(st[mc].mean()); bn_min = float(bn[mc].mean())
                        role_bits.append(f"{market} as starter {st_stat:.1f} ({st_min:.0f}m) vs bench {bn_stat:.1f} ({bn_min:.0f}m)")
                        line = float(o["line"])
                        # UNDER while the line sits at/above the player's starter-level production,
                        # and the model projects near the bench level -> book is pricing a bigger role.
                        if side == "UNDER" and line >= st_stat - 0.5 and c["model_proj"] <= (st_stat + bn_stat) / 2.0:
                            explained = True
                            reasons.append("line matches starter-role production; model projects bench-level role")
                        if side == "OVER" and line <= bn_stat + 0.5 and c["model_proj"] >= (st_stat + bn_stat) / 2.0 and l5["starter"].mean() < 0.4:
                            explained = True
                            reasons.append("line matches bench-role production; recent starts do not support model")
                # Minutes role shift in the last 5 games against the bet direction
                if side == "UNDER" and l5_min >= season_min + 4.0:
                    explained = True
                    reasons.append("L5 minutes up sharply vs season (bigger role)")
                if side == "OVER" and l5_min <= season_min - 4.0:
                    explained = True
                    reasons.append("L5 minutes down sharply vs season (smaller role)")
                # Recent production closer to the line than to the model -> stale model
                line = float(o["line"])
                if abs(l5_stat - line) + 0.25 < abs(l5_stat - c["model_proj"]) and abs(c["model_proj"] - line) >= 0.3 * max(1.0, abs(line)):
                    explained = True
                    reasons.append("L5 production is closer to the line than to the model projection")
                # Injury news that increases role contradicts an UNDER
                vac = float(c.get("extra", {}).get("vac_min", c.get("extra", {}).get("vac_toi", 0.0)) or 0.0)
                if side == "UNDER" and vac >= 30.0:
                    explained = True
                    reasons.append(f"{vac:.0f} vacated teammate minutes point to a larger role, contradicting the UNDER")
                reasons.append("; ".join(role_bits))
            if not explained and o["edge_prob"] <= STALE_EDGE_PCT:
                any_ok = True
                continue
            if explained:
                o["qualifies"] = False
                o["excluded"] = True
                o["review_note"] = "EXCLUDED (stale/role): " + " | ".join(reasons)
                excluded_notes.append(f"{bname}: {o['review_note']}")
            else:
                o["verify"] = True
                o["review_note"] = "VERIFY: post-calibration edge > 12% | " + " | ".join(reasons)
                notes.append(f"{bname}: {o['review_note']}")
                any_ok = True
        c["review_notes"] = notes
        c["excluded_notes"] = excluded_notes
        if any_ok:
            kept.append(c)
    return kept


def select_top5(candidates: list, allowed_books: list | None = None) -> list:
    """
    Apply strict qualification + correlation caps (<=1 per player, <=2 per game)
    and rank by EV * 1.25 (if catalyst) to pick up to TOP_K (5) bets.
    """
    scored = []
    for c in candidates:
        books_dict = c["books"]
        if allowed_books:
            pool = [books_dict[b] for b in allowed_books if b in books_dict and books_dict[b]["qualifies"]]
        else:
            pool = [v for v in books_dict.values() if v["qualifies"]]
        if not pool:
            continue
        # Prefer highest rank_score (EV * catalyst mult), tiebreak bet365
        pool.sort(key=lambda o: (o["rank_score"], 1 if o["book"] == "bet365" else 0), reverse=True)
        best = pool[0]
        scored.append((best["rank_score"], c, best))

    scored.sort(key=lambda t: t[0], reverse=True)

    picked = []
    player_cnt = {}
    game_cnt = {}
    for _, c, best in scored:
        pk = (c["sport"], c["norm_player"])
        gk = (c["sport"], c["matchup"])
        if player_cnt.get(pk, 0) >= MAX_PER_PLAYER:
            continue
        if game_cnt.get(gk, 0) >= MAX_PER_GAME:
            continue
        player_cnt[pk] = player_cnt.get(pk, 0) + 1
        game_cnt[gk] = game_cnt.get(gk, 0) + 1
        picked.append({
            **c,
            "active_offer": best,
            "rank": len(picked) + 1,
        })
        if len(picked) >= TOP_K:
            break
    return picked


# ==============================================================================
# PERSISTENT LEDGER, CLV CLOSE CAPTURE, AND BOXSCORE GRADING
# ==============================================================================
def load_log_rows() -> list[dict]:
    if not LOG_CSV.exists():
        return []
    with LOG_CSV.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def save_log_rows(rows: list[dict]):
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_CSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in LOG_FIELDS})


def make_prop_bet_id(date_str: str, sport: str, norm_player: str, market: str, side: str) -> str:
    return f"{date_str}|{sport}|{norm_player}|{market}|{side}"


def logged_minimum_odds(r: dict):
    if r.get("min_odds") not in (None, ""):
        return int(round(float(r["min_odds"])))
    req = min_edge_for(r["sport"], r["market"], r.get("catalyst") == "1")
    return minimum_odds_for(float(r["model_prob"]) / 100.0, req)


def drop_stale_pending_today(picks: list, feeds: dict, candidates: list | None = None) -> int:
    """Mark pregame pending picks pulled/moved when their line vanished or price worsened.
    Rows are retained for audit but never graded or counted. Started games are left for grading.
    """
    rows = load_log_rows()
    today = today_et_str()
    now = datetime.now(timezone.utc)
    cand_map = {(c["sport"], c["norm_player"], c["market"]): c for c in (candidates or [])}
    removed = 0
    for r in rows:
        if r.get("date") != today or r.get("result"):
            continue
        feed = feeds.get(r["sport"])
        if feed is None:
            continue
        key = (norm_name(r["player"]), r["market"])
        pdata = feed["grouped"].get(key)
        status = ""
        for g in feed.get("games", {}).values():
            if g.get("matchup") == r.get("matchup") and g.get("game_date_et") == r.get("date"):
                status = g.get("status", "")
                break
        if game_started(r.get("start_utc", ""), status, now):
            continue

        side = r["side"].lower()
        line = float(r["line"])
        sd = ((pdata or {}).get("books", {}).get(r["book"]) or {})
        quotes = sd.get("_quotes_" + side)
        if quotes is None:
            quotes = [sd[side]] if sd.get(side) else []
        matches = [q for q in quotes if abs(float(q["line"]) - line) < 1e-6]
        minimum = logged_minimum_odds(r)
        reason = ""
        if not matches:
            if quotes:
                moved = ", ".join(f"{float(q['line']):g} ({fmt_american(q['odds'])})" for q in quotes)
                reason = f"{r['book']} line moved from {line:g} to {moved}"
            elif sd.get("_quotes_over") or sd.get("_quotes_under"):
                # bet365 still lists this market, but only the other side (the feed usually
                # posts one side). That is a move, not a vanished line.
                other = "under" if side == "over" else "over"
                oq = sd.get("_quotes_" + other) or []
                shown = ", ".join(f"{other} {float(q['line']):g} ({fmt_american(q['odds'])})" for q in oq)
                reason = f"{r['book']} line moved from {side} {line:g}; now only {shown} posted"
            elif feed.get("truncated"):
                # Partial feed response: don't treat a missing line as pulled.
                reason = ""
            else:
                reason = f"{r['book']} line pulled from feed"
        else:
            current = max(matches, key=lambda q: int(q["odds"]))
            current_odds = int(current["odds"])
            if minimum is not None and current_odds < minimum:
                reason = f"{r['book']} moved to {fmt_american(current_odds)}, worse than minimum {fmt_american(minimum)}"
            elif candidates is not None:
                c = cand_map.get((r["sport"], key[0], r["market"]))
                o = (c or {}).get("books", {}).get(r["book"]) if c else None
                if o and o.get("side", "").lower() == side and abs(float(o["line"]) - line) < 1e-6:
                    if o.get("excluded"):
                        reason = "Removed after role review: " + str(o.get("review_note") or "role difference")
                    elif not o.get("qualifies"):
                        m = o.get("min_odds")
                        reason = f"{r['book']} at {fmt_american(current_odds)} no longer meets updated gate"
                        if m is not None:
                            reason += f" (minimum {fmt_american(m)})"

        if reason:
            if minimum is not None and not r.get("min_odds"):
                r["min_odds"] = str(minimum)
            r["result"] = PULLED_RESULT
            r["net_units"] = ""
            r["pulled_at_utc"] = now.isoformat()
            r["pulled_reason"] = reason
            removed += 1
            print(f"[Props] pulled/moved: {r['player']} {r['side']} {r['line']} {r['market']} — {reason}")
        elif minimum is not None and not r.get("min_odds"):
            r["min_odds"] = str(minimum)
    if rows:
        save_log_rows(rows)
    return removed


def append_picks_to_log(picks: list) -> int:
    rows = load_log_rows()
    # A withdrawn pick may be logged again as a new entry if it later qualifies again.
    existing = {r["bet_id"] for r in rows if r.get("result") != PULLED_RESULT}
    now_utc = datetime.now(timezone.utc).isoformat()
    added = 0
    for p in picks:
        o = p["active_offer"]
        bid = make_prop_bet_id(p["game_date_et"], p["sport"], p["norm_player"], p["market"], o["side"])
        if bid in existing:
            for r in rows:
                if r["bet_id"] == bid and not r.get("result"):
                    if game_started(r.get("start_utc", "")):
                        continue
                    if not r.get("first_line"):
                        r["first_line"] = r["line"]
                    if not r.get("first_odds"):
                        r["first_odds"] = r["open_odds"]
                    r.update({
                        "min_odds": "" if o.get("min_odds") is None else str(o["min_odds"]),
                        "price_as_of_utc": o.get("price_as_of_utc", ""),
                        "line": str(o["line"]), "book": o["book"], "open_odds": str(o["odds"]),
                        "open_prob": f"{o['breakeven']:.2f}", "model_prob": f"{o['model_prob']:.2f}",
                        "edge_prob": f"{o['edge_prob']:.2f}", "ev_pct": f"{o['ev_pct']:.2f}",
                        "model_proj": str(p["model_proj"]),
                        "catalyst": "1" if o.get("has_catalyst") else "0",
                        "catalyst_text": p["catalyst_text"] if o.get("has_catalyst") else "",
                        "units": f"{o.get('stake_pct', stake_pct_for(o['edge_prob'], bool(o.get('has_catalyst')))):.1f}",
                    })
            continue
        rows.append({
            "bet_id": bid,
            "date": p["game_date_et"],
            "sport": p["sport"],
            "player": p["player"],
            "team": p["team"],
            "opp": p["opp"],
            "matchup": p["matchup"],
            "start_utc": p["start_utc"],
            "market": p["market"],
            "side": o["side"],
            "line": str(o["line"]),
            "book": o["book"],
            "open_odds": str(o["odds"]),
            "open_prob": f"{o['breakeven']:.2f}",
            "model_prob": f"{o['model_prob']:.2f}",
            "edge_prob": f"{o['edge_prob']:.2f}",
            "ev_pct": f"{o['ev_pct']:.2f}",
            "model_proj": str(p["model_proj"]),
            "catalyst": "1" if o.get("has_catalyst") else "0",
            "catalyst_text": p["catalyst_text"] if o.get("has_catalyst") else "",
            "units": f"{o.get('stake_pct', stake_pct_for(o['edge_prob'], bool(o.get('has_catalyst')))):.1f}",
            "close_line": "",
            "close_odds": "",
            "close_prob": "",
            "clv_prob_pp": "",
            "clv_cents": "",
            "close_captured_at_utc": "",
            "actual": "",
            "result": "",
            "net_units": "",
            "graded_at_utc": "",
            "logged_at_utc": now_utc,
            "min_odds": "" if o.get("min_odds") is None else str(o["min_odds"]),
            "price_as_of_utc": o.get("price_as_of_utc", ""),
            "pulled_at_utc": "",
            "pulled_reason": "",
            "first_line": str(o["line"]),
            "first_odds": str(o["odds"]),
            "close_source": "",
        })
        existing.add(bid)
        added += 1
    save_log_rows(rows)
    return added


def _close_row_open(r: dict) -> bool:
    # Capture CLV for pending picks and for picks later marked pulled/moved.
    return (not r.get("result")) or r.get("result") == PULLED_RESULT


def _in_close_window(r: dict, now_utc: datetime) -> bool:
    start_dt = parse_utc(r.get("start_utc", ""))
    if not start_dt:
        return False
    mins_to_start = (start_dt - now_utc).total_seconds() / 60.0
    if mins_to_start > 40.0:
        return False
    if mins_to_start < -45.0 and r.get("close_odds"):
        return False
    return True


def resolve_close_quote(pdata: dict | None, book: str, side: str, line: float):
    """Return (close_line, close_odds, source) using bet365, other-side, then consensus."""
    side_l = side.lower()
    opp = "under" if side_l == "over" else "over"
    books = (pdata or {}).get("books") or {}
    b365 = books.get("bet365") or {}
    exact = b365.get(side_l)
    if exact and abs(float(exact["line"]) - float(line)) < 1e-6:
        return float(exact["line"]), int(exact["odds"]), "bet365"
    other = b365.get(opp)
    if other:
        p_ours = max(0.02, min(0.98, 1.0 - american_to_breakeven(int(other["odds"]))))
        return float(other["line"]), probability_to_american(p_ours), "bet365_other_side"
    quotes = []
    for b in CONSENSUS_BOOKS:
        q = (books.get(b) or {}).get(side_l)
        if q and abs(float(q["line"]) - float(line)) < 1e-6:
            quotes.append(int(q["odds"]))
    if quotes:
        quotes.sort()
        return float(line), int(quotes[len(quotes) // 2]), "consensus"
    own = (books.get(book) or {}).get(side_l)
    if own:
        return float(own["line"]), int(own["odds"]), book
    return None


def _write_close(r: dict, c_line: float, c_odds: int, source: str, now_utc: datetime) -> None:
    c_prob = american_to_breakeven(c_odds) * 100.0
    o_prob = float(r["open_prob"])
    o_line = float(r["line"])
    line_delta = (c_line - o_line) if r["side"] == "OVER" else (o_line - c_line)
    clv_pp = (c_prob - o_prob) + (line_delta * 4.0)
    clv_cents = int(round(c_odds - int(float(r["open_odds"])))) if abs(c_line - o_line) < 1e-6 else int(round(clv_pp * 4.0))
    r["close_line"] = str(c_line)
    r["close_odds"] = str(c_odds)
    r["close_prob"] = f"{c_prob:.2f}"
    r["clv_prob_pp"] = f"{clv_pp:.2f}"
    r["clv_cents"] = str(clv_cents)
    r["close_captured_at_utc"] = now_utc.isoformat()
    r["close_source"] = source


def capture_closing_lines() -> int:
    """
    Capture closing lines from 40 min before tip through 45 min after start.
    Includes pulled/moved rows, which previously blocked every Dec 30 capture.
    """
    rows = load_log_rows()
    if not rows:
        return 0
    now_utc = datetime.now(timezone.utc)

    pending = [r for r in rows if _close_row_open(r) and _in_close_window(r, now_utc)]
    need_nba = any(r["sport"] == "nba" for r in pending)
    need_nhl = any(r["sport"] == "nhl" for r in pending)
    live = {}
    if need_nba:
        try:
            live["nba"] = fetch_an_props(4, "nba")["grouped"]
        except Exception as e:
            print(f"[WARN] CLV fetch NBA failed: {e}")
    if need_nhl:
        try:
            live["nhl"] = fetch_an_props(3, "nhl")["grouped"]
        except Exception as e:
            print(f"[WARN] CLV fetch NHL failed: {e}")

    updated = 0
    for r in rows:
        if not _close_row_open(r) or not _in_close_window(r, now_utc):
            continue
        start_dt = parse_utc(r.get("start_utc", ""))
        mins_to_start = (start_dt - now_utc).total_seconds() / 60.0
        if mins_to_start < -10.0 and r.get("close_odds"):
            continue
        player_key = abbrev_key(r["player"]) if r["sport"] == "nhl" else norm_name(r["player"])
        # NBA grouped keys use norm_name; NHL uses norm_name too in fetch_an_props.
        pdata = (live.get(r["sport"]) or {}).get((norm_name(r["player"]), r["market"]))
        if pdata is None and r["sport"] == "nhl":
            pdata = (live.get(r["sport"]) or {}).get((player_key, r["market"]))
        resolved = resolve_close_quote(pdata, r["book"], r["side"], float(r["line"]))
        source = None
        if resolved:
            c_line, c_odds, source = resolved
        elif mins_to_start <= 0 and not r.get("close_odds"):
            # Game started and the live board no longer has a usable quote.
            c_line = float(r.get("line") or 0)
            c_odds = int(float(r.get("open_odds") or 0))
            source = "last_logged"
        else:
            continue
        _write_close(r, c_line, c_odds, source, now_utc)
        updated += 1

    if updated:
        save_log_rows(rows)
    return updated


def grade_prop_log() -> int:
    """
    Grade any ungraded prop bets from completed games using ESPN NBA summary / NHL api-web boxscore.
    Idempotent: only touches rows where result == "".
    """
    rows = load_log_rows()
    if not rows:
        return 0
    ungraded = [r for r in rows if not r.get("result")]
    if not ungraded:
        return 0

    now_et_date = today_et_str()
    nba_dates = sorted({r["date"] for r in ungraded if r["sport"] == "nba" and r["date"] <= now_et_date})
    nhl_dates = sorted({r["date"] for r in ungraded if r["sport"] == "nhl" and r["date"] <= now_et_date})

    # Build (sport, date, norm_player) -> { PTS, REB, AST, SOG }
    actuals = {}

    for dstr in nba_dates:
        ymd = dstr.replace("-", "")
        try:
            sb = http_get_json(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={ymd}", timeout=15)
            for ev in sb.get("events", []):
                if not ev.get("status", {}).get("type", {}).get("completed"):
                    continue
                gid = ev.get("id")
                summ = http_get_json(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={gid}", timeout=15)
                for pb in summ.get("boxscore", {}).get("players", []):
                    for sg in pb.get("statistics", []):
                        labels = sg.get("labels", [])
                        idx = {lb: i for i, lb in enumerate(labels)}
                        for ath in sg.get("athletes", []):
                            nm = norm_name((ath.get("athlete") or {}).get("displayName", ""))
                            vals = ath.get("stats", [])
                            if ath.get("didNotPlay") or not vals:
                                actuals[("nba", dstr, nm)] = {"DNP": True}
                                continue
                            def gv(k):
                                i = idx.get(k)
                                return float(vals[i]) if (i is not None and i < len(vals)) else 0.0
                            actuals[("nba", dstr, nm)] = {
                                "PTS": gv("PTS"), "REB": gv("REB"), "AST": gv("AST"), "DNP": False
                            }
        except Exception as e:
            print(f"[WARN] Grade NBA props {dstr}: {e}")

    for dstr in nhl_dates:
        try:
            sc = http_get_json(f"https://api-web.nhle.com/v1/score/{dstr}", timeout=15)
            for g in sc.get("games", []):
                if g.get("gameState") not in ("FINAL", "OFF"):
                    continue
                gid = g.get("id")
                box = http_get_json(f"https://api-web.nhle.com/v1/gamecenter/{gid}/boxscore", timeout=15)
                pbg = box.get("playerByGameStats", {})
                for sk in ("awayTeam", "homeTeam"):
                    so = pbg.get(sk, {})
                    for gk in ("forwards", "defense"):
                        for pl in so.get(gk, []):
                            nm = abbrev_key((pl.get("name") or {}).get("default", ""))
                            actuals[("nhl", dstr, nm)] = {
                                "SOG": float(pl.get("sog", 0) or 0),
                                "PTS": float(pl.get("points", 0) or 0),
                                "DNP": False,
                            }
        except Exception as e:
            print(f"[WARN] Grade NHL props {dstr}: {e}")

    graded_cnt = 0
    now_utc = datetime.now(timezone.utc).isoformat()
    for r in rows:
        if r.get("result"):
            continue
        pkey = abbrev_key(r["player"]) if r["sport"] == "nhl" else norm_name(r["player"])
        act_map = actuals.get((r["sport"], r["date"], pkey))
        if not act_map:
            continue
        if act_map.get("DNP"):
            r["actual"] = "DNP"
            r["result"] = "P"
            r["net_units"] = "0.00"
            r["graded_at_utc"] = now_utc
            graded_cnt += 1
            continue
        val = act_map.get(r["market"])
        if val is None:
            continue
        line = float(r["line"])
        odds = float(r["open_odds"])
        units = float(r.get("units") or 1.0)
        if abs(val - line) < 1e-9:
            res = "P"
            net = 0.0
        elif (r["side"] == "OVER" and val > line) or (r["side"] == "UNDER" and val < line):
            res = "W"
            net = units * (american_to_decimal(odds) - 1.0)
        else:
            res = "L"
            net = -units
        r["actual"] = f"{val:g}"
        r["result"] = res
        r["net_units"] = f"{net:.3f}"
        r["graded_at_utc"] = now_utc
        graded_cnt += 1

    if graded_cnt:
        save_log_rows(rows)
    return graded_cnt



RESULTS_JSON = DATA_DIR / "results.json"
PICKS_HISTORY_JSON = DATA_DIR / "picks_history.json"


def _pick_group_key(r: dict) -> tuple:
    return (r["date"], r["sport"], norm_name(r["player"]), r["market"], r["side"])


def dedupe_logged_picks(rows: list[dict]) -> list[dict]:
    """One entry per day + player + market + side, using the line/odds when FIRST shown."""
    groups = {}
    for r in rows:
        groups.setdefault(_pick_group_key(r), []).append(r)
    out = []
    for key, grp in groups.items():
        grp = sorted(grp, key=lambda x: x.get("logged_at_utc") or "")
        first = grp[0]
        e = dict(first)
        if first.get("first_line"):
            e["line"] = first["first_line"]
        if first.get("first_odds"):
            e["open_odds"] = first["first_odds"]
        for g in grp:
            if g.get("actual") and not e.get("actual"):
                e["actual"] = g["actual"]
        for g in reversed(grp):
            if g.get("close_odds"):
                for k in ("close_line", "close_odds", "close_prob", "close_captured_at_utc", "close_source"):
                    e[k] = g.get(k, "")
                break
        e["entries"] = len(grp)
        e["lines_seen"] = sorted({g["line"] for g in grp}, key=lambda x: float(x))
        e["pulled_status"] = "pulled/moved" if any(g.get("result") == PULLED_RESULT for g in grp) else ""
        e["pulled_reasons"] = [g["pulled_reason"] for g in grp if g.get("result") == PULLED_RESULT and g.get("pulled_reason")]
        e["first_shown_utc"] = first.get("logged_at_utc", "")
        out.append(e)
    out.sort(key=lambda e: (e["date"], e["first_shown_utc"]))
    return out


def grade_at_line(e: dict) -> tuple:
    """Return (result, net_units) for a deduped pick at its first-shown line and odds."""
    actual = e.get("actual", "")
    if not actual:
        return "", ""
    if actual == "DNP":
        return "P", "0.00"
    try:
        val = float(actual)
        line = float(e["line"])
        odds = float(e["open_odds"])
        units = float(e.get("units") or 1.0)
    except Exception:
        return "", ""
    if abs(val - line) < 1e-9:
        return "P", "0.00"
    if (e["side"] == "OVER" and val > line) or (e["side"] == "UNDER" and val < line):
        return "W", f"{units * (american_to_decimal(odds) - 1.0):.3f}"
    return "L", f"{-units:.3f}"


def _clv_for(e: dict):
    if not e.get("close_odds"):
        return None
    try:
        c_line = float(e["close_line"])
        c_odds = int(float(e["close_odds"]))
        o_line = float(e["line"])
        o_odds = int(float(e["open_odds"]))
    except Exception:
        return None
    c_prob = american_to_breakeven(c_odds) * 100.0
    o_prob = american_to_breakeven(o_odds) * 100.0
    line_delta = (c_line - o_line) if e["side"] == "OVER" else (o_line - c_line)
    return round((c_prob - o_prob) + line_delta * 4.0, 2)


def fetch_final_actuals(rows: list[dict]) -> dict:
    """(sport, date, key) -> stats for completed games on logged dates."""
    today = today_et_str()
    actuals = {}
    nba_dates = sorted({r["date"] for r in rows if r["sport"] == "nba" and r["date"] <= today})
    nhl_dates = sorted({r["date"] for r in rows if r["sport"] == "nhl" and r["date"] <= today})
    for dstr in nba_dates:
        try:
            sb = http_get_json(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={dstr.replace('-', '')}", timeout=15)
            for ev in sb.get("events", []):
                if not ev.get("status", {}).get("type", {}).get("completed"):
                    continue
                summ = http_get_json(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={ev.get('id')}", timeout=15)
                for pb in summ.get("boxscore", {}).get("players", []):
                    for sg in pb.get("statistics", []):
                        idx = {lb: i for i, lb in enumerate(sg.get("labels", []))}
                        for ath in sg.get("athletes", []):
                            nm = norm_name((ath.get("athlete") or {}).get("displayName", ""))
                            vals = ath.get("stats", [])
                            if ath.get("didNotPlay") or not vals:
                                actuals[("nba", dstr, nm)] = {"DNP": True}
                                continue
                            def gv(k, idx=idx, vals=vals):
                                i = idx.get(k)
                                return float(vals[i]) if (i is not None and i < len(vals)) else 0.0
                            actuals[("nba", dstr, nm)] = {"PTS": gv("PTS"), "REB": gv("REB"), "AST": gv("AST"), "DNP": False}
        except Exception as e:
            print(f"[WARN] Results NBA {dstr}: {e}")
    for dstr in nhl_dates:
        try:
            sc = http_get_json(f"https://api-web.nhle.com/v1/score/{dstr}", timeout=15)
            for g in sc.get("games", []):
                if g.get("gameState") not in ("FINAL", "OFF"):
                    continue
                box = http_get_json(f"https://api-web.nhle.com/v1/gamecenter/{g.get('id')}/boxscore", timeout=15)
                pbg = box.get("playerByGameStats", {})
                for sk in ("awayTeam", "homeTeam"):
                    so = pbg.get(sk, {})
                    for gk in ("forwards", "defense"):
                        for pl in so.get(gk, []):
                            nm = abbrev_key((pl.get("name") or {}).get("default", ""))
                            actuals[("nhl", dstr, nm)] = {"SOG": float(pl.get("sog", 0) or 0),
                                                          "PTS": float(pl.get("points", 0) or 0), "DNP": False}
        except Exception as e:
            print(f"[WARN] Results NHL {dstr}: {e}")
    return actuals


def record_actuals_for_all(rows: list[dict]) -> int:
    """Fill actual for every logged entry whose game is final, pulled/moved included."""
    todo = [r for r in rows if not r.get("actual")]
    if not todo:
        return 0
    actuals = fetch_final_actuals(todo)
    n = 0
    for r in rows:
        if r.get("actual"):
            continue
        pkey = abbrev_key(r["player"]) if r["sport"] == "nhl" else norm_name(r["player"])
        a = actuals.get((r["sport"], r["date"], pkey))
        if not a:
            continue
        if a.get("DNP"):
            r["actual"] = "DNP"
            n += 1
            continue
        v = a.get(r["market"])
        if v is None:
            continue
        r["actual"] = f"{v:g}"
        n += 1
    return n


def write_results_and_history(rows: list[dict]):
    """Publish final stats for every logged player/market and per-day pick history."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    res = {}
    for r in rows:
        if not r.get("actual"):
            continue
        k = "|".join([r["date"], r["sport"], norm_name(r["player"]), r["market"]])
        res[k] = {
            "date": r["date"], "sport": r["sport"], "player": r["player"],
            "norm_player": norm_name(r["player"]), "market": r["market"],
            "actual": "DNP" if r["actual"] == "DNP" else float(r["actual"]),
            "dnp": r["actual"] == "DNP",
        }
    RESULTS_JSON.write_text(json.dumps({"generatedAtUtc": now, "results": res}, indent=1), encoding="utf-8")

    days = {}
    for e in dedupe_logged_picks(rows):
        result, net = grade_at_line(e)
        item = {
            "bet_id": e["bet_id"], "date": e["date"], "sport": e["sport"], "player": e["player"],
            "norm_player": norm_name(e["player"]), "team": e.get("team", ""), "opp": e.get("opp", ""),
            "matchup": e.get("matchup", ""), "start_utc": e.get("start_utc", ""),
            "market": e["market"], "side": e["side"], "book": e["book"],
            "line": float(e["line"]), "open_odds": int(float(e["open_odds"])),
            "units": float(e.get("units") or 1.0),
            "model_prob": e.get("model_prob", ""), "edge_prob": e.get("edge_prob", ""),
            "catalyst": e.get("catalyst", "0"), "catalyst_text": e.get("catalyst_text", ""),
            "min_odds": e.get("min_odds", ""),
            "first_shown_utc": e["first_shown_utc"],
            "entries": e["entries"], "lines_seen": e["lines_seen"],
            "pulled_status": e["pulled_status"], "pulled_reasons": e["pulled_reasons"],
            "actual": e.get("actual", ""),
            "result": result, "net_units": net,
            "close_line": e.get("close_line", ""), "close_odds": e.get("close_odds", ""),
            "clv_prob_pp": _clv_for(e),
        }
        days.setdefault(e["date"], {"date": e["date"], "picks": []})["picks"].append(item)
    for d in days.values():
        graded = [p for p in d["picks"] if p["result"] in ("W", "L", "P")]
        risked = sum(p["units"] for p in graded if p["result"] != "P")
        net = sum(float(p["net_units"]) for p in graded)
        d["summary"] = {
            "picks": len(d["picks"]),
            "w": sum(p["result"] == "W" for p in graded),
            "l": sum(p["result"] == "L" for p in graded),
            "p": sum(p["result"] == "P" for p in graded),
            "pending": len(d["picks"]) - len(graded),
            "net_units": round(net, 3),
            "risked_units": round(risked, 2),
            "roi": round(net / risked * 100.0, 2) if risked else None,
        }
    PICKS_HISTORY_JSON.write_text(json.dumps({
        "generatedAtUtc": now,
        "dates": sorted(days),
        "days": dict(sorted(days.items())),
    }, indent=1), encoding="utf-8")
    print(f"[Props] Wrote data/results.json ({len(res)} stats) and data/picks_history.json ({len(days)} days)")


def build_clv_summary(rows: list[dict]) -> dict:
    def empty_bucket():
        return {"bets": 0, "w": 0, "l": 0, "p": 0, "risked": 0.0, "net": 0.0, "roi": None}

    def add_to_bucket(b, res, u, net):
        b["bets"] += 1
        if res == "W":
            b["w"] += 1
        elif res == "L":
            b["l"] += 1
        else:
            b["p"] += 1
        b["risked"] = round(b["risked"] + u, 2)
        b["net"] = round(b["net"] + net, 3)
        b["roi"] = round((b["net"] / b["risked"]) * 100.0, 2) if b["risked"] > 0 else None

    overall = empty_bucket()
    by_sport = {}
    by_market = {}
    by_date = {}
    by_catalyst = {"Catalyst": empty_bucket(), "Standard": empty_bucket()}

    clv_vals = []
    beat_close = 0
    pending_cnt = 0

    pulled_cnt = 0
    # Count each pick once per day (player + market + side) at its first-shown line and odds.
    # "pulled/moved" is informational only; it does not exclude a pick that was shown.
    deduped = dedupe_logged_picks(rows)
    display_rows = []
    for r in deduped:
        if r.get("pulled_status"):
            pulled_cnt += 1
        cv = _clv_for(r)
        if cv is not None:
            clv_vals.append(cv)
            if cv > 0:
                beat_close += 1
        res, net_s = grade_at_line(r)
        if not res and r.get("result") in ("W", "L", "P"):
            res, net_s = r["result"], r.get("net_units") or "0"
        shown = dict(r)
        shown["status"] = r.get("pulled_status", "")
        shown["result"] = res
        shown["net_units"] = net_s
        shown["clv_prob_pp"] = "" if cv is None else f"{cv:.2f}"
        display_rows.append(shown)
        if res not in ("W", "L", "P"):
            pending_cnt += 1
            continue
        u = float(r.get("units") or 1.0)
        net = float(net_s or 0.0)
        add_to_bucket(overall, res, u, net)
        sp_k = r["sport"].upper()
        mk_k = f"{sp_k} {r['market']}"
        dt_k = r["date"]
        cat_k = "Catalyst" if r.get("catalyst") == "1" else "Standard"
        by_sport.setdefault(sp_k, empty_bucket())
        by_market.setdefault(mk_k, empty_bucket())
        by_date.setdefault(dt_k, empty_bucket())
        add_to_bucket(by_sport[sp_k], res, u, net)
        add_to_bucket(by_market[mk_k], res, u, net)
        add_to_bucket(by_date[dt_k], res, u, net)
        add_to_bucket(by_catalyst[cat_k], res, u, net)

    avg_clv = round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    beat_pct = round((beat_close / len(clv_vals)) * 100.0, 1) if clv_vals else None
    overall["avg_clv"] = avg_clv

    return {
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "unitPctBankroll": UNIT_PCT_BANKROLL,
        "totalLogged": len(deduped),
        "loggedEntries": len(rows),
        "pending": pending_cnt,
        "pulled": pulled_cnt,
        "clv": {
            "captured": len(clv_vals),
            "avgClvProbPp": avg_clv,
            "beatCloseCount": beat_close,
            "beatClosePct": beat_pct,
        },
        "overall": overall,
        "by_sport": by_sport,
        "by_market": by_market,
        "by_date": dict(sorted(by_date.items(), reverse=True)),
        "by_catalyst": by_catalyst,
        "bets": list(reversed(display_rows[-200:])),
        "pulledBets": list(reversed([r for r in rows if r.get("result") == PULLED_RESULT][-100:])),
    }


def push_props_to_hf(repo_id: str = "therealeg/sports-betting-bot"):
    import base64
    token = os.environ.get("HF_TOKEN")
    if not token:
        raise RuntimeError(
            "HF_TOKEN is missing. Add a GitHub Actions repository secret named HF_TOKEN "
            "with a Hugging Face write token for therealeg/sports-betting-bot."
        )
    lines = [json.dumps({"key": "header", "value": {"summary": "Update Top 5 props & CLV summary"}})]
    for fname in ("data/live_model.json", "data/top5_props.json", "data/clv_summary.json", "data/results.json", "data/picks_history.json"):
        fpath = ROOT / fname
        if fpath.exists():
            b64 = base64.b64encode(fpath.read_bytes()).decode("ascii")
            lines.append(json.dumps({"key": "file", "value": {"content": b64, "path": fname, "encoding": "base64"}}))
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    req = urllib.request.Request(
        f"https://huggingface.co/api/spaces/{repo_id}/commit/main",
        data=payload,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/x-ndjson"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read().decode("utf-8"))
    print(f"Pushed props JSONs -> {repo_id} (commit: {resp.get('commitOid', '')[:8]})")


def _json_default(v):
    if isinstance(v, np.generic):
        return v.item()
    if isinstance(v, np.ndarray):
        return v.tolist()
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serializable")


def build_live_model(inputs: list, reviewed: list, generated_at: str) -> dict:
    """Export every modeled player/market, including those that did not qualify at snapshot time."""
    forms = _recent_form_tables()
    stat_col = {("nba", "PTS"): "pts", ("nba", "REB"): "reb", ("nba", "AST"): "ast",
                ("nhl", "SOG"): "sog", ("nhl", "PTS"): "points"}
    min_col = {"nba": "min", "nhl": "toi"}
    reviewed_map = {(c["sport"], c["norm_player"], c["market"]): c for c in reviewed}
    players = []
    for item in inputs:
        d = item["pdata"]
        sport, market = d["sport"], d["market"]
        key = d["norm_player"] if sport == "nba" else abbrev_key(d["player"])
        g = forms.get(sport, {}).get(key)
        role = None
        if g is not None and len(g) >= 5:
            mc, sc = min_col[sport], stat_col[(sport, market)]
            l5 = g.tail(5)
            last = g.iloc[-1]
            season_min, l5_min = float(g[mc].mean()), float(l5[mc].mean())
            season_stat, l5_stat = float(g[sc].mean()), float(l5[sc].mean())
            bits = [f"min season {season_min:.1f} / L5 {l5_min:.1f} / last {float(last[mc]):.1f}",
                    f"{market} season {season_stat:.1f} / L5 {l5_stat:.1f}"]
            role = {"season_min": season_min, "l5_min": l5_min, "l5_stat": l5_stat}
            if sport == "nba" and "starter" in g.columns:
                st = g[g["starter"] == 1]
                bn = g[g["starter"] == 0]
                bits.append(f"starter rate season {g['starter'].mean():.2f} / L5 {l5['starter'].mean():.2f}")
                if len(st) >= 3 and len(bn) >= 3:
                    st_stat, bn_stat = float(st[sc].mean()), float(bn[sc].mean())
                    st_min, bn_min = float(st[mc].mean()), float(bn[mc].mean())
                    bits.append(f"{market} as starter {st_stat:.1f} ({st_min:.0f}m) vs bench {bn_stat:.1f} ({bn_min:.0f}m)")
                    role.update({"st_stat": st_stat, "bn_stat": bn_stat})
                role["l5_starter"] = float(l5["starter"].mean())
            role["summary"] = "; ".join(bits)
        extra = item["extra"]
        vac = float(extra.get("vac_min", extra.get("vac_toi", 0.0)) or 0.0)
        old = reviewed_map.get((sport, d["norm_player"], market), {})
        snapshot_flags = {}
        for b, o in old.get("books", {}).items():
            snapshot_flags[b] = {
                "side": o["side"], "line": o["line"],
                "excluded": bool(o.get("excluded")), "verify": bool(o.get("verify")),
                "review_note": o.get("review_note", ""),
            }
        players.append({
            **{k: d[k] for k in ("sport", "player", "norm_player", "pos", "team", "opp", "matchup",
                                 "event_id", "start_utc", "game_date_et", "market")},
            "start_et": fmt_et_time(d["start_utc"]),
            "pred_val": item["pred_val"],
            "model_proj": round(item["pred_val"], 2),
            "resid_sd": item["resid_sd"],
            "is_poisson": item["is_poisson"],
            "has_catalyst": item["has_catalyst"],
            "catalyst_text": item["catalyst_text"],
            "catalyst_side": item["catalyst_side"],
            "gates": {
                side.upper(): min_edge_for(sport, market, bool(item["has_catalyst"] and side.upper() == item["catalyst_side"]))
                for side in ("over", "under")
            },
            "role": role,
            "vacated": vac,
            "vacated_reason": f"{vac:.0f} vacated teammate minutes point to a larger role, contradicting the UNDER",
            "snapshot_flags": snapshot_flags,
            "extra": extra,
        })

    markets = {}
    for k, v in load_calibration().get("markets", {}).items():
        markets[k] = {"resid_model": [float(x) for x in v["resid_model"]], "platt": [float(x) for x in v["platt"]]}

    aliases = {"nba": {}, "nhl": {}}
    # Derive the alias table directly from the functions by inspecting their source dictionaries.
    import ast, inspect
    for sport, fn in (("nba", norm_team_nba), ("nhl", norm_team_nhl)):
        tree = ast.parse(inspect.getsource(fn))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                aliases[sport] = ast.literal_eval(node)

    # Compact league-wide player baselines for browser-side stale-day fallback
    # (when the server model is from yesterday and the user opens the page before the next cron run).
    fallback_baselines = {}
    default_sd = {("nba", "PTS"): 6.2, ("nba", "REB"): 2.9, ("nba", "AST"): 2.3, ("nhl", "SOG"): 1.0, ("nhl", "PTS"): 1.0}
    for sp, mkt in (("nba", "PTS"), ("nba", "REB"), ("nba", "AST"), ("nhl", "SOG"), ("nhl", "PTS")):
        cal_res = markets.get(f"{sp}_{mkt}", {}).get("resid_model")
        if cal_res and len(cal_res) >= 20 and sp == "nba":
            default_sd[(sp, mkt)] = round(float(np.std(cal_res)), 3)
    for sp in ("nba", "nhl"):
        mc = min_col[sp]
        mkts = ("PTS", "REB", "AST") if sp == "nba" else ("SOG", "PTS")
        min_floor = 18.0 if sp == "nba" else 13.0
        for pkey, g in forms.get(sp, {}).items():
            if g is None or len(g) < 5:
                continue
            season_min = float(g[mc].mean())
            if season_min < min_floor:
                continue
            l10 = g.tail(10)
            l5 = g.tail(5)
            l5_min = float(l5[mc].mean())
            for mkt in mkts:
                sc = stat_col[(sp, mkt)]
                if sc not in g.columns:
                    continue
                s_val = float(g[sc].mean())
                l10_val = float(l10[sc].mean())
                l5_val = float(l5[sc].mean())
                pred = 0.45 * s_val + 0.35 * l10_val + 0.20 * l5_val
                if sp == "nba":
                    tier = STAR_USAGE_TIER.get((sp, mkt))
                    if tier is not None and pred >= tier:
                        pred += STAR_BIAS_LIFT.get((sp, mkt), 0.0)
                pred = max(0.08, pred)
                role_obj = {
                    "season_min": round(season_min, 2),
                    "l5_min": round(l5_min, 2),
                    "l5_stat": round(l5_val, 2),
                    "summary": f"min season {season_min:.1f} / L5 {l5_min:.1f}; {mkt} season {s_val:.1f} / L5 {l5_val:.1f}",
                }
                if sp == "nba" and "starter" in g.columns:
                    role_obj["l5_starter"] = round(float(l5["starter"].mean()), 2)
                fallback_baselines[f"{sp}|{pkey}|{mkt}"] = {
                    "pred_val": round(pred, 3),
                    "resid_sd": default_sd[(sp, mkt)],
                    "is_poisson": sp == "nhl",
                    "role": role_obj,
                }

    return {
        "version": 1,
        "generatedAtUtc": generated_at,
        "dateEt": today_et_str(),
        "feed": {
            "url": "https://api.actionnetwork.com/web/v2/leagues/{league}/projections/available?bookIds=" + AN_BOOK_IDS + "&limit=5000",
            "leagues": {"nba": 4, "nhl": 3},
            "bookIds": AN_BOOK_IDS,
            "books": {str(k): v for k, v in BOOK_ID_TO_NAME.items()},
            "markets": {"nba": {"Pts": "PTS", "Rebs": "REB", "Ast": "AST"}, "nhl": {"SOG": "SOG", "Pts": "PTS"}},
            "inactiveStatuses": ["suspended", "closed", "inactive", "disabled", "removed", "cancelled", "canceled", "frozen", "locked", "unavailable"],
            "teamAliases": aliases,
        },
        "modelWeight": LIVE_MODEL_WEIGHT,
        "halfHold": HALF_HOLD,
        "calibration": markets,
        "rules": {
            "maxJuice": MAX_JUICE,
            "maxPerPlayer": MAX_PER_PLAYER,
            "maxPerGame": MAX_PER_GAME,
            "topK": TOP_K,
            "catalystEvMult": CATALYST_EV_MULT,
            "softLineGap": SOFT_LINE_GAP,
            "staleEdgePct": STALE_EDGE_PCT,
            "roleReviewEdgePct": ROLE_REVIEW_EDGE_PCT,
            "stakeTiers": [1.0, 1.5, 2.0],
            "stakeThresholds": [6.0, 9.0],
        },
        "players": players,
        "fallbackBaselines": fallback_baselines,
    }


def build_today_history(rows: list, feeds: dict, live_model: dict) -> list:
    """Today's logged recommendations and their snapshot prices; display only."""
    models = {(m["sport"], m["norm_player"], m["market"]): m for m in live_model["players"]}
    out = []
    today = today_et_str()
    for r in rows:
        if r.get("date") != today:
            continue
        sport = r["sport"]
        n = norm_name(r["player"])
        feed = feeds.get(sport, {})
        d = feed.get("grouped", {}).get((n, r["market"]))
        side = r["side"].lower()
        current = None
        q = ((d or {}).get("books", {}).get(r["book"]) or {}).get(side)
        m = models.get((sport, n, r["market"]))
        if q:
            current = {"line": float(q["line"]), "odds": int(q["odds"]), "edge_prob": None,
                       "qualifies": False, "excluded": False}
            if m:
                pred, sd, pois = m["pred_val"], m["resid_sd"], m["is_poisson"]
                raw = poisson_sf(float(q["line"]), pred) if pois else 1.0 - norm_cdf((float(q["line"]) - pred) / sd)
                cal = calibrated_p_over(sport, r["market"], float(q["line"]), pred, raw)
                cw = cal if side == "over" else 1.0 - cal
                mk, _ = market_novig_for_side(d["books"], float(q["line"]), side, int(q["odds"]))
                pw = LIVE_MODEL_WEIGHT * cw + (1.0 - LIVE_MODEL_WEIGHT) * mk
                edge = pw - american_to_breakeven(int(q["odds"]))
                req = m["gates"][r["side"]]
                qualifies = int(q["odds"]) >= MAX_JUICE and edge >= req and calc_ev(pw, int(q["odds"])) > 0
                o = {**current, "side": r["side"], "edge_prob": round(edge * 100.0, 2),
                     "qualifies": qualifies, "req_edge_pct": round(req * 100.0, 1)}
                if qualifies:
                    # Apply the same role review to this specific side.
                    c = {"sport": sport, "market": r["market"], "norm_player": n, "player": r["player"],
                         "model_proj": m["model_proj"], "extra": m["extra"], "books": {r["book"]: o}}
                    role = m.get("role")
                    if o["edge_prob"] >= ROLE_REVIEW_EDGE_PCT:
                        explained = False
                        line = float(q["line"])
                        if role:
                            if "st_stat" in role and "bn_stat" in role:
                                mid = (role["st_stat"] + role["bn_stat"]) / 2.0
                                if r["side"] == "UNDER" and line >= role["st_stat"] - 0.5 and m["model_proj"] <= mid:
                                    explained = True
                                if r["side"] == "OVER" and line <= role["bn_stat"] + 0.5 and m["model_proj"] >= mid and role.get("l5_starter", 1) < 0.4:
                                    explained = True
                            if r["side"] == "UNDER" and role["l5_min"] >= role["season_min"] + 4.0:
                                explained = True
                            if r["side"] == "OVER" and role["l5_min"] <= role["season_min"] - 4.0:
                                explained = True
                            if abs(role["l5_stat"] - line) + 0.25 < abs(role["l5_stat"] - m["model_proj"]) and abs(m["model_proj"] - line) >= 0.3 * max(1.0, abs(line)):
                                explained = True
                            if r["side"] == "UNDER" and m["vacated"] >= 30.0:
                                explained = True
                        if explained:
                            o["qualifies"] = False
                            o["excluded"] = True
                current = {k: o.get(k, False) for k in ("line", "odds", "edge_prob", "qualifies", "excluded", "req_edge_pct")}
        status = ""
        for g in feed.get("games", {}).values():
            if g.get("matchup") == r.get("matchup") and g.get("game_date_et") == r.get("date"):
                status = g.get("status", "")
                break
        out.append({
            "bet_id": r["bet_id"], "date": r["date"], "sport": sport, "player": r["player"],
            "norm_player": n, "matchup": r["matchup"], "start_utc": r["start_utc"],
            "market": r["market"], "side": r["side"], "book": r["book"],
            "line": float(r.get("first_line") or r["line"]),
            "open_odds": int(float(r.get("first_odds") or r["open_odds"])),
            "latest_line": float(r["line"]),
            "first_shown_utc": r.get("logged_at_utc", ""),
            "min_odds": logged_minimum_odds(r),
            "result": r.get("result", ""),
            "pulled_reason": r.get("pulled_reason", ""),
            "pulled_at_utc": r.get("pulled_at_utc", ""),
            "snapshot_current": current,
            "snapshot_started": game_started(r.get("start_utc", ""), status),
        })
    return out


def run_refresh(do_push: bool = False) -> dict:
    global _LIVE_MODEL_INPUTS
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)

    graded = grade_prop_log()
    if graded:
        print(f"[Props] Graded {graded} completed prop bets from boxscores")

    print("[Props] Fetching live Action Network v2 props + injuries + MoneyPuck + DailyFaceoff...")
    an_nba = fetch_an_props(4, "nba")
    an_nhl = fetch_an_props(3, "nhl")
    nba_inj = fetch_espn_injuries("nba")
    nhl_inj = fetch_espn_injuries("nhl")
    mp_map = fetch_moneypuck_skaters()
    nhl_teams = [g["away"] for g in an_nhl["games"].values() if g["game_date_et"] == today_et_str()] + [
        g["home"] for g in an_nhl["games"].values() if g["game_date_et"] == today_et_str()
    ]
    df_pp1 = fetch_dailyfaceoff_pp1(nhl_teams)
    print(f"[Props] AN NBA props={len(an_nba['grouped'])} books={an_nba['books_seen']} | AN NHL props={len(an_nhl['grouped'])} books={an_nhl['books_seen']} | DF PP1/F1={len(df_pp1)}")

    _LIVE_MODEL_INPUTS = []
    try:
        nba_cands = build_nba_candidates(an_nba, nba_inj)
        nhl_cands = build_nhl_candidates(an_nhl, nhl_inj, mp_map, df_pp1)
        live_inputs = _LIVE_MODEL_INPUTS
    finally:
        _LIVE_MODEL_INPUTS = None
    reviewed_cands = nba_cands + nhl_cands
    all_cands = review_large_edges(reviewed_cands)
    # Hourly refreshes should recommend pregame bets only; started picks remain logged for grading.
    feed_map = {"nba": an_nba, "nhl": an_nhl}
    def still_pregame(c):
        g = feed_map[c["sport"]]["games"].get(c.get("event_id"), {})
        return not game_started(c.get("start_utc", ""), g.get("status", ""))
    all_cands = [c for c in all_cands if still_pregame(c)]

    # Official bet365 Top 5 (strictly bet365 default)
    bet365_top5 = select_top5(all_cands, allowed_books=["bet365"])
    # Also compute all-books Top 5 for info/fallback awareness
    all_books_top5 = select_top5(all_cands, allowed_books=None)

    # Log official bet365 Top 5 picks to persistent CLV CSV (marking stale pending picks pulled/moved)
    removed = drop_stale_pending_today(bet365_top5, feed_map, all_cands)
    if removed:
        print(f"[Props] Marked {removed} pending log entries as pulled/moved")
    added = append_picks_to_log(bet365_top5)
    print(f"[Props] Candidates={len(all_cands)} (NBA={len(nba_cands)}, NHL={len(nhl_cands)}) | bet365 Top5={len(bet365_top5)} | All-books Top5={len(all_books_top5)} | Newly logged={added}")

    books_available = sorted(set(an_nba["books_seen"]) | set(an_nhl["books_seen"]) | {"bet365"})
    nhl_has_b365 = "bet365" in an_nhl["books_seen"]

    payload = {
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "lastRefreshEt": fmt_et_time(datetime.now(timezone.utc).isoformat()),
        "dateEt": today_et_str(),
        "primaryBook": "bet365",
        "unitPctBankroll": UNIT_PCT_BANKROLL,
        "calibration": {
            "method": "Empirical walk-forward OOS residual CDF + Platt scaling, then blend with market no-vig probability",
            "modelWeight": LIVE_MODEL_WEIGHT,
            "proxyFitWeight": PROXY_FIT_WEIGHT,
            "staleEdgeFlagPct": STALE_EDGE_PCT,
        },
        "rules": {
            "minEdgeBasePct": MIN_EDGE_BASE * 100.0,
            "minEdgeCatalystPct": MIN_EDGE_CATALYST * 100.0,
            "minEdgeHighVarPct": MIN_EDGE_HIGH_VAR * 100.0,
            "maxJuice": MAX_JUICE,
            "maxPerPlayer": MAX_PER_PLAYER,
            "maxPerGame": MAX_PER_GAME,
            "topK": TOP_K,
            "catalystEvMult": CATALYST_EV_MULT,
            "ohioNcaabNote": "NCAAB player props are excluded (banned in Ohio since March 2024; not offered on bet365 Ohio).",
        },
        "booksAvailable": books_available,
        "feedStatus": {
            "nbaProps": len(an_nba["grouped"]),
            "nbaBooks": an_nba["books_seen"],
            "nhlProps": len(an_nhl["grouped"]),
            "nhlBooks": an_nhl["books_seen"],
            "nhlBet365Posted": nhl_has_b365,
            "nbaInjuries": len(nba_inj),
            "nhlInjuries": len(nhl_inj),
            "moneyPuckSkaters": len(mp_map),
        },
        "picks": bet365_top5,
        "candidates": all_cands,
        "liveModelFile": "data/live_model.json",
    }
    live_model = build_live_model(live_inputs, reviewed_cands, payload["generatedAtUtc"])
    # Lossless compression keeps the initial download small on mobile connections.
    import base64, gzip
    raw_model = json.dumps(live_model, separators=(",", ":"), default=_json_default).encode("utf-8")
    packed_model = {
        "encoding": "gzip-base64",
        "generatedAtUtc": live_model["generatedAtUtc"],
        "data": base64.b64encode(gzip.compress(raw_model, compresslevel=6, mtime=0)).decode("ascii"),
    }
    (DATA_DIR / "live_model.json").write_text(json.dumps(packed_model, separators=(",", ":")), encoding="utf-8")
    payload["todayHistory"] = build_today_history(load_log_rows(), feed_map, live_model)
    (DATA_DIR / "top5_props.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    _rows_now = load_log_rows()
    if record_actuals_for_all(_rows_now):
        save_log_rows(_rows_now)
    write_results_and_history(_rows_now)
    clv_summary = build_clv_summary(_rows_now)
    (DATA_DIR / "clv_summary.json").write_text(json.dumps(clv_summary, indent=2), encoding="utf-8")
    print("Wrote data/top5_props.json and data/clv_summary.json")

    if do_push:
        push_props_to_hf()
    return payload


def main():
    parser = argparse.ArgumentParser(description="Top 5 Player Props Engine & CLV Tracker")
    parser.add_argument("--capture-close", action="store_true", help="Capture pre-game closing lines for CLV")
    parser.add_argument("--grade", action="store_true", help="Grade completed prop bets from ESPN/NHL boxscores")
    parser.add_argument("--skip-grade", action="store_true", help="Skip grading (use after a refresh that already graded)")
    parser.add_argument("--push", action="store_true", help="Push data/top5_props.json & data/clv_summary.json to HF Space")
    args = parser.parse_args()

    if args.capture_close:
        upd = capture_closing_lines()
        grd = 0 if args.skip_grade else grade_prop_log()
        _rows_now = load_log_rows()
        if record_actuals_for_all(_rows_now):
            save_log_rows(_rows_now)
        write_results_and_history(_rows_now)
        clv_summary = build_clv_summary(_rows_now)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "clv_summary.json").write_text(json.dumps(clv_summary, indent=2), encoding="utf-8")
        print(f"[CLV] Captured/updated {upd} closing lines, graded {grd} bets -> data/clv_summary.json")
        if args.push:
            push_props_to_hf()
        return

    if args.grade and not args.capture_close:
        grd = grade_prop_log()
        _rows_now = load_log_rows()
        if record_actuals_for_all(_rows_now):
            save_log_rows(_rows_now)
        write_results_and_history(_rows_now)
        clv_summary = build_clv_summary(_rows_now)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "clv_summary.json").write_text(json.dumps(clv_summary, indent=2), encoding="utf-8")
        print(f"[Props] Graded {grd} bets -> data/clv_summary.json")
        if args.push:
            push_props_to_hf()
        return

    run_refresh(do_push=args.push)


if __name__ == "__main__":
    main()
