#!/usr/bin/env bash
# Commit pipeline state back to the default branch, rebasing/retrying on conflict.
set -euo pipefail

if [[ "${CHANGED:-false}" != "true" ]]; then
  echo "No material state change; skipping git commit."
  exit 0
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

branch="${GITHUB_REF_NAME:-main}"
git checkout -B "$branch"

git add \
  history/prop_bet_log.csv \
  history/notified_picks.json \
  history/calibration_params.json \
  research_data/nba_gamelogs_2026.csv \
  research_data/nhl_gamelogs_2026.csv \
  research_data/ncaab_gamelogs_2026.csv \
  data/top5_props.json \
  data/clv_summary.json \
  data/live_model.json \
  data/results.json \
  data/picks_history.json

if git diff --cached --quiet; then
  echo "Working tree matches HEAD after staging; nothing to commit."
  exit 0
fi

git commit -m "chore: update props pipeline state [skip ci]"

for attempt in 1 2 3 4 5; do
  if git pull --rebase origin "${GITHUB_REF_NAME:-main}" && git push origin "HEAD:${GITHUB_REF_NAME:-main}"; then
    echo "Pushed state commit on attempt ${attempt}."
    exit 0
  fi
  echo "Push/rebase failed on attempt ${attempt}; retrying..."
  git rebase --abort >/dev/null 2>&1 || true
  sleep $((attempt * 4))
done

echo "Failed to push state commit after retries."
exit 1
