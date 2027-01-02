import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

const TOKEN_KEY = "offers_access_token";
const money = new Intl.NumberFormat("pl-PL", { style: "currency", currency: "PLN" });
const storeLabels = { biedronka: "Biedronka", lidl: "Lidl", kaufland: "Kaufland" };
const fields = [
  ["brand", "Brand"],
  ["category", "Category"],
  ["subcategory", "Subcategory"],
  ["pack_size", "Pack size"],
  ["unit_price", "Unit price"],
  ["promo_mechanism", "Promotion"],
  ["loyalty_required", "Loyalty required"],
  ["purchase_limit", "Purchase limit"],
  ["valid_dates", "Valid dates"],
  ["notes", "Notes"],
];

function formatStoreName(store) {
  const name = String(store || "").trim();
  return storeLabels[name.toLowerCase()] || (name ? name[0].toUpperCase() + name.slice(1) : "");
}

function formatApiError(body, status) {
  const detail = body && body.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((item) => {
      if (typeof item === "string") return item;
      if (!item || typeof item !== "object") return String(item);
      const location = Array.isArray(item.loc) ? item.loc.filter((part) => part !== "body").join(".") : "";
      const message = typeof item.msg === "string" ? item.msg : "Invalid input.";
      return location ? `${location}: ${message}` : message;
    }).filter(Boolean);
    if (messages.length) return messages.join(" ");
  }
  if (detail && typeof detail === "object") {
    for (const key of ["message", "msg", "error"]) {
      if (typeof detail[key] === "string" && detail[key]) return detail[key];
    }
  }
  return `Request failed (${status}).`;
}

async function api(path, options = {}, useAccountToken = true) {
  const headers = new Headers(options.headers || {});
  const token = useAccountToken ? sessionStorage.getItem(TOKEN_KEY) : null;
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (options.body) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...options, headers });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401) {
      sessionStorage.removeItem(TOKEN_KEY);
      window.dispatchEvent(new Event("offers-unauthorized"));
    }
    throw new Error(formatApiError(body, response.status));
  }
  return body;
}

function OfferCard({
  offer,
  showVariantLabel = false,
  showSourceLink = false,
  siteURL = window.location.origin,
}) {
  const sourcePageURL = offer.store && offer.leaflet_id && offer.page_number
    ? `${siteURL}/leaflets?${new URLSearchParams({
      store: offer.store,
      leaflet_id: String(offer.leaflet_id),
      page: String(offer.page_number),
    })}#leaflet-page-${offer.page_number}`
    : null;

  return (
    <article className="offer">
      <div className="offer-title">
        <div className="offer-heading">
          {offer.store && <span className="store-badge">
            {formatStoreName(offer.store)}
            {showVariantLabel && offer.store_variant === "traditional_counter" ? " · Lada Tradycyjna" : ""}
          </span>}
          <h3>{offer.product_name || "Unnamed product"}</h3>
        </div>
        {offer.value_score != null && <span className="score">Value {offer.value_score}/10</span>}
      </div>
      <div className="price-row">
        <strong className="price">
          {typeof offer.promo_price_pln === "number" ? money.format(offer.promo_price_pln) : "Price not specified"}
        </strong>
        {offer.regular_price_pln != null && (
          <span className="regular">Regular {money.format(Number(offer.regular_price_pln))}</span>
        )}
        {offer.discount_percent != null && <span className="discount">−{offer.discount_percent}%</span>}
      </div>
      <dl className="offer-fields">
        {fields.map(([key, label]) =>
          offer[key] ? (
            <div className={key === "notes" ? "wide" : ""} key={key}>
              <dt>{label}</dt>
              <dd>{offer[key]}</dd>
            </div>
          ) : null,
        )}
      </dl>
      {showSourceLink && sourcePageURL && (
        <a className="offer-source-link" href={sourcePageURL}>
          View source leaflet page {offer.page_number}
        </a>
      )}
    </article>
  );
}

