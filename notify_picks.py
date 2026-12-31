#!/usr/bin/env python3
"""Phone notifications for new / dropped bet365 Top 5 picks via ntfy.sh."""
from __future__ import annotations

import json
import os
import pathlib
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent
TOP5_PATH = ROOT / "data" / "top5_props.json"
STATE_PATH = ROOT / "history" / "notified_picks.json"
ET = ZoneInfo("America/New_York")
DEFAULT_TOPIC = "sbb-erik-c67f0b0c503d"
SPACE_URL = "https://therealeg-sports-betting-bot.static.hf.space"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"


def ntfy_topic() -> str:
    return (os.environ.get("NTFY_TOPIC") or DEFAULT_TOPIC).strip()


def today_et() -> str:
    return datetime.now(ET).strftime("%Y-%m-%d")


def fmt_american(odds) -> str:
    n = int(round(float(odds)))
    return f"+{n}" if n > 0 else str(n)


def pick_key(date: str, player: str, market: str, side: str) -> str:
    return f"{date}|{player}|{market}|{side}"


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"date": today_et(), "notified": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"date": today_et(), "notified": {}}
    if not isinstance(data, dict):
        return {"date": today_et(), "notified": {}}
    data.setdefault("notified", {})
    return data


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def post_ntfy(title: str, body: str, *, priority: str | None = None, tags: str = "chart_with_upwards_trend") -> None:
    if os.environ.get("NTFY_DISABLE") == "1":
        print(f"[ntfy] Disabled; would send: {title}")
        return
    topic = ntfy_topic()
    if not topic:
        print("[ntfy] NTFY_TOPIC is empty; skipping notification")
        return
    headers = {
        "Title": title,
        "Click": SPACE_URL,
        "Tags": tags,
        "User-Agent": UA,
    }
    if priority:
        headers["Priority"] = priority
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        print(f"[ntfy] Sent: {title}")
    except urllib.error.HTTPError as e:
        print(f"[ntfy] HTTP {e.code} sending '{title}'")
        raise
    except Exception as e:
        print(f"[ntfy] Failed sending '{title}': {e}")
        raise


def current_top5() -> list[dict]:
    if not TOP5_PATH.exists():
        return []
    payload = json.loads(TOP5_PATH.read_text(encoding="utf-8"))
    date = payload.get("dateEt") or today_et()
    out = []
    for p in payload.get("picks") or []:
        offer = p.get("active_offer") or (p.get("books") or {}).get("bet365") or {}
        book = offer.get("book") or payload.get("primaryBook") or "bet365"
        if book != "bet365":
            continue
        if offer.get("qualifies") is False:
            continue
        side = str(offer.get("side") or p.get("best_side") or "").upper()
        market = str(p.get("market") or "")
        player = str(p.get("player") or "")
        if not (player and market and side):
            continue
        line = offer.get("line")
        odds = offer.get("odds")
        min_odds = offer.get("min_odds")
        edge = offer.get("edge_prob")
        stake = offer.get("stake_pct")
        start_et = p.get("start_et") or ""
        out.append({
            "key": pick_key(date, player, market, side),
            "date": date,
            "player": player,
            "market": market,
            "side": side,
            "line": line,
            "odds": odds,
            "min_odds": min_odds,
            "edge_prob": edge,
            "stake": stake,
            "start_et": start_et,
            "matchup": p.get("matchup") or "",
        })
    return out


def new_pick_body(p: dict) -> str:
    odds = fmt_american(p["odds"]) if p.get("odds") is not None else "?"
    edge = p.get("edge_prob")
    edge_s = f"{float(edge):.1f}%" if edge is not None else "?"
    min_odds = p.get("min_odds")
    min_s = fmt_american(min_odds) if min_odds is not None else odds
    stake = p.get("stake")
    stake_s = f"{float(stake):.1f}u" if stake is not None else "?"
    when = p.get("start_et") or "TBD"
    matchup = p.get("matchup") or ""
    lines = [
        f"Odds {odds} · edge {edge_s}",
        f"bet at {min_s} or better",
        f"{when}" + (f" · {matchup}" if matchup else ""),
        f"Stake {stake_s}",
    ]
    return "\n".join(lines)


def notify_from_top5() -> dict:
    """Notify new Top 5 picks and one drop notice per previously notified pick."""
    today = today_et()
    state = load_state()
    notified = dict(state.get("notified") or {})
    # Drop keys from previous days so the file stays small; keep today's history.
    notified = {k: v for k, v in notified.items() if str(k).startswith(today + "|") or (isinstance(v, dict) and v.get("date") == today)}

    picks = current_top5()
    current_keys = {p["key"] for p in picks}
    sent_new = 0
    sent_drop = 0

    for p in picks:
        rec = notified.get(p["key"])
        if rec and rec.get("notified"):
            rec["dropped"] = False
            rec["player"] = p["player"]
            rec["market"] = p["market"]
            rec["side"] = p["side"]
            rec["line"] = p["line"]
            continue
        title = f"New pick: {p['player']} {p['side']} {p['line']} {p['market']}"
        post_ntfy(title, new_pick_body(p), tags="moneybag")
        notified[p["key"]] = {
            "date": p["date"],
            "player": p["player"],
            "market": p["market"],
            "side": p["side"],
            "line": p["line"],
            "notified": True,
            "dropped": False,
            "drop_notified": False,
        }
        sent_new += 1

    for key, rec in list(notified.items()):
        if not rec.get("notified"):
            continue
        if key in current_keys:
            continue
        if rec.get("drop_notified"):
            rec["dropped"] = True
            continue
        player = rec.get("player") or key.split("|")[1]
        side = rec.get("side") or key.split("|")[-1]
        market = rec.get("market") or key.split("|")[-2]
        line = rec.get("line")
        line_s = f" {line}" if line is not None else ""
        title = f"Pick dropped: {player} {side}{line_s} {market}"
        post_ntfy(
            title,
            f"{player} {side}{line_s} {market} is no longer in today's bet365 Top 5.",
            priority="low",
            tags="warning",
        )
        rec["dropped"] = True
        rec["drop_notified"] = True
        sent_drop += 1

    state = {"date": today, "notified": notified}
    save_state(state)
    print(f"[ntfy] new={sent_new} dropped={sent_drop} active={len(current_keys)}")
    return {"new": sent_new, "dropped": sent_drop, "active": len(current_keys)}


def send_live_test() -> None:
    post_ntfy(
        "Sports betting bot is live",
        "GitHub Actions is now refreshing Top 5 props and will notify this topic when a new bet365 pick qualifies.",
        tags="white_check_mark",
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="Send the setup 'system is live' notification")
    args = parser.parse_args()
    if args.test:
        send_live_test()
    else:
        notify_from_top5()
