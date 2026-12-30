#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ $# -gt 1 ]]; then
  echo "Usage: bash scripts/export_deployment.sh [bundle.tar.gz]" >&2
  exit 2
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "Docker with Compose v2 is required." >&2
  exit 1
fi

if [[ $# -eq 1 ]]; then
  case "$1" in
    /*) BUNDLE_PATH="$1" ;;
    *) BUNDLE_PATH="$ROOT_DIR/$1" ;;
  esac
else
  BUNDLE_PATH="$ROOT_DIR/backups/promocje-deployment-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
fi

if [[ -e "$BUNDLE_PATH" ]]; then
  echo "Refusing to overwrite existing export: $BUNDLE_PATH" >&2
  exit 1
fi

if [[ ! -d "$ROOT_DIR/downloaded_leaflets" ]]; then
  echo "Missing downloaded_leaflets directory; start the project once before exporting." >&2
  exit 1
fi

BUNDLE_DIR="$(dirname -- "$BUNDLE_PATH")"
mkdir -p "$BUNDLE_DIR"
umask 077
WORK_DIR="$(mktemp -d "$BUNDLE_DIR/.promocje-export.XXXXXX")"

cleanup() {
  rm -f -- "$WORK_DIR/postgres.dump" "$WORK_DIR/SHA256SUMS" "$WORK_DIR/deployment.tar.gz"
  rmdir -- "$WORK_DIR" 2>/dev/null || true
}
trap cleanup EXIT

docker compose exec -T db sh -ec \
  'exec pg_dump --format=custom --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' \
  > "$WORK_DIR/postgres.dump"

if [[ ! -s "$WORK_DIR/postgres.dump" ]]; then
  echo "PostgreSQL returned an empty dump; export aborted." >&2
  exit 1
fi

(cd "$WORK_DIR" && sha256sum postgres.dump > SHA256SUMS)
tar -czf "$WORK_DIR/deployment.tar.gz" \
  -C "$WORK_DIR" postgres.dump SHA256SUMS \
  -C "$ROOT_DIR" downloaded_leaflets

mv -- "$WORK_DIR/deployment.tar.gz" "$BUNDLE_PATH"
printf 'Deployment export created: %s\n' "$BUNDLE_PATH"
