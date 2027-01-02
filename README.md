# Promocje Skrapper

Promocje Skrapper is an independent, non-commercial project that organizes public supermarket promotion leaflets. It is not a retailer, sells no products, and is not affiliated with or endorsed by the listed supermarkets. The home page describes the project; latest leaflets (`/leaflets`) and offer search (`/search`) are open read-only pages. Search results link to the exact leaflet page where each promotion was found. The **API** page (`/api-guide`) explains endpoints and integration details. Programmatic data endpoints require a dedicated API key; account login/registration, key creation/revocation, and usage charts live on the separate API Access page (`/api-access`). Contact: Bohdan.zakhandrevych@bozbase.com.

## Run the app (including iOS 10.3.4 Safari)

The React app is pinned to React 18.3.1 and production builds include a Vite legacy bundle transpiled for iOS Safari 10.3+, with usage-based JavaScript polyfills. The CSS includes fallbacks for older Safari layout support. Public registration is disabled by default with `ALLOW_REGISTRATION=false`.
The Regular / Lada Tradycyjna viewer controls are hidden by default with `SHOW_BIEDRONKA_VARIANTS=false`; classification and stored data remain intact.

1. Install Docker with Compose v2. On Windows, start Docker Desktop and run the Bash setup from WSL.
2. If `.env` does not exist, copy `.env.example` to `.env`. If it already exists, merge the missing settings from `.env.example` without replacing your existing `GEMINI_API_KEY`.
3. Set a unique strong `POSTGRES_PASSWORD` and ensure `GEMINI_API_KEY` is set.
4. From the repository root, run `bash scripts/setup.sh`. It starts the stack and imports `offers_output.json` only if the database has no offers yet. If you start with `docker compose up --build -d` instead, run the one-time import command below.
5. On the host, open `http://localhost:8080` (or your configured `WEB_PORT`). The home page is About; use the top-right **Menu** to open Latest leaflets, Search offers, About, API documentation, or API access. Browsing does not require an account. To create the first API account, temporarily set `ALLOW_REGISTRATION=true`, run `docker compose up -d --force-recreate api`, register on the API access page, then set it back to `false` and recreate the API.

Set `ALLOW_REGISTRATION=true` in `.env` only while you want public signups. Set it to `false` (the default) to hide the registration option on API Access and make `POST /api/auth/register` return HTTP 403. Public offer browsing does not depend on registration.

To use it on an iPhone, connect the phone and host computer to the same trusted Wi-Fi, then open `http://<host-computer-LAN-IP>:8080` in Safari. Do not use `localhost` on the phone; that points back to the phone itself. This default setup uses HTTP, so only use it on a trusted private network; put an HTTPS reverse proxy in front of it for internet access.

The production build includes an iOS 10.3 legacy bundle and polyfills. The local production build verifies that those legacy artifacts are generated; final layout and login/search behavior should still be verified on an actual iOS 10.3.4 device because no old-iOS simulator is included.

## Public domain routing

The production configuration separates three HTTPS hostnames:

| Hostname | Purpose |
| --- | --- |
| `promocjeskrapper.bozbase.com` | Public About page, leaflets, search, images, and anonymous `/api/public/...` viewer routes |
| `api.promocjeskrapper.bozbase.com` | API guide, interactive docs, registration/login, API key management, and usage |
| `endpoints.promocjeskrapper.bozbase.com` | Developer data routes under `/api/...`; each request requires a valid API key |

Point all three hostnames through the HTTPS reverse proxy to the web container and preserve the original `Host` header so Nginx can route each host. The server-specific `docker-compose.server.yml` attaches only the web container to the existing external proxy network (default `edge`) with the stable DNS alias `promocjeskrapper-web`; the database, API, and scraper stay private on the project network. The override removes the web container's published host port, so requests go through the existing reverse proxy. `docker/promocjeskrapper-reverse-proxy.conf` is a standalone snippet to add to the existing Nginx configuration; it adds only these three virtual hosts and does not replace the other server blocks. Set `PROXY_DOCKER_NETWORK=edge` in the server `.env` to match the external network. If changing the public hostnames, update both the app origins and this snippet. CORS is automatically limited to the public-site and API-portal origins.

On the server, add `docker/promocjeskrapper-reverse-proxy.conf` into the directory mounted at `/etc/nginx/conf.d` (or append its contents to the existing included config), then validate and reload the existing proxy:

```bash
docker exec prod-reverse-proxy-1 nginx -t
docker exec prod-reverse-proxy-1 nginx -s reload
```

This configures the app-facing HTTP proxy only. If HTTPS terminates in a separate Nginx container, its existing port-443 virtual host must also recognize all three names and forward them to the app-facing proxy while preserving `Host` and `X-Forwarded-Proto`. For this server's HTTPS proxy, add `api.promocjeskrapper.bozbase.com` and `endpoints.promocjeskrapper.bozbase.com` to the existing `server_name promocjeskrapper.bozbase.com;` block that forwards to `wireguard:18080`. Make sure the certificate served by that block is valid for all three hostnames. Otherwise, the catch-all HTTPS block may close unknown-host requests, which browsers report as a connection reset. Validate and reload the HTTPS proxy container as well.