function ApiAccessPage({ apiPortalURL, apiEndpointsURL }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [registrationEnabled, setRegistrationEnabled] = useState(false);
  const [accountToken, setAccountToken] = useState(Boolean(sessionStorage.getItem(TOKEN_KEY)));
  const [keys, setKeys] = useState([]);
  const [usage, setUsage] = useState({ total_requests: 0, days: [], by_endpoint: [], by_status: [] });
  const [keyName, setKeyName] = useState("");
  const [createdKey, setCreatedKey] = useState("");
  const [refreshUsage, setRefreshUsage] = useState(0);

  useEffect(() => {
    let active = true;
    api("/api/auth/config")
      .then((config) => {
        if (active) setRegistrationEnabled(config.registration_enabled);
      })
      .catch((requestError) => {
        if (active) setError(requestError.message);
      });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!accountToken) return undefined;
    let active = true;
    Promise.all([api("/api/auth/api-keys"), api("/api/auth/usage")])
      .then(([keyData, usageData]) => {
        if (active) {
          setKeys(keyData);
          setUsage(usageData);
          setError("");
        }
      })
      .catch((requestError) => { if (active) setError(requestError.message); });
    const handleUnauthorized = () => {
      if (active) {
        setAccountToken(false);
        setKeys([]);
      }
    };
    window.addEventListener("offers-unauthorized", handleUnauthorized);
    return () => {
      active = false;
      window.removeEventListener("offers-unauthorized", handleUnauthorized);
    };
  }, [accountToken, refreshUsage]);

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const path = mode === "register" ? "/api/auth/register" : "/api/auth/token";
      const token = await api(path, {
        method: "POST",
        body: JSON.stringify({ email, password }),
      });
      sessionStorage.setItem(TOKEN_KEY, token.access_token);
      setAccountToken(true);
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setBusy(false);
    }
  }

  async function createKey(event) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setCreatedKey("");
    try {
      const result = await api("/api/auth/api-keys", {
        method: "POST",
        body: JSON.stringify({ name: keyName.trim() || "My API key" }),
      });
      setCreatedKey(result.api_key);
      setKeyName("");
      setRefreshUsage((value) => value + 1);
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setBusy(false);
    }
  }

  async function revokeKey(keyId) {
    setError("");
    try {
      await api(`/api/auth/api-keys/${keyId}`, { method: "DELETE" });
      setKeys((current) => current.filter((key) => key.id !== keyId));
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  if (accountToken) {
    const values = usage.days.map((item) => item.requests);
    const maxValue = Math.max(1, ...values);
    const chartPoints = values.map((value, index) => {
      const x = values.length > 1 ? (index / (values.length - 1)) * 600 : 300;
      const y = 110 - (value / maxValue) * 100;
      return `${x},${y}`;
    }).join(" ");
    return (
      <section>
        <div className="page-heading">
          <div><span className="eyebrow">DEVELOPER</span><h1>API access &amp; usage</h1></div>
          <button type="button" onClick={() => { sessionStorage.removeItem(TOKEN_KEY); setAccountToken(false); setKeys([]); }}>Sign out</button>
        </div>
        <p className="subtle">Use API keys for programmatic access. Keys are shown only once when created; revoke them here any time.</p>
        {error && <p className="error">{error}</p>}
        <div className="api-dashboard">
          <section className="panel api-panel">
            <div className="panel-head"><h2>Requests · last 90 days</h2><strong>{usage.total_requests}</strong></div>
            <div className="usage-chart">
              {values.length ? <svg viewBox="0 0 600 120" role="img" aria-label="Daily API request counts over the past 90 days">
                <line x1="0" y1="110" x2="600" y2="110" stroke="#dce4de" />
                <line x1="0" y1="60" x2="600" y2="60" stroke="#dce4de" />
                <polyline points={chartPoints} fill="none" stroke="#17653e" strokeWidth="3" />
              </svg> : <p className="subtle">No API requests yet.</p>}
              {usage.days.length > 1 && <div className="chart-labels"><span>{usage.days[0].date}</span><span>{usage.days[usage.days.length - 1].date}</span></div>}
            </div>
          </section>
          <section className="panel api-panel">
            <div className="panel-head"><h2>HTTP status codes</h2></div>
            <div className="usage-breakdown">
              {usage.by_status.length ? usage.by_status.map((item) => (
                <div key={item.status_code}><span className={`status-code status-${Math.floor(item.status_code / 100)}xx`}>{item.status_code}</span><span>{item.requests} requests</span></div>
              )) : <p className="subtle">No API requests recorded.</p>}
            </div>
          </section>
          <section className="panel api-panel">
            <div className="panel-head"><h2>Requests by endpoint</h2></div>
            <div className="usage-breakdown">
              {usage.by_endpoint.length ? usage.by_endpoint.map((item) => (
                <div key={item.endpoint}><code>{item.endpoint}</code><span>{item.requests}</span></div>
              )) : <p className="subtle">No API requests recorded.</p>}
            </div>
          </section>
          <section className="panel api-panel">
            <div className="panel-head"><h2>Your API keys</h2></div>
            <form className="api-key-form" onSubmit={createKey}>
              <label>Key name<input value={keyName} onChange={(event) => setKeyName(event.target.value)} maxLength={100} placeholder="e.g. Home dashboard" /></label>
              <button className="primary" disabled={busy}>{busy ? "Creating…" : "Create API key"}</button>
            </form>
            {createdKey && <div className="new-key">
              <strong>Copy this key now. It cannot be shown again.</strong>
              <input aria-label="New API key" readOnly value={createdKey} onFocus={(event) => event.target.select()} />
            </div>}
            <div className="api-key-list">
              {keys.map((key) => <div className="api-key-row" key={key.id}>
              <div><strong>{key.name}</strong><code>{key.key_prefix}…</code><small>Created {new Date(key.created_at).toLocaleDateString()}</small><small>{key.last_used_at ? `Last used ${new Date(key.last_used_at).toLocaleString()}` : "Not used yet"}</small></div>
                <button type="button" onClick={() => revokeKey(key.id)}>Revoke</button>
              </div>)}
              {!keys.length && <p className="subtle">No active API keys.</p>}
            </div>
          </section>
        </div>
        <section className="panel api-panel api-usage-docs">
          <div className="panel-head"><h2>API usage</h2><a href={`${apiPortalURL}/docs`}>Open interactive API docs</a></div>
          <p>Send your key using <code>Authorization: Bearer YOUR_API_KEY</code>.</p>
          <pre><code>{`curl -H "Authorization: Bearer YOUR_API_KEY" \\\n  "${apiEndpointsURL}/api/offers?q=piwo&limit=20"`}</code></pre>
          <p className="subtle">Data endpoints require an API key. Usage is counted by day, endpoint, and HTTP response code; detailed totals are retained for 90 days.</p>
        </section>
      </section>
    );
  }

  return (
    <section className="api-access-page">
      <div className="page-heading"><div><span className="eyebrow">DEVELOPER</span><h1>API access</h1></div></div>
      <div className="api-access-grid">
        <section className="panel api-panel">
          <div className="panel-head"><h2>{mode === "register" ? "Create API account" : "Sign in to API tools"}</h2></div>
          <form className="api-key-form api-auth-form" onSubmit={submit}>
            <label>Email<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label>
            <label>Password<input type="password" autoComplete={mode === "register" ? "new-password" : "current-password"} minLength={mode === "register" ? 12 : 1} required value={password} onChange={(event) => setPassword(event.target.value)} /></label>
            {mode === "register" && <small>Use at least 12 characters.</small>}
            {error && <p className="error">{error}</p>}
            <button className="primary" disabled={busy}>{busy ? "Please wait…" : mode === "register" ? "Register" : "Sign in"}</button>
            {registrationEnabled && <button className="link-button" type="button" onClick={() => { setError(""); setMode(mode === "register" ? "login" : "register"); }}>
              {mode === "register" ? "Already registered? Sign in" : "Create an account"}
            </button>}
          </form>
          {!registrationEnabled && <p className="subtle">Public registration is disabled. Ask the administrator to create an account or enable registration.</p>}
        </section>
        <section className="panel api-panel api-usage-docs">
          <div className="panel-head"><h2>How API keys work</h2></div>
          <p>Sign in or register here, create a key, and send it as a Bearer token in your API request. Keys can be revoked from your dashboard.</p>
          <p>Browsing leaflets and searching offers on this website remains open and does not require an API key.</p>
          <p><a href={`${apiPortalURL}/api-guide`}>Read the API integration guide and examples</a></p>
          <p><a href={`${apiPortalURL}/docs`}>Open interactive endpoint schemas</a></p>
        </section>
      </div>
    </section>
  );
}

function AboutPage({ siteURL, apiPortalURL }) {
  return (
    <section className="about-page">
      <div className="about-hero">
        <div className="about-hero-copy">
          <span className="about-kicker">INDEPENDENT · NON-COMMERCIAL</span>
          <h1>Promotions, in one clear place.</h1>
          <p>Browse Biedronka, Lidl, and Kaufland leaflets, search current promotions, or connect an app to the independent, unofficial read-only offers API.</p>
          <div className="about-actions">
            <a className="primary" href={`${siteURL}/leaflets`}>Browse leaflets</a>
            <a className="about-secondary" href={`${apiPortalURL}/api-guide`}>Developer API</a>
          </div>
        </div>
        <div className="about-hero-art" aria-hidden="true">
          <div className="about-promo-card">
            <span>WEEKLY PICKS</span>
            <strong>Good offers.<br />Less searching.</strong>
            <small>Leaflets · Search · API</small>
          </div>
        </div>
      </div>

      <div className="about-section-title">
        <span className="eyebrow">HOW IT WORKS</span>
        <h2>Open for browsing. Simple to integrate.</h2>
      </div>
      <div className="about-cards">
        <article className="about-info-card">
          <span className="about-card-number">01</span>
          <h3>Browse without an account</h3>
          <p>Leaflets and offer search are public and read-only. Search filters by store, category, and promotion text.</p>
        </article>
        <article className="about-info-card">
          <span className="about-card-number">02</span>
          <h3>Connect with the API</h3>
          <p>Public read-only requests need no key. Create a dedicated key for protected developer endpoints; revoke keys at any time.</p>
        </article>
        <article className="about-info-card">
          <span className="about-card-number">03</span>
          <h3>See request activity</h3>
          <p>The API dashboard summarizes requests by day, endpoint, and HTTP status for the last 90 days.</p>
        </article>
      </div>

      <aside className="noncommercial-notice">
        <strong>Independent and non-commercial</strong>
        <p>This project is not a retailer and sells no products. It is not affiliated with or endorsed by the supermarkets listed. Retailer names, trademarks, and promotion details belong to their respective owners. Always confirm prices and terms with the retailer.</p>
        <p>Contact: <a href="mailto:Bohdan.zakhandrevych@bozbase.com">Bohdan.zakhandrevych@bozbase.com</a></p>
      </aside>
    </section>
  );
}

function ApiGuidePage({ siteURL, apiPortalURL, apiEndpointsURL }) {
  return (
    <section className="api-guide">
      <header className="api-guide-hero">
        <span className="about-kicker">DEVELOPER DOCUMENTATION</span>
        <h1>Promocje Skrapper API</h1>
        <p>Independent, unofficial read-only HTTP endpoints for public Biedronka, Lidl, and Kaufland leaflets and promotion offers. This is not an official retailer API.</p>
        <div className="about-actions">
          <a className="primary" href={`${apiPortalURL}/api-access`}>Manage API keys</a>
          <a className="about-secondary" href={`${apiPortalURL}/docs`}>Open interactive docs</a>
        </div>
      </header>

      <section className="api-guide-section">
        <div className="about-section-title">
          <span className="eyebrow">ACCESS</span>
          <h2>Public browsing and developer access</h2>
        </div>
        <div className="api-guide-cards">
          <article className="api-guide-card">
            <span className="about-card-number">NO KEY</span>
            <h3>Public viewer API</h3>
            <p>Anonymous, read-only endpoints power the website and are suitable for trying basic queries.</p>
            <code>GET /api/public/offers</code>
          </article>
          <article className="api-guide-card">
            <span className="about-card-number">BEARER KEY</span>
            <h3>Developer API</h3>
            <p>Protected data endpoints require a dedicated key from API Access. Account login tokens are not API keys.</p>
            <code>Authorization: Bearer YOUR_API_KEY</code>
          </article>
        </div>
        <p className="api-guide-note">Keys are shown once when created. Store them server-side, do not commit them, and revoke them if exposed. Public registration is disabled by default; ask the administrator for access.</p>
      </section>

      <section className="api-guide-section">
        <div className="about-section-title">
          <span className="eyebrow">QUICK START</span>
          <h2>Search offers with cURL</h2>
        </div>
        <div className="api-example-grid">
          <article className="api-example-card">
            <h3>Public, no key</h3>
            <p>Search Lidl offers for beer. Use <code>limit</code> and <code>offset</code> to paginate.</p>
            <pre><code>{`curl -G \"${siteURL}/api/public/offers\" \\\n  --data-urlencode \"q=piwo\" \\\n  --data-urlencode \"store=lidl\" \\\n  --data-urlencode \"limit=20\"`}</code></pre>
          </article>
          <article className="api-example-card">
            <h3>Protected, with API key</h3>
            <p>Create a key at <a href={`${apiPortalURL}/api-access`}>API Access</a>, then send it in the Authorization header.</p>
            <pre><code>{`curl -G \"${apiEndpointsURL}/api/offers\" \\\n  -H \"Authorization: Bearer YOUR_API_KEY\" \\\n  --data-urlencode \"q=piwo\" \\\n  --data-urlencode \"store=lidl\"`}</code></pre>
          </article>
        </div>
        <article className="api-example-card api-fetch-example">
          <h3>JavaScript example (server-side only)</h3>
          <p>Keep the key in a server environment variable; do not embed it in a public website or mobile app.</p>
          <pre><code>{`const url = \"${apiEndpointsURL}/api/offers?q=piwo&limit=20\";\nconst response = await fetch(url, {\n  headers: { Authorization: \`Bearer \${process.env.PROMOCJE_API_KEY}\` }\n});\nif (!response.ok) throw new Error(\`API returned \${response.status}\`);\nconst page = await response.json();\nconsole.log(page.total, page.items);`}</code></pre>
        </article>
      </section>

      <section className="api-guide-section">
        <div className="about-section-title">
          <span className="eyebrow">REFERENCE</span>
          <h2>Endpoints and response shapes</h2>
        </div>
        <div className="api-reference-grid">
          <article className="api-reference-card">
            <h3>Search</h3>
            <p><code>GET /api/public/offers</code> or protected <code>GET /api/offers</code></p>
            <p>Returns <code>{"{ items: [...], total: number }"}</code>. Each item includes its retailer, product name, promotional price, and available offer details.</p>
          </article>
          <article className="api-reference-card">
            <h3>Latest leaflet</h3>
            <p><code>{"GET /api/public/stores/{store}/latest"}</code> or protected <code>{"GET /api/stores/{store}/latest"}</code></p>
            <p>Returns leaflet metadata, page image URLs, and offers grouped by page. WebP scans include a JPEG fallback for older browsers.</p>
          </article>
          <article className="api-reference-card">
            <h3>Leaflet by ID</h3>
            <p><code>{"GET /api/public/leaflets/{leaflet_id}/offers?store=biedronka"}</code></p>
            <p>Returns every analyzed offer and page image for a specific leaflet number. The protected equivalent is <code>{"GET /api/leaflets/{leaflet_id}/offers?store=biedronka"}</code>. Provide the store when IDs overlap.</p>
          </article>
          <article className="api-reference-card">
            <h3>Category hierarchy</h3>
            <p><code>GET /api/public/category-tree</code> returns AI-assigned parent categories and their subcategories. Filter across any number of category/subcategory pairs by repeating <code>category_filter=parent::child</code>; old <code>category</code> filters remain supported.</p>
          </article>
          <article className="api-reference-card">
            <h3>Filters</h3>
            <ul>
              <li><code>q</code> — words can be in any order; Polish accents, common inflections, minor spelling mistakes, and supported product synonyms are matched.</li>
              <li><code>store</code>, <code>category</code> — narrow results.</li>
              <li><code>limit</code> — 1–100 (default 50); <code>offset</code> — default 0.</li>
              <li><code>include_expired=true</code> — include expired or undated promotions, but not future-dated promotions.</li>
              <li><code>promotion_date=YYYY-MM-DD</code> — only promotions valid on the selected calendar date.</li>
              <li><code>sort_by</code> — <code>newest</code>, <code>value</code>, <code>validity_asc</code>, <code>validity_desc</code>, <code>discount_desc</code>, or <code>discount_asc</code>.</li>
              <li><code>store_variant</code> — optional Biedronka magazine filter; API support remains available if viewer controls are hidden.</li>
            </ul>
          </article>
          <article className="api-reference-card">
            <h3>Search behavior and duplicates</h3>
            <p>Search consolidates copies with the same store, normalized name, and promotional price, returning the copy with the most populated details. Original per-leaflet records remain in the database, so the same promotion may still appear in separate source magazines.</p>
          </article>
        </div>
      </section>

      <section className="api-guide-section api-operations">
        <div>
          <span className="eyebrow">OPERATIONS</span>
          <h2>Errors, freshness, and usage</h2>
        </div>
        <ul>
          <li><code>401</code> — missing, invalid, or revoked key on a protected endpoint.</li>
          <li><code>404</code> — no leaflet is available for the requested store.</li>
          <li><code>422</code> — invalid parameter or value; check the response detail.</li>
          <li>Promotions are scraped on a daily schedule, so newly published retailer changes may not be immediate.</li>
          <li>API Access shows daily request counts by endpoint and status for 90 days.</li>
          <li>Use <code>/docs</code> for the live OpenAPI schema and try-it-out interface.</li>
        </ul>
      </section>
    </section>
  );
}

function SearchPage({ stores, categories, showStoreVariants, siteURL }) {
  const [query, setQuery] = useState("");
  const [store, setStore] = useState("");
  const [categoryFilters, setCategoryFilters] = useState([]);
  const [storeVariant, setStoreVariant] = useState("");
  const [sortBy, setSortBy] = useState("newest");
  const [promotionDate, setPromotionDate] = useState("");
  const [includeExpired, setIncludeExpired] = useState(false);
  const [result, setResult] = useState({ items: [], total: 0 });
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => {
    const params = new URLSearchParams({ limit: "30", offset: String(offset) });
    if (query.trim()) params.set("q", query.trim());
    if (store) params.set("store", store);
    categoryFilters.forEach((selection) => params.append("category_filter", selection));
    if (storeVariant) params.set("store_variant", storeVariant);
    params.set("sort_by", sortBy);
    if (promotionDate) params.set("promotion_date", promotionDate);
    if (includeExpired) params.set("include_expired", "true");
    let active = true;
    api(`/api/public/offers?${params}`, {}, false)
      .then((data) => { if (active) { setResult(data); setError(""); } })
      .catch((requestError) => { if (active) setError(requestError.message); });
    return () => { active = false; };
  }, [query, store, categoryFilters, storeVariant, sortBy, promotionDate, includeExpired, offset]);

  function updateFilter(setter) {
    return (event) => {
      setter(event.target.value);
      setOffset(0);
    };
  }

  return (
    <section>
      <div className="page-heading">
        <div><span className="eyebrow">DISCOVER</span><h1>Search all offers</h1></div>
        <span className="subtle">{result.total} matches</span>
      </div>
      <div className="search-filters">
        <label className="search-wide">Search products, brands, categories, or promotion
          <input type="search" value={query} onChange={updateFilter(setQuery)} placeholder="e.g. milk, kurczka, Lidl Plus…" />
        </label>
        <label>Store
          <select value={store} onChange={updateFilter(setStore)}>
            <option value="">All stores</option>
            {stores.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}
          </select>
        </label>
        <label>Sort offers
          <select value={sortBy} onChange={updateFilter(setSortBy)}>
            <option value="newest">Newest magazines</option>
            <option value="value">Best value score</option>
            <option value="discount_desc">Discount (highest first)</option>
            <option value="discount_asc">Discount (lowest first)</option>
            <option value="validity_asc">Promotion date (earliest first)</option>
            <option value="validity_desc">Promotion date (latest first)</option>
          </select>
        </label>
        <label>Promotions valid on
          <input
            type="date"
            value={promotionDate}
            onChange={updateFilter(setPromotionDate)}
            aria-describedby="promotion-date-help"
          />
        </label>
        <span className="subtle promotion-date-help" id="promotion-date-help">
          Leave blank to show promotions valid today.
        </span>
        {categories.length > 0 && <details className="category-filter-tree">
          <summary>Categories{subcategoryFilterLabel(categoryFilters)}</summary>
          <div className="category-filter-groups">
            {categories.map((group) => {
              const parentSelection = `${group.category}::`;
              return <fieldset key={group.category}>
                <legend>
                  <label>
                    <input
                      type="checkbox"
                      checked={categoryFilters.includes(parentSelection)}
                      onChange={() => {
                        setCategoryFilters((current) => categoryFilters.includes(parentSelection)
                          ? current.filter((value) => value !== parentSelection)
                          : [...current.filter((value) => !value.startsWith(`${group.category}::`)), parentSelection]);
                        setOffset(0);
                      }}
                    />
                    {group.category}
                  </label>
                </legend>
                {group.subcategories.map((subcategory) => {
                  const selection = `${group.category}::${subcategory}`;
                  return <label className="subcategory-option" key={selection}>
                    <input
                      type="checkbox"
                      checked={categoryFilters.includes(selection)}
                      onChange={() => {
                        setCategoryFilters((current) => {
                          const withoutParent = current.filter((value) => value !== parentSelection);
                          return withoutParent.includes(selection)
                            ? withoutParent.filter((value) => value !== selection)
                            : [...withoutParent, selection];
                        });
                        setOffset(0);
                      }}
                    />
                    {subcategory}
                  </label>;
                })}
              </fieldset>;
            })}
          </div>
        </details>}
        {showStoreVariants && <label>Leaflet type
          <select value={storeVariant} onChange={(event) => { setStoreVariant(event.target.value); setOffset(0); }}>
            <option value="">All leaflet types</option>
            <option value="regular">Regular store</option>
            <option value="traditional_counter">Lada Tradycyjna</option>
          </select>
        </label>}
        <label className="include-expired">
          <input
            type="checkbox"
            checked={includeExpired}
            onChange={(event) => { setIncludeExpired(event.target.checked); setOffset(0); }}
          />
          Include expired or undated promotions
        </label>
        {includeExpired && (
          <span className="subtle promotion-date-help">
            Future-dated promotions are still excluded.
          </span>
        )}
      </div>
      {error && <p className="error">{error}</p>}
      {result.items.length ? (
        <div className="search-results">{result.items.map((offer) => <OfferCard key={offer.id} offer={offer} showVariantLabel={showStoreVariants} showSourceLink siteURL={siteURL} />)}</div>
      ) : <div className="empty">No offers match these filters.</div>}
      <div className="pagination">
        <button disabled={offset === 0} onClick={() => setOffset(Math.max(offset - 30, 0))}>Previous</button>
        <span>{result.total ? `${offset + 1}–${Math.min(offset + result.items.length, result.total)} of ${result.total}` : "0 results"}</span>
        <button disabled={offset + 30 >= result.total} onClick={() => setOffset(offset + 30)}>Next</button>
      </div>
    </section>
  );
}

