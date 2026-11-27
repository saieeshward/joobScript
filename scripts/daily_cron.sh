#!/bin/bash
# Daily job (run by launchd, see install_launchd.sh): 7-day Excel export (exports/jobs_last_7_days.xlsx), then the nightly scrape + resume run.
# Resume model and limits come from nightly.env (JOOB_CLAUDE_MODEL, JOOB_MAX_CLAUDE_CALLS, ...).
# Installed with: ./scripts/install_launchd.sh [HH:MM]
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
# launchd starts with a bare PATH; the resume step needs `claude`, `ollama` and LaTeX.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/Library/TeX/texbin:/usr/bin:/bin"
export PYTHONUTF8=1
mkdir -p logs
LOG="logs/cron-$(date +%Y%m%d).log"
# Keep the Mac from idling back to sleep while this run lives (it ends when this script exits).
/usr/bin/caffeinate -i -w $$ &
{
  echo "=== $(date) weekly export ==="
  .venv/bin/python weekly_export.py
  echo "=== $(date) nightly scrape + resumes ==="
  .venv/bin/python run_nightly.py
  echo "=== $(date) done ==="
} >> "$LOG" 2>&1
find logs -name 'cron-*.log' -mtime +30 -delete 2>/dev/null
