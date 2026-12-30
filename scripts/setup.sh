#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is required. Install Docker Engine and the Compose plugin first." >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Docker Compose v2 is required." >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  echo "Missing .env. Copy .env.example to .env and set the required values." >&2
  exit 1
fi

mkdir -p downloaded_leaflets
docker compose up --build --detach --wait
if [[ -f offers_output.json ]]; then
  docker compose run --rm \
    -v "$ROOT_DIR/offers_output.json:/app/legacy_offers.json:ro" \
    api python /app/scripts/import_legacy_json.py /app/legacy_offers.json --only-if-empty
fi
echo "Leaflet Offers is starting; run 'docker compose ps' to see its published URL."
