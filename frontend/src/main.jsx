import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

const TOKEN_KEY = "offers_access_token";
const money = new Intl.NumberFormat("pl-PL", { style: "currency", currency: "PLN" });
const storeLabels = { biedronka: "Biedronka", lidl: "Lidl", kaufland: "Kaufland" };
const fields = [
  ["brand", "Brand"],
  ["category", "Category"],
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

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  const token = sessionStorage.getItem(TOKEN_KEY);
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

function OfferCard({ offer }) {
  return (
    <article className="offer">
      <div className="offer-title">
        <div className="offer-heading">
          {offer.store && <span className="store-badge">{formatStoreName(offer.store)}</span>}
          <h3>{offer.product_name || "Unnamed product"}</h3>
        </div>
        {offer.value_score != null && <span className="score">Value {offer.value_score}/10</span>}
      </div>
      <div className="price-row">
        <strong className="price">
          {typeof offer.promo_price_pln === "number" ? money.format(offer.promo_price_pln) : "—"}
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
    </article>
  );
}

function Auth({ onAuthenticated }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [registrationEnabled, setRegistrationEnabled] = useState(false);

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
      onAuthenticated();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="auth-page">
      <form className="auth-card" onSubmit={submit}>
        <span className="eyebrow">LEAFLET OFFERS</span>
        <h1>{mode === "register" ? "Create an account" : "Sign in"}</h1>
        <p>{registrationEnabled ? "Register or sign in to browse offers." : "Sign in to browse offers."}</p>
        <label>
          Email
          <input type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <label>
          Password
          <input
            type="password"
            autoComplete={mode === "register" ? "new-password" : "current-password"}
            minLength={mode === "register" ? 12 : 1}
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        {mode === "register" && <small>Use at least 12 characters.</small>}
        {error && <p className="error">{error}</p>}
        <button className="primary" disabled={busy}>{busy ? "Please wait…" : mode === "register" ? "Register" : "Sign in"}</button>
        {registrationEnabled && (
          <button className="link-button" type="button" onClick={() => { setError(""); setMode(mode === "register" ? "login" : "register"); }}>
            {mode === "register" ? "Already registered? Sign in" : "Create an account"}
          </button>
        )}
      </form>
    </main>
  );
}

function SearchPage({ stores, categories }) {
  const [query, setQuery] = useState("");
  const [store, setStore] = useState("");
  const [category, setCategory] = useState("");
  const [includeExpired, setIncludeExpired] = useState(false);
  const [result, setResult] = useState({ items: [], total: 0 });
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => {
    const params = new URLSearchParams({ limit: "30", offset: String(offset) });
    if (query.trim()) params.set("q", query.trim());
    if (store) params.set("store", store);
    if (category) params.set("category", category);
    if (includeExpired) params.set("include_expired", "true");
    let active = true;
    api(`/api/offers?${params}`)
      .then((data) => { if (active) { setResult(data); setError(""); } })
      .catch((requestError) => { if (active) setError(requestError.message); });
    return () => { active = false; };
  }, [query, store, category, includeExpired, offset]);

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
          <input type="search" value={query} onChange={updateFilter(setQuery)} placeholder="e.g. milk, Lidl Plus, meat…" />
        </label>
        <label>Store
          <select value={store} onChange={updateFilter(setStore)}>
            <option value="">All stores</option>
            {stores.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}
          </select>
        </label>
        <label>Category
          <select value={category} onChange={updateFilter(setCategory)}>
            <option value="">All categories</option>
            {categories.map((item) => <option key={item} value={item}>{item}</option>)}
          </select>
        </label>
        <label className="include-expired">
          <input
            type="checkbox"
            checked={includeExpired}
            onChange={(event) => { setIncludeExpired(event.target.checked); setOffset(0); }}
          />
          Include expired or undated promotions
        </label>
      </div>
      {error && <p className="error">{error}</p>}
      {result.items.length ? (
        <div className="search-results">{result.items.map((offer) => <OfferCard key={offer.id} offer={offer} />)}</div>
      ) : <div className="empty">No offers match these filters.</div>}
      <div className="pagination">
        <button disabled={offset === 0} onClick={() => setOffset(Math.max(offset - 30, 0))}>Previous</button>
        <span>{result.total ? `${offset + 1}–${Math.min(offset + result.items.length, result.total)} of ${result.total}` : "0 results"}</span>
        <button disabled={offset + 30 >= result.total} onClick={() => setOffset(offset + 30)}>Next</button>
      </div>
    </section>
  );
}

