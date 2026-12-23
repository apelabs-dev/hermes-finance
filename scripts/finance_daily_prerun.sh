#!/usr/bin/env bash
# hermes-finance daily pre-run: sync banks, apply loan/card payments, refresh car/property estimates, snapshot the
# Alpaca live account (TASK-19, read-only),
# build AI classification queue, check alerts.
# Portable, opt-in example for a self-hoster. This file does not install or activate a schedule.
# Run only after reviewing the commands: FINANCE_DAILY_ENABLE=1 bash scripts/finance_daily_prerun.sh
# It runs the Hermes plugin's own daily steps (src/hermes_finance/cronpipe.py), so an AI that reads the output gets nothing
# about an account you hid. `finance revalue` asks Carfax (cars) and Redfin (homes)
# only (TASK-13b); the pictures are fetched on the dashboard (a save, the first page view) or by `finance photos`.
# Prints a SHORT summary + file paths only (never the whole queue JSON).
set -uo pipefail
if [[ "${FINANCE_DAILY_ENABLE:-0}" != 1 ]]; then
  echo "Daily pre-run disabled; review this script, then set FINANCE_DAILY_ENABLE=1 to run it."
  exit 0
fi
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd) || exit 1
cd "${FINANCE_APP_DIR:-$ROOT}" || { echo "PRE-RUN ERROR: project dir missing"; exit 1; }
OUT=${FINANCE_DAILY_OUT:-${XDG_CACHE_HOME:-$HOME/.cache}/hermes-finance/daily}
exec "${FINANCE_PYTHON:-.venv/bin/python}" -m hermes_finance.cronpipe daily --artifacts "$OUT"
