#!/usr/bin/env bash
# Run the Trust & Safety job watcher, loading config from .env if present.
#
#   ./run.sh                 # endless loop (default)
#   ./run.sh --once          # single scan cycle (use this from cron)
#   ./run.sh --verify-sources
#
# It never applies to jobs — it only reads boards and relays links.
set -euo pipefail
cd "$(dirname "$0")"

if [ -f .env ]; then
    set -a            # export everything sourced from .env
    # shellcheck disable=SC1091
    . ./.env
    set +a
fi

exec python3 job_watcher.py "${@:---loop}"
