#!/usr/bin/env bash
set -euo pipefail

python /app/scripts/write_cron_environment.py
exec /usr/sbin/cron -f