function LeafletPage({ stores }) {
  const [store, setStore] = useState("");
  const [leaflet, setLeaflet] = useState(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!store) return;
    let active = true;
    api(`/api/stores/${encodeURIComponent(store)}/latest`)
      .then((data) => { if (active) { setLeaflet(data); setError(""); } })
      .catch((requestError) => { if (active) { setLeaflet(null); setError(requestError.message); } });
    return () => { active = false; };
  }, [store, refreshKey]);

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
          <label>Store<select value={store} onChange={(event) => setStore(event.target.value)}>
            {stores.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}
          </select></label>
        </div>
      </div>
      {leaflet && <p className="subtle leaflet-meta">Leaflet {leaflet.leaflet_id} · {leaflet.validity || "Dates unavailable"} · {leaflet.offers_count} offers</p>}
      {error && <p className="error">{error}</p>}
      {pageNumbers.length ? (
        <div className="magazine-pages">
          {pageNumbers.map((pageNumber) => {
            const pageImage = leaflet.local_pages.find((item) => item.number === pageNumber);
            const pageOffers = leaflet.offers.filter((offer) => Number(offer.page_number) === pageNumber);
            return (
              <section className="panel magazine-page" key={pageNumber}>
                <div className="panel-head">
                  <h2>Page {pageNumber} / {pageCount}</h2>
                  <span className="subtle">{pageOffers.length} offers</span>
                </div>
                <div className="magazine-page-content">
                  <div className="magazine-image">
                    {pageImage ? (
                      <a href={pageImage.url} target="_blank" rel="noreferrer">
                        <img src={pageImage.url} alt={`${formatStoreName(store)} leaflet ${leaflet.leaflet_id}, page ${pageNumber}`} />
                      </a>
                    ) : <div className="empty">Page scan not available.</div>}
                  </div>
                  {pageOffers.length > 0 && (
                    <div className="magazine-page-offers">
                      {pageOffers.map((offer) => <OfferCard key={offer.id} offer={offer} />)}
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
  const [authenticated, setAuthenticated] = useState(Boolean(sessionStorage.getItem(TOKEN_KEY)));
  const [stores, setStores] = useState([]);
  const [categories, setCategories] = useState([]);
  const [error, setError] = useState("");
  const isSearch = window.location.pathname === "/search";

  useEffect(() => {
    if (!authenticated) return;
    Promise.all([api("/api/stores"), api("/api/categories")])
      .then(([storeData, categoryData]) => { setStores(storeData); setCategories(categoryData); setError(""); })
      .catch((requestError) => { setAuthenticated(false); setError(requestError.message); });
  }, [authenticated]);

  useEffect(() => {
    const handleUnauthorized = () => setAuthenticated(false);
    window.addEventListener("offers-unauthorized", handleUnauthorized);
    return () => window.removeEventListener("offers-unauthorized", handleUnauthorized);
  }, []);

  if (!authenticated) return <><Auth onAuthenticated={() => setAuthenticated(true)} />{error && <div className="auth-error">{error}</div>}</>;

  return (
    <>
      <header className="site-header">
        <a className="brand" href="/">Leaflet Offers<span>Polish supermarket deals</span></a>
        <nav><a className={!isSearch ? "active" : ""} href="/">Latest leaflets</a><a className={isSearch ? "active" : ""} href="/search">Search offers</a></nav>
        <button className="signout" onClick={() => { sessionStorage.removeItem(TOKEN_KEY); setAuthenticated(false); }}>Sign out</button>
      </header>
      <main className="content">
        {error && <p className="error">{error}</p>}
        {isSearch ? <SearchPage stores={stores} categories={categories} /> : <LeafletPage stores={stores} />}
      </main>
    </>
  );
}

createRoot(document.getElementById("root")).render(<App />);
