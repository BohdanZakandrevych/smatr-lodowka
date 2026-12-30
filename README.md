# Leaflet Offers

This stack stores scraped leaflet data in PostgreSQL. The FastAPI endpoints that expose offers are read-only; registration and token creation are separate authentication endpoints. The React viewer has a latest-leaflet page and a separate all-offers search/filter page.

## Run the app (including iOS 10.3.4 Safari)

The React app is pinned to React 18.3.1 and production builds include a Vite legacy bundle transpiled for iOS Safari 10.3+, with usage-based JavaScript polyfills. The CSS includes fallbacks for older Safari layout support. Public registration is disabled by default with `ALLOW_REGISTRATION=false`.

1. Install Docker with Compose v2. On Windows, start Docker Desktop and run the Bash setup from WSL.
2. If `.env` does not exist, copy `.env.example` to `.env`. If it already exists, merge the missing settings from `.env.example` without replacing your existing `GEMINI_API_KEY`.
3. Set a unique strong `POSTGRES_PASSWORD` and ensure `GEMINI_API_KEY` is set.
4. From the repository root, run `bash scripts/setup.sh`. It starts the stack and imports `offers_output.json` only if the database has no offers yet. If you start with `docker compose up --build -d` instead, run the one-time import command below.
5. On the host, open `http://localhost:8080` (or your configured `WEB_PORT`) and sign in. To create the initial account, temporarily set `ALLOW_REGISTRATION=true`, run `docker compose up -d --force-recreate api`, register, then set it back to `false` and recreate the API. Existing accounts can sign in while registration is disabled.

Set `ALLOW_REGISTRATION=true` in `.env` only while you want public signups. Set it to `false` (the default) to hide the registration option in React and make `POST /api/auth/register` return HTTP 403. The public `GET /api/auth/config` endpoint tells the viewer whether registration is enabled.

To use it on an iPhone, connect the phone and host computer to the same trusted Wi-Fi, then open `http://<host-computer-LAN-IP>:8080` in Safari. Do not use `localhost` on the phone; that points back to the phone itself. This default setup uses HTTP, so only use it on a trusted private network; put an HTTPS reverse proxy in front of it for internet access.

The production build includes an iOS 10.3 legacy bundle and polyfills. The local production build verifies that those legacy artifacts are generated; final layout and login/search behavior should still be verified on an actual iOS 10.3.4 device because no old-iOS simulator is included.

The database and application containers use the same credentials from `.env`. PostgreSQL data is kept in the `postgres_data` Docker volume and downloaded leaflet scans are kept in `downloaded_leaflets/`. Stop the stack with `docker compose down`; this keeps the database volume.

The scraper container runs `main.py` daily at 02:00 UTC. It reads all active leaflet links, skips store/leaflet IDs already recorded in PostgreSQL, then analyzes up to three of the newest remaining leaflets per store (newest numeric Blix ID first). Unresolved Blix image URL templates are ignored; if a real page still fails to download, that leaflet is not recorded and will be retried later. Run it immediately with `docker compose run --rm scraper /app/scripts/run_scraper.sh`; monitor scheduled and manual runs with `docker compose logs -f scraper`. If the stack was already running before you added the importer, run `bash scripts/setup.sh` again; the import is skipped if the database already has offers.

## Import existing data once

To migrate the previous `offers_output.json` file into PostgreSQL manually, run this from the repository root. `--only-if-empty` prevents it from overwriting data on later setup runs:

```bash
docker compose run --rm -v "$PWD/offers_output.json:/app/legacy_offers.json:ro" api \
  python /app/scripts/import_legacy_json.py /app/legacy_offers.json --only-if-empty
```

The importer reads the old export but does not write JSON. Normal scraper runs persist directly to PostgreSQL.

## API

When `ALLOW_REGISTRATION=true`, register at `POST /api/auth/register` with `{"email":"you@example.com","password":"at-least-12-characters"}`. Otherwise registration returns HTTP 403. Existing users can obtain a token at `POST /api/auth/token`. Both successful operations return an `access_token`. Send it as `Authorization: Bearer <access_token>` for the authenticated endpoints. Tokens expire after `TOKEN_TTL_DAYS` days.

- `GET /api/stores/{store}/latest` — latest leaflet and its offers.
- `GET /api/stores/{store}/latest/offers?category=meat` — latest store offers, optionally filtered by category or `q`.
- `GET /api/offers/latest?store=lidl&category=meat` — same latest-offers query by store.
- `GET /api/offers?q=milk&store=lidl&category=dairy&limit=30&offset=0` — paginated search across currently valid offers by default. Duplicate same-store promotions across leaflets appear once in Search (the newest copy is used), while each leaflet keeps its own offer record. Set `include_expired=true` to include expired or undated legacy offers.
- Search also matches common Polish inflections, so `piwo` finds offer text containing `piwa`, `piwem`, or `piwie`.
- `GET /api/stores` and `GET /api/categories` — filter choices.
- `GET /api/auth/config` — reports whether public registration is enabled.
- `GET /docs` — interactive API documentation.

Offer reads do not modify the database. Registration and token issuance only write account/token records.

Run the database/auth behavior tests with `python -m unittest discover -s tests`.
