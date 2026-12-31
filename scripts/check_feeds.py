#!/usr/bin/env python3
"""Verify the public data feeds used by the props engine."""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
BOOKS = "1971,2031,2028,2029,1665,2400"

CHECKS = [
    ("Action Network NBA", f"https://api.actionnetwork.com/web/v2/leagues/4/projections/available?bookIds={BOOKS}&limit=5000", True),
    ("Action Network NHL", f"https://api.actionnetwork.com/web/v2/leagues/3/projections/available?bookIds={BOOKS}&limit=5000", True),
    ("ESPN NBA injuries", "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries", False),
    ("ESPN NHL injuries", "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries", False),
    ("NHL API score", "https://api-web.nhle.com/v1/score/now", False),
    ("DailyFaceoff Bruins lines", "https://www.dailyfaceoff.com/teams/boston-bruins/line-combinations", False),
    ("MoneyPuck 2026 skaters", "https://moneypuck.com/moneypuck/playerData/seasonSummary/2026/regular/skaters.csv", False),
]


def fetch(url: str, user_agent: str | None) -> tuple[int, bytes]:
    headers = {"Accept": "application/json, text/plain, */*"}
    if user_agent:
        headers["User-Agent"] = user_agent
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() if e.fp else b""


def main() -> int:
    failed = 0
    # Action Network must 403 without a browser UA, and 200 with one.
    bare_status, _ = fetch(CHECKS[0][1], None)
    print(f"Action Network NBA without browser UA: HTTP {bare_status}")
    if bare_status != 403:
        print("  note: expected 403 without a browser-like User-Agent")

    for name, url, is_an in CHECKS:
        status, body = fetch(url, UA)
        extra = ""
        ok = status == 200 and len(body) > 50
        if ok and is_an:
            try:
                data = json.loads(body.decode("utf-8"))
                extra = f" props={len(data.get('playerProps') or [])} games={len(data.get('games') or [])}"
                ok = "playerProps" in data
            except Exception as e:
                ok = False
                extra = f" parse error: {e}"
        if ok and "DailyFaceoff" in name:
            ok = b"__NEXT_DATA__" in body
            extra = " next_data=yes" if ok else " next_data=missing"
        if ok and "MoneyPuck" in name:
            extra = f" bytes={len(body)}"
            ok = body.startswith(b"playerId") or b"playerId" in body[:200]
        print(f"{name}: HTTP {status} bytes={len(body)}{extra} {'OK' if ok else 'FAIL'}")
        if not ok:
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
