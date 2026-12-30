#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ $# -ne 1 ]]; then
  echo "Usage: bash scripts/restore_deployment.sh deployment-bundle.tar.gz" >&2
  exit 2
fi

case "$1" in
  /*) BUNDLE_PATH="$1" ;;
  *) BUNDLE_PATH="$ROOT_DIR/$1" ;;
esac

if [[ ! -f "$BUNDLE_PATH" ]]; then
  echo "Export bundle not found: $BUNDLE_PATH" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "Docker with Compose v2 is required." >&2
  exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/promocje-restore.XXXXXX")"
cleanup() {
  rm -rf -- "$WORK_DIR"
}
trap cleanup EXIT

if ! tar -tzf "$BUNDLE_PATH" > "$WORK_DIR/archive-files.txt"; then
  echo "Could not read the export archive." >&2
  exit 1
fi

while IFS= read -r entry; do
  case "$entry" in
    postgres.dump|SHA256SUMS|downloaded_leaflets|downloaded_leaflets/|downloaded_leaflets/*) ;;
    *)
      echo "Unexpected path in export archive: $entry" >&2
      exit 1
      ;;
  esac
  case "$entry" in
    /*|..|../*|*/../*|*/..)
      echo "Unsafe path in export archive: $entry" >&2
      exit 1
      ;;
  esac
done < "$WORK_DIR/archive-files.txt"

if ! grep -Fxq "postgres.dump" "$WORK_DIR/archive-files.txt" \
  || ! grep -Fxq "SHA256SUMS" "$WORK_DIR/archive-files.txt" \
  || ! grep -Eq "^downloaded_leaflets/?$" "$WORK_DIR/archive-files.txt"; then
  echo "Export archive is missing the database dump, checksum, or leaflet scans." >&2
  exit 1
fi

if ! tar -tvzf "$BUNDLE_PATH" | awk 'substr($0, 1, 1) != "-" && substr($0, 1, 1) != "d" { invalid = 1 } END { exit invalid }'; then
  echo "Export archive contains a non-file entry; restore aborted." >&2
  exit 1
fi

tar -xzf "$BUNDLE_PATH" --no-same-owner --no-same-permissions -C "$WORK_DIR"

expected_hash="$(awk '$2 == "postgres.dump" { print $1; exit }' "$WORK_DIR/SHA256SUMS")"
if [[ ! "$expected_hash" =~ ^[[:xdigit:]]{64}$ ]]; then
  echo "Export checksum file is invalid." >&2
  exit 1
fi
actual_hash="$(sha256sum "$WORK_DIR/postgres.dump" | awk '{ print $1 }')"
if [[ "$expected_hash" != "$actual_hash" ]]; then
  echo "Database dump checksum mismatch; restore aborted." >&2
  exit 1
fi

if [[ ! -f "$WORK_DIR/postgres.dump" || ! -d "$WORK_DIR/downloaded_leaflets" \
  || -L "$WORK_DIR/postgres.dump" || -L "$WORK_DIR/downloaded_leaflets" ]]; then
  echo "Export archive contents are incomplete or invalid." >&2
  exit 1
fi

if [[ -L "$ROOT_DIR/downloaded_leaflets" ]]; then
  echo "downloaded_leaflets must not be a symbolic link." >&2
  exit 1
fi
if [[ -d "$ROOT_DIR/downloaded_leaflets" ]] \
  && [[ -n "$(find "$ROOT_DIR/downloaded_leaflets" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
  echo "downloaded_leaflets is not empty; refusing to overwrite existing scans." >&2
  exit 1
fi

POSTGRES_USER="$(docker compose exec -T db printenv POSTGRES_USER)"
POSTGRES_DB="$(docker compose exec -T db printenv POSTGRES_DB)"
table_count="$(docker compose exec -T db psql \
  --username="$POSTGRES_USER" \
  --dbname="$POSTGRES_DB" \
  --tuples-only --no-align \
  --command="SELECT COUNT(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema');")"

if [[ "$table_count" != "0" ]]; then
  echo "Target database is not empty; refusing to overwrite it." >&2
  echo "Restore into a fresh PostgreSQL database before starting the API." >&2
  exit 1
fi

docker compose exec -T db pg_restore \
  --username="$POSTGRES_USER" \
  --dbname="$POSTGRES_DB" \
  --no-owner --no-acl --exit-on-error \
  < "$WORK_DIR/postgres.dump"

if [[ -d "$ROOT_DIR/downloaded_leaflets" ]]; then
  rmdir -- "$ROOT_DIR/downloaded_leaflets"
fi
mv -- "$WORK_DIR/downloaded_leaflets" "$ROOT_DIR/downloaded_leaflets"

echo "Database and leaflet scans restored."
echo "Start the application with: docker compose up --build -d"