function subcategoryFilterLabel(filters) {
  return filters.length ? ` · ${filters.length} selected` : "";
}

function LeafletPage({ stores, showStoreVariants }) {
  const requestedParams = new URLSearchParams(window.location.search);
  const requestedLeafletId = requestedParams.get("leaflet_id");
  const requestedPage = requestedParams.get("page");
  const [store, setStore] = useState(requestedParams.get("store") || "");
  const [storeVariant, setStoreVariant] = useState("");
  const [leaflet, setLeaflet] = useState(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!store) return;
    let active = true;
    setLoading(true);
    const params = new URLSearchParams();
    if (storeVariant) params.set("store_variant", storeVariant);
    const query = params.toString();
    const leafletURL = requestedLeafletId
      ? `/api/public/stores/${encodeURIComponent(store)}/leaflets/${encodeURIComponent(requestedLeafletId)}/offers`
      : `/api/public/stores/${encodeURIComponent(store)}/latest${query ? `?${query}` : ""}`;
    api(leafletURL, {}, false)
      .then((data) => { if (active) { setLeaflet(data); setError(""); setLoading(false); } })
      .catch((requestError) => { if (active) { setLeaflet(null); setError(requestError.message); setLoading(false); } });
    return () => { active = false; };
  }, [store, storeVariant, refreshKey]);

  useEffect(() => {
    if (!leaflet || !requestedPage) return;
    document.getElementById(`leaflet-page-${requestedPage}`)?.scrollIntoView(true);
  }, [leaflet, requestedPage]);

  useEffect(() => {
    if (!store && stores.length) setStore(stores[0].name);
  }, [store, stores]);

  const pageCount = Math.max(
    leaflet?.pages_processed || 0,
    ...((leaflet?.local_pages || []).map((item) => item.number)),
    ...((leaflet?.offers || []).map((offer) => Number(offer.page_number))),
  );
  const pageNumbers = Array.from({ length: pageCount }, (_, index) => index + 1);

  return (
    <section>
      <div className="page-heading">
        <div><span className="eyebrow">LATEST LEAFLET</span><h1>Browse promotions</h1></div>
        <div className="leaflet-controls">
          <button type="button" disabled={!store} onClick={() => setRefreshKey((key) => key + 1)}>Refresh</button>
          <label>Store<select value={store} onChange={(event) => { setStore(event.target.value); setStoreVariant(""); }}>
            {stores.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}
          </select></label>
          {showStoreVariants && store === "biedronka" && <label>Magazine type<select value={storeVariant} onChange={(event) => setStoreVariant(event.target.value)}>
            <option value="">Latest of all types</option>
            <option value="regular">Regular store</option>
            <option value="traditional_counter">Lada Tradycyjna</option>
          </select></label>}
        </div>
      </div>
      {leaflet && <p className="subtle leaflet-meta">Leaflet {leaflet.leaflet_id} · {leaflet.validity || "Dates unavailable"} · {leaflet.offers_count} offers</p>}
      {error && <p className="error">{error}</p>}
      {loading ? <div className="panel empty">Loading leaflet…</div> : pageNumbers.length ? (
        <div className="magazine-pages">
          {pageNumbers.map((pageNumber) => {
            const pageImage = leaflet.local_pages.find((item) => item.number === pageNumber);
            const pageOffers = leaflet.offers.filter((offer) => Number(offer.page_number) === pageNumber);
            return (
              <section className="panel magazine-page" id={`leaflet-page-${pageNumber}`} key={pageNumber}>
                <div className="panel-head">
                  <h2>Page {pageNumber} / {pageCount}</h2>
                  <span className="subtle">{pageOffers.length} offers</span>
                </div>
                <div className="magazine-page-content">
                  <div className="magazine-image">
                    {pageImage ? (
                      <a href={pageImage.fallback_url || pageImage.url} target="_blank" rel="noreferrer">
                        <picture>
                          {pageImage.fallback_url && (
                            <source srcSet={pageImage.url} type="image/webp" />
                          )}
                          <img
                            src={pageImage.fallback_url || pageImage.url}
                            alt={`${formatStoreName(store)} leaflet ${leaflet.leaflet_id}, page ${pageNumber}`}
                          />
                        </picture>
                      </a>
                    ) : <div className="empty">Page scan not available.</div>}
                  </div>
                  {pageOffers.length > 0 && (
                    <div className="magazine-page-offers">
                      {pageOffers.map((offer) => <OfferCard key={offer.id} offer={offer} showVariantLabel={showStoreVariants} />)}
                    </div>
                  )}
                </div>
              </section>
            );
          })}
        </div>
      ) : <div className="panel empty">No pages are available for this leaflet.</div>}
    </section>
  );
}

