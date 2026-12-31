#!/usr/bin/env python3
"""GitHub Actions runner: refresh and/or grade, capture closes, notify, push only on real change."""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import pathlib
import shutil
import subprocess
import sys

import notify_picks
import props_engine
import sync_data

ROOT = pathlib.Path(__file__).resolve().parent
SNAPSHOT = ROOT / ".pipeline_snapshot"
JSON_OUTPUTS = [
    ROOT / "data" / "top5_props.json",
    ROOT / "data" / "clv_summary.json",
    ROOT / "data" / "live_model.json",
    ROOT / "data" / "results.json",
    ROOT / "data" / "picks_history.json",
]
STATE_FILES = [
    ROOT / "history" / "prop_bet_log.csv",
    ROOT / "history" / "notified_picks.json",
    ROOT / "history" / "calibration_params.json",
    ROOT / "research_data" / "nba_gamelogs_2026.csv",
    ROOT / "research_data" / "nhl_gamelogs_2026.csv",
    ROOT / "research_data" / "ncaab_gamelogs_2026.csv",
]
TIMESTAMP_KEYS = {
    "generatedAtUtc",
    "generated_at",
    "lastRefreshEt",
    "price_as_of_utc",
    "price_as_of_et",
    "close_captured_at_utc",
    "graded_at_utc",
    "logged_at_utc",
    "first_shown_utc",
    "pulled_at_utc",
    "first_shown_et",
}


def require_hf_token() -> None:
    if not os.environ.get("HF_TOKEN"):
        print(
            "HF_TOKEN is missing. Add a GitHub Actions repository secret named HF_TOKEN "
            "with a Hugging Face write token for therealeg/sports-betting-bot.",
            file=sys.stderr,
        )
        sys.exit(1)


def strip_timestamps(obj):
    if isinstance(obj, dict):
        return {k: strip_timestamps(v) for k, v in obj.items() if k not in TIMESTAMP_KEYS}
    if isinstance(obj, list):
        return [strip_timestamps(v) for v in obj]
    return obj


def load_json_normalized(path: pathlib.Path):
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and raw.get("encoding") == "gzip-base64" and raw.get("data"):
        inner = json.loads(gzip.decompress(base64.b64decode(raw["data"])).decode("utf-8"))
        return strip_timestamps(inner)
    return strip_timestamps(raw)


def snapshot_state() -> None:
    if SNAPSHOT.exists():
        shutil.rmtree(SNAPSHOT)
    SNAPSHOT.mkdir(parents=True)
    for path in JSON_OUTPUTS + STATE_FILES:
        if path.exists():
            dest = SNAPSHOT / path.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)


def json_outputs_changed() -> bool:
    for path in JSON_OUTPUTS:
        before = SNAPSHOT / path.relative_to(ROOT)
        after_norm = load_json_normalized(path)
        before_norm = load_json_normalized(before) if before.exists() else None
        if after_norm != before_norm:
            print(f"[change] JSON content changed: {path.relative_to(ROOT)}")
            return True
    return False


def state_files_changed() -> bool:
    for path in STATE_FILES:
        before = SNAPSHOT / path.relative_to(ROOT)
        if path.exists() != before.exists():
            print(f"[change] State file presence changed: {path.relative_to(ROOT)}")
            return True
        if path.exists() and path.read_bytes() != before.read_bytes():
            print(f"[change] State file changed: {path.relative_to(ROOT)}")
            return True
    return False


def restore_timestamp_only_json() -> None:
    """Keep committed JSON unchanged when only timestamps moved."""
    for path in JSON_OUTPUTS:
        before = SNAPSHOT / path.relative_to(ROOT)
        if before.exists():
            shutil.copy2(before, path)


def run_cmd(args: list[str]) -> None:
    print("+", " ".join(args), flush=True)
    subprocess.run(args, cwd=ROOT, check=True)


def write_github_output(changed: bool, json_changed: bool, state_changed: bool) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if not out:
        return
    with open(out, "a", encoding="utf-8") as f:
        f.write(f"changed={'true' if changed else 'false'}\n")
        f.write(f"json_changed={'true' if json_changed else 'false'}\n")
        f.write(f"state_changed={'true' if state_changed else 'false'}\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("refresh", "grade"), required=True)
    parser.add_argument("--push", action="store_true")
    args = parser.parse_args()

    if args.push:
        require_hf_token()

    snapshot_state()

    # Refresh always grades inside run_refresh; capture-close then skips a second grade.
    run_cmd([sys.executable, "sync_data.py", "--grade"])
    if args.mode == "refresh":
        run_cmd([sys.executable, "props_engine.py", "--capture-close", "--skip-grade"])

    notify_picks.notify_from_top5()

    json_changed = json_outputs_changed()
    if not json_changed:
        restore_timestamp_only_json()
        print("[change] JSON outputs unchanged aside from timestamps; restored previous files")

    state_changed = state_files_changed()
    changed = json_changed or state_changed
    write_github_output(changed, json_changed, state_changed)

    if not changed:
        print("[pipeline] No material change; skipping Hugging Face push")
        return

    if args.push and json_changed:
        sync_data.push_space()
    elif args.push:
        print("[pipeline] State changed without JSON output changes; skipping Hugging Face push")
    print(f"[pipeline] changed={changed} json_changed={json_changed} state_changed={state_changed}")


if __name__ == "__main__":
    main()
