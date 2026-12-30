#!/usr/bin/env bash
set -euo pipefail

if [[ -f /run/cron.env ]]; then
  source /run/cron.env
fi

cd /app
exec python /app/main.py --download-dir "${DOWNLOAD_DIR:-/app/downloaded_leaflets}"
