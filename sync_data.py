#!/usr/bin/env python3
"""
Daily refresh & grading runner for the Top 5 Bets of the Day Hugging Face Space
(therealeg/sports-betting-bot).

Safe and idempotent to run daily at 4:00 AM ET (or on demand):
  1. Grades any completed ungraded prop bets in history/prop_bet_log.csv from ESPN / NHL boxscores.
  2. Refreshes today's live NBA & NHL player props, injuries, catalysts, and Top 5 picks.
  3. Writes data/top5_props.json and data/clv_summary.json.
  4. With --push, commits the clean static Space to therealeg/sports-betting-bot via
     the Hugging Face Commit API (zero external packages required) and removes legacy 4-sport files.

Usage:
  python3 sync_data.py --grade --push
"""
import argparse
import base64
import json
import os
import pathlib
import urllib.request

import props_engine

ROOT = pathlib.Path(__file__).resolve().parent
REPO_ID = "therealeg/sports-betting-bot"

DEPLOY_FILES = [
    "README.md",
    "index.html",
    "css/styles.css",
    "js/live_pricing.js",
    "js/my_bets.js",
    "js/app.js",
    "js/xlsx_export.js",
    "data/live_model.json",
    "data/top5_props.json",
    "data/clv_summary.json",
    "data/results.json",
    "data/picks_history.json",
    "props_engine.py",
    "sync_data.py",
]

LEGACY_DELETE_FILES = [
    "js/overview.js",
    "js/point_engine.js",
    "js/nhl_engine.js",
    "js/shared.js",
    "data/nfl.json",
    "data/nba.json",
    "data/nhl.json",
    "data/ncaab.json",
    "data/manifest.json",
]


def hf_commit(repo_id: str, files: list[str], delete_files: list[str], summary: str):
    token = os.environ.get("HF_TOKEN")
    if not token:
        raise RuntimeError(
            "HF_TOKEN is missing. Add a GitHub Actions repository secret named HF_TOKEN "
            "with a Hugging Face write token for therealeg/sports-betting-bot."
        )

    # Query current remote file tree so we only delete legacy files that still exist
    tree_req = urllib.request.Request(
        f"https://huggingface.co/api/spaces/{repo_id}/tree/main?recursive=true",
        headers={"Authorization": f"Bearer {token}"},
    )
    remote_paths = set()
    try:
        with urllib.request.urlopen(tree_req, timeout=20) as r:
            for item in json.loads(r.read().decode("utf-8")):
                if item.get("type") == "file":
                    remote_paths.add(item.get("path"))
    except Exception:
        pass

    lines = [json.dumps({"key": "header", "value": {"summary": summary}})]
    for rel in files:
        p = ROOT / rel
        if not p.exists():
            continue
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        lines.append(json.dumps({
            "key": "file",
            "value": {"content": b64, "path": rel, "encoding": "base64"},
        }))
    for rel in delete_files:
        if not remote_paths or rel in remote_paths:
            lines.append(json.dumps({
                "key": "deletedFile",
                "value": {"path": rel},
            }))

    payload = ("\n".join(lines) + "\n").encode("utf-8")
    req = urllib.request.Request(
        f"https://huggingface.co/api/spaces/{repo_id}/commit/main",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/x-ndjson",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read().decode("utf-8"))
    print(f"Pushed {len(files)} files -> https://huggingface.co/spaces/{repo_id} (commit: {resp.get('commitOid', '')[:8]})")


def push_space(repo_id: str = REPO_ID):
    hf_commit(
        repo_id=repo_id,
        files=DEPLOY_FILES,
        delete_files=LEGACY_DELETE_FILES,
        summary="Deploy Top 5 Bets of the Day screen & Props CLV Track Record",
    )


def main():
    parser = argparse.ArgumentParser(description="Grade props, refresh Top 5 Bets of the Day, and push to HF Space")
    parser.add_argument("--grade", action="store_true", help="Grade completed props (runs automatically during refresh)")
    parser.add_argument("--from-hf", action="store_true", help="Accepted for backwards compatibility; no-op")
    parser.add_argument("--push", action="store_true", help="Push updated static Space to therealeg/sports-betting-bot")
    args = parser.parse_args()

    props_engine.run_refresh(do_push=False)

    if args.push:
        push_space()


if __name__ == "__main__":
    main()