Deploy with the base and server Compose files together for every Compose command:

```bash
docker compose -f docker-compose.yml -f docker-compose.server.yml up -d --wait db
bash scripts/restore_deployment.sh /path/to/promocje-deployment-bundle.tar.gz
docker compose -f docker-compose.yml -f docker-compose.server.yml up --build -d
```

For ongoing updates, run `docker compose -f docker-compose.yml -f docker-compose.server.yml pull` if using published images, or `docker compose -f docker-compose.yml -f docker-compose.server.yml up --build -d` to rebuild from the code. Check status and logs with `docker compose -f docker-compose.yml -f docker-compose.server.yml ps` and `docker compose -f docker-compose.yml -f docker-compose.server.yml logs -f api web scraper`. Do not run `docker compose down -v`; it deletes the database volume.

The public viewer routes are intentionally anonymous and remain callable with `curl`; CORS only controls browser requests and is not authentication. Developer routes on the endpoints hostname return `401` when the API key is missing, invalid, or revoked. CORS allows browser clients from the site and API portal only; it does not prevent non-browser clients that have a valid key.

## Search engine indexing

The site publishes page-specific titles/descriptions, structured site metadata, `robots.txt`, and `sitemap.xml`. API data and image routes are excluded from crawling; the human-readable API guide remains indexable. Production origins default to the three `bozbase.com` hostnames above. Make the site reachable from the public internet, then verify the domain and submit the main site's `/sitemap.xml` in Google Search Console or the equivalent search-engine webmaster tools. A `localhost` or private-LAN deployment cannot be indexed, and search placement is not guaranteed. The API is independent and unofficial, not a Biedronka, Lidl, or Kaufland-operated API.

The database and application containers use the same credentials from `.env`. PostgreSQL data is kept in the `postgres_data` Docker volume and downloaded leaflet scans are kept in `downloaded_leaflets/`. Stop the stack with `docker compose down`; this keeps the database volume.

## Move the existing data to a server

The export is a compressed PostgreSQL custom-format dump, not JSON: this preserves the schema, offers, leaflets, API accounts/keys, and usage data without re-analyzing or re-scraping them. It also packages `downloaded_leaflets/`, which contains the page images referenced by the database.

With the source stack running and the scraper idle, create the transfer bundle:

```bash
bash scripts/export_deployment.sh
```

By default this creates a private `backups/promocje-deployment-<UTC timestamp>.tar.gz` file. You can provide a different output path as the first argument. Transfer the bundle securely (for example, with `scp`); it contains account records and must not be committed or shared publicly. The `backups/` directory is ignored by Git and excluded from Docker build contexts.

On the server, place the same project code in its deployment directory, create `.env` from `.env.example`, and set the server's database credentials, Gemini key, and domain configuration. If the latest code changes are not pushed to your Git remote, copy the current project files to the server rather than cloning an older revision. Do not start the API before restoring. Copy the bundle to the server, then run:

```bash
docker compose -f docker-compose.yml -f docker-compose.server.yml up -d --wait db
bash scripts/restore_deployment.sh /path/to/promocje-deployment-bundle.tar.gz
docker compose -f docker-compose.yml -f docker-compose.server.yml up --build -d
```

Restore only proceeds when the target PostgreSQL database has no application tables and `downloaded_leaflets/` is absent or empty; it refuses to overwrite existing data. The bundle contains the database and leaflet images, not `.env` secrets or application source code. After restoring, the scraper can continue its normal schedule; already-recorded leaflet IDs remain in PostgreSQL and are skipped.

The scraper container runs `main.py` daily at 05:00 Europe/Warsaw time. The cron container uses the `Europe/Warsaw` time zone, so the run follows local daylight-saving time changes. This is a predictable off-peak schedule, not a guarantee of lower Gemini demand or fewer provider errors. It reads active leaflet links, skips store/leaflet IDs already recorded in PostgreSQL, then analyzes up to three of the newest remaining leaflets per store (newest numeric Blix ID first). The cover page is downloaded and analyzed by itself before subsequent pages, to identify Biedronka's `regular` versus `traditional_counter` type and capture the magazine's overall validity dates first. Remaining pages are sent in batches of five by default; change `SCRAPER_BATCH_SIZE` in `.env` if needed. The extractor asks Gemini for every identifiable offer, structured broad categories and AI-assigned subcategories, and null rather than a false zero price when a multi-buy deal's per-item price cannot be determined. Missing offer-specific validity dates inherit the leaflet dates. Unresolved Blix image URL templates are ignored; if a real page still fails to download, that leaflet is not recorded and will be retried later. Run it immediately with `docker compose run --rm scraper /app/scripts/run_scraper.sh`; monitor scheduled and manual runs with `docker compose logs -f scraper`.

## Import existing data once

To migrate the previous `offers_output.json` file into PostgreSQL manually, run this from the repository root. `--only-if-empty` prevents it from overwriting data on later setup runs:

```bash
docker compose run --rm -v "$PWD/offers_output.json:/app/legacy_offers.json:ro" api \
  python /app/scripts/import_legacy_json.py /app/legacy_offers.json --only-if-empty
```