function App() {
  const [stores, setStores] = useState([]);
  const [categories, setCategories] = useState([]);
  const [showStoreVariants, setShowStoreVariants] = useState(false);
  const [error, setError] = useState("");
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef(null);
  const menuButtonRef = useRef(null);
  const currentPath = window.location.pathname;
  const [siteBaseURL, setSiteBaseURL] = useState("https://promocjeskrapper.bozbase.com");
  const [apiPortalBaseURL, setApiPortalBaseURL] = useState("https://api.promocjeskrapper.bozbase.com");
  const [apiEndpointsBaseURL, setApiEndpointsBaseURL] = useState("https://endpoints.promocjeskrapper.bozbase.com");
  const isSearch = currentPath === "/search";
  const isApiAccess = currentPath === "/api-access";
  const isApiGuide = currentPath === "/api-guide";
  const isLeaflets = currentPath === "/leaflets";
  const isAbout = currentPath === "/" || currentPath === "/about";
  const isLocalHost = ["localhost", "127.0.0.1", "::1"].indexOf(window.location.hostname) !== -1;
  const siteURL = isLocalHost ? window.location.origin : siteBaseURL;
  const apiPortalURL = isLocalHost ? window.location.origin : apiPortalBaseURL;
  const apiEndpointsURL = isLocalHost ? window.location.origin : apiEndpointsBaseURL;

  useEffect(() => {
    let active = true;
    const viewerData = isSearch || isLeaflets
      ? Promise.all([
        api("/api/public/stores", {}, false),
        api("/api/public/category-tree", {}, false),
      ])
      : Promise.resolve([[], []]);
    Promise.all([viewerData, api("/api/public/config", {}, false)])
      .then(([[storeData, categoryTree], config]) => {
        if (!active) return;
        setStores(storeData);
        setCategories(categoryTree);
        setShowStoreVariants(config.show_biedronka_variants === true);
        setSiteBaseURL(config.public_site_url || window.location.origin);
        setApiPortalBaseURL(config.api_portal_url || window.location.origin);
        setApiEndpointsBaseURL(config.api_endpoints_url || window.location.origin);
        setError("");
      })
      .catch((requestError) => { if (active) setError(requestError.message); });
    return () => { active = false; };
  }, [isSearch, isLeaflets]);

  useEffect(() => {
    const seoPages = {
      "/": {
        title: "Promocje Skrapper | Biedronka, Lidl & Kaufland Offers API",
        description: "Independent, non-commercial search for public Biedronka, Lidl, and Kaufland leaflets, promotions, and an unofficial read-only offers API.",
      },
      "/about": {
        title: "About Promocje Skrapper | Supermarket Offers",
        description: "About Promocje Skrapper, an independent non-commercial resource for Biedronka, Lidl, and Kaufland leaflets and promotions.",
      },
      "/leaflets": {
        title: "Latest Biedronka, Lidl & Kaufland Leaflets | Promocje Skrapper",
        description: "Browse the latest available Biedronka, Lidl, and Kaufland supermarket promotion leaflets.",
      },
      "/search": {
        title: "Search Biedronka, Lidl & Kaufland Offers | Promocje Skrapper",
        description: "Search supermarket promotions by product, brand, category, and store across public Polish leaflets.",
      },
      "/api-guide": {
        title: "Unofficial Biedronka, Lidl & Kaufland Offers API | Promocje Skrapper",
        description: "Technical guide and examples for the independent, unofficial read-only API for Biedronka, Lidl, and Kaufland leaflet offers.",
      },
      "/api-access": {
        title: "API Access and Keys | Promocje Skrapper",
        description: "Manage Promocje Skrapper API access keys and review request usage statistics.",
      },
    };
    const seo = seoPages[currentPath] || seoPages["/"];
    document.title = seo.title;
    const description = document.querySelector('meta[name="description"]');
    if (description) description.setAttribute("content", seo.description);
    const canonicalPath = currentPath === "/about" ? "/" : currentPath;
    const canonicalOrigin = isApiGuide || isApiAccess ? apiPortalBaseURL : siteBaseURL;
    const canonicalURL = `${canonicalOrigin}${canonicalPath === "/" ? "" : canonicalPath}`;
    let canonical = document.querySelector('link[rel="canonical"]');
    if (!canonical) {
      canonical = document.createElement("link");
      canonical.setAttribute("rel", "canonical");
      document.head.appendChild(canonical);
    }
    canonical.setAttribute("href", canonicalURL);
    const openGraphTitle = document.querySelector('meta[property="og:title"]');
    if (openGraphTitle) openGraphTitle.setAttribute("content", seo.title);
    const openGraphDescription = document.querySelector('meta[property="og:description"]');
    if (openGraphDescription) openGraphDescription.setAttribute("content", seo.description);
    const openGraphURL = document.querySelector('meta[property="og:url"]');
    if (openGraphURL) openGraphURL.setAttribute("content", canonicalURL);
  }, [currentPath, siteBaseURL, apiPortalBaseURL, isApiGuide, isApiAccess]);

  useEffect(() => {
    if (!menuOpen) return undefined;
    const closeOnOutsideClick = (event) => {
      if (menuRef.current && !menuRef.current.contains(event.target)) setMenuOpen(false);
    };
    const closeOnEscape = (event) => {
      if (event.key === "Escape") {
        setMenuOpen(false);
        if (menuButtonRef.current) menuButtonRef.current.focus();
      }
    };
    document.addEventListener("mousedown", closeOnOutsideClick);
    document.addEventListener("touchstart", closeOnOutsideClick);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("mousedown", closeOnOutsideClick);
      document.removeEventListener("touchstart", closeOnOutsideClick);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [menuOpen]);

  return (
    <>
      <header className="site-header">
        <a className="brand" href={`${siteURL}/`}>Promocje Skrapper<span>Promocje supermarketów</span></a>
        <div className="menu-popover" ref={menuRef}>
          <button
            ref={menuButtonRef}
            className="menu-toggle"
            type="button"
            aria-expanded={menuOpen}
            aria-controls="site-menu"
            aria-haspopup="true"
            aria-label={menuOpen ? "Close navigation menu" : "Open navigation menu"}
            onClick={() => setMenuOpen(!menuOpen)}
          >
            <span>Menu</span>
            <span className={`menu-icon${menuOpen ? " is-open" : ""}`} aria-hidden="true">
              <i /><i /><i />
            </span>
          </button>
          {menuOpen && <nav className="site-nav" id="site-menu" aria-label="Main navigation">
            <a className={isAbout ? "active" : ""} href={`${siteURL}/`} onClick={() => setMenuOpen(false)}>About</a>
            <a className={isLeaflets ? "active" : ""} href={`${siteURL}/leaflets`} onClick={() => setMenuOpen(false)}>Latest leaflets</a>
            <a className={isSearch ? "active" : ""} href={`${siteURL}/search`} onClick={() => setMenuOpen(false)}>Search offers</a>
            <a className={isApiGuide ? "active" : ""} href={`${apiPortalURL}/api-guide`} onClick={() => setMenuOpen(false)}>API</a>
            <a className={isApiAccess ? "active" : ""} href={`${apiPortalURL}/api-access`} onClick={() => setMenuOpen(false)}>API access</a>
          </nav>}
        </div>
      </header>
      <main className="content">
        {error && <p className="error">{error}</p>}
        {isApiGuide
          ? <ApiGuidePage siteURL={siteURL} apiPortalURL={apiPortalURL} apiEndpointsURL={apiEndpointsURL} />
          : isApiAccess
            ? <ApiAccessPage apiPortalURL={apiPortalURL} apiEndpointsURL={apiEndpointsURL} />
            : isSearch
              ? <SearchPage stores={stores} categories={categories} showStoreVariants={showStoreVariants} siteURL={siteURL} />
              : isLeaflets
                ? <LeafletPage stores={stores} showStoreVariants={showStoreVariants} />
                : <AboutPage siteURL={siteURL} apiPortalURL={apiPortalURL} />}
      </main>
      <footer className="site-footer">
        <div className="site-footer-inner">
          <div className="footer-project">
            <a href={`${siteURL}/`}>Promocje Skrapper</a>
            <span>Independent · Non-commercial · No products sold</span>
            <a className="footer-contact" href="mailto:Bohdan.zakhandrevych@bozbase.com">Bohdan.zakhandrevych@bozbase.com</a>
          </div>
          <p>Not affiliated with or endorsed by the retailers listed. Names and trademarks belong to their respective owners.</p>
          <a className="footer-about-link" href={`${siteURL}/`}>About this project</a>
        </div>
      </footer>
    </>
  );
}

createRoot(document.getElementById("root")).render(<App />);