The importer reads the old export but does not write JSON. Normal scraper runs persist directly to PostgreSQL.

## API

The web viewer uses anonymous, read-only `/api/public/...` routes on the public site hostname. Developer data endpoints under `/api/...` are served on `endpoints.promocjeskrapper.bozbase.com` and require a dedicated API key in `Authorization: Bearer <api_key>`. Create an account on `api.promocjeskrapper.bozbase.com/api-access` (registration is controlled by `ALLOW_REGISTRATION`), sign in, and create one or more named keys. A key is displayed only once; only its prefix and last-used time are retained for display. Revoke a lost key from the same page. Account login tokens expire after `TOKEN_TTL_DAYS`; API keys remain valid until revoked.

- `GET /api/public/stores` and `/api/public/categories` — filter choices for the public website.
- `GET /api/public/category-tree` — AI-assigned parent categories with expandable subcategories; legacy category names are preserved under `Legacy: <category>`.
- `GET /api/public/config` — public viewer feature flags.
- `GET /api/public/stores/{store}/latest?store_variant=traditional_counter` — newest matching magazine and pages; variant filter is optional.
- `GET /api/public/leaflets/{leaflet_id}/offers?store=biedronka` — all analyzed offers and page images for a leaflet ID; WebP page images include `fallback_url` JPEGs for older browsers. Omit `store` only if that ID is unique across stores. Protected variants are `GET /api/leaflets/{leaflet_id}/offers?store=biedronka` and `GET /api/stores/{store}/leaflets/{leaflet_id}/offers`.
- `GET /api/public/offers?q=milk&store=lidl&category=dairy&limit=30&offset=0` — public viewer search.
- Clear bundle mechanics are normalized to the effective average discount per item across the required quantity: `2+1 gratis` is 33%, `drugi 84% taniej` is 42%, and `trzeci za 1 zł` is calculated using the regular price. Ambiguous offers like `10+10` are not treated as free-item deals.
- Add `promotion_date=2027-01-01` to show offers whose promotion is valid on that calendar date; the search page also has a date picker. Without it, the viewer shows promotions valid today. `include_expired=true` adds expired and undated legacy offers but does not add future-dated promotions.
- Repeat `category_filter=parent::subcategory` to search selected subcategories across multiple parent categories. `sort_by` supports `newest`, `value`, `validity_asc`, `validity_desc`, `discount_desc`, and `discount_asc`. Discount sorting uses inferred effective percentages for clear free-item promotions and places offers without a known discount last. Existing `category` and category list endpoints remain supported.
- `GET /api/stores` and `/api/categories` — API-key protected filter choices.
- `GET /api/stores/{store}/latest?store_variant=traditional_counter` — API-key protected latest magazine.
- `GET /api/stores/{store}/latest/offers?category=meat` — latest store offers, optionally filtered by category, variant, or `q`.
- `GET /api/offers/latest?store=lidl&category=meat` — same latest-offers query by store.
- `GET /api/offers?q=milk&store=lidl&category=dairy&limit=30&offset=0` — API-key protected paginated search across currently valid offers by default. Search consolidates offers with the same store, normalized name, and promotional price, returning the copy with the most populated details. Source offers remain available in their leaflets. Set `include_expired=true` to include expired or undated legacy offers, but not future-dated offers.
- Search matches query words in any order, ignores Polish diacritics, and tolerates small spelling mistakes. Common Polish inflections are matched, so `piwo` finds `piwa`; chicken-leg terms such as `noga`, `udo`, `udko`, and `podudzie` are treated as related search terms.
- An offer whose multi-buy price cannot be reliably determined returns `promo_price_pln: null`, not `0`; printed mechanics and terms remain available in `promo_mechanism` and `notes`.
- `GET /api/store-variants?store=biedronka` — API-key protected store variants.
- `GET /api/auth/config` — reports whether registration is enabled.
- `POST /api/auth/api-keys`, `GET /api/auth/api-keys`, `DELETE /api/auth/api-keys/{id}` — account-token protected key management.
- `GET /api/auth/usage` — account-token protected 90-day daily request totals, endpoint counts, and HTTP status-code totals. Only requests made with your API keys are counted.
- `GET /docs` — interactive API documentation.

For example, after creating a key on the API portal:

```bash
curl -H "Authorization: Bearer YOUR_API_KEY" \
  "https://endpoints.promocjeskrapper.bozbase.com/api/offers?q=piwo&limit=20"
```

The Biedronka scraper checks page 1 for an explicit “lada tradycyjna” label. Those magazines are stored as `traditional_counter`; if no label is detected, they are stored as `regular`. Existing magazines default to `regular` until they are analyzed again. The viewer hides Regular / Lada Tradycyjna selectors and labels by default; set `SHOW_BIEDRONKA_VARIANTS=true` in `.env` and recreate the API and web services to show them. The classification and API filter support remain available while the viewer flag is off.

Offer reads do not modify the database. API usage is stored as daily aggregates by key, endpoint, and response code; rows older than 90 days are removed as new requests are recorded.

Run the database/auth behavior tests with `python -m unittest discover -s tests`.
