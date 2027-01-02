import argparse
import html
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from database import get_analyzed_leaflet_keys, initialize_database, persist_scrape_result

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
MODEL_ID = "gemini-3.5-flash-lite"
MODEL_IDS = (MODEL_ID, "gemini-3.6-flash", "gemini-3.1-flash-lite")
BATCH_SIZE = int(os.getenv("SCRAPER_BATCH_SIZE", "5"))
MAX_INLINE_BYTES = 18 * 1024 * 1024  # Stay safely under the 20 MB inline request limit
MAX_LEAFLETS_PER_STORE = 3  # Adjust to crawl more/fewer active leaflets per store
IMAGE_SUFFIXES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}

STORES = {
    "biedronka": "https://blix.pl/sklep/biedronka/",
    "lidl": "https://blix.pl/sklep/lidl/",
    "kaufland": "https://blix.pl/sklep/kaufland/",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
}


# ---------------------------------------------------------------------------
# Structured Output Schema (Pydantic)
# ---------------------------------------------------------------------------
class PromoItem(BaseModel):
    product_name: str = Field(description="Exact product name as printed (in Polish).")
    brand: Optional[str] = Field(default=None, description="Brand name if visible.")
    category: str = Field(
        description="Category, e.g. meat, dairy, fruit_veg, bakery, drinks, pantry, household, electronics, clothing, other."
    )
    subcategory: str = Field(
        description=(
            "AI-assigned product subcategory such as milk, cheese, poultry, beer, or vegetables. "
            "If it cannot be identified, use 'Legacy: <category>'."
        )
    )
    promo_price_pln: Optional[float] = Field(
        default=None,
        description=(
            "Promotional price per product in PLN only when clearly printed or exactly calculable. "
            "Use null, never 0, when a multi-buy deal does not make the per-product price clear."
        ),
    )
    regular_price_pln: Optional[float] = Field(
        default=None, description="Previous/regular price in PLN before discount, if shown."
    )
    discount_percent: Optional[int] = Field(
        default=None,
        description=(
            "Effective average percentage saved per item across the required bundle, when determinable. "
            "Do not copy a percentage that applies only to one discounted item: for an equal-price pair, "
            "the second item -80% means 40% average. For a cheaper-of-two deal, calculate using both "
            "regular prices if visible; otherwise leave null. Keep the printed terms in promo_mechanism."
        ),
    )
    pack_size: Optional[str] = Field(
        default=None, description="Weight/volume/count per unit, e.g. '500 g', '1 l', '6 szt.'."
    )
    unit_price: Optional[str] = Field(
        default=None, description="Normalized price per kg/l/piece if visible, e.g. '19,98 zł/kg'."
    )
    promo_mechanism: Optional[str] = Field(
        default=None,
        description="Special rule, e.g. '1+1 gratis', '2+1 gratis', 'drugi produkt -50%', 'hit cenowy'.",
    )
    loyalty_required: Optional[str] = Field(
        default=None,
        description="Required card/app if any: 'Moja Biedronka', 'Lidl Plus', 'Kaufland Card', or null.",
    )
    purchase_limit: Optional[str] = Field(
        default=None, description="Daily/per-card limit if printed, e.g. 'max 3 szt. dziennie'."
    )
    valid_dates: Optional[str] = Field(
        default=None, description="Specific validity dates if shown on page, e.g. '28.12-31.12'."
    )
    page_number: int = Field(description="Page number within the leaflet matching the label before the image.")
    value_score: int = Field(
        ge=1,
        le=10,
        description="Estimated deal value 1-10 (10 = exceptional bargain/deep discount on everyday staple).",
    )
    notes: Optional[str] = Field(default=None, description="Any other important condition.")


class BatchExtraction(BaseModel):
    leaflet_validity: Optional[str] = Field(
        default=None, description="Overall validity range printed on cover/header/footer if visible."
    )
    store_variant: Optional[Literal["regular", "traditional_counter"]] = Field(
        default=None,
        description="Use traditional_counter only if page 1 explicitly says 'lada tradycyjna'; otherwise regular.",
    )
    items: List[PromoItem] = Field(
        default_factory=list,
        description="Most valuable promotional items extracted from these pages (skip pure decorative filler).",
    )


# ---------------------------------------------------------------------------
# Scraping Helpers (blix.pl)
# ---------------------------------------------------------------------------
def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def fetch_leaflet_urls(session: requests.Session, store: str, store_url: str) -> List[str]:
    """Extract active leaflet links (/sklep/{store}/gazetka/{id}/) from a store page."""
    resp = session.get(store_url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    pattern = re.compile(rf"/sklep/{re.escape(store)}/gazetka/(\d+)/?")
    seen_ids = set()
    urls: List[str] = []

    for a in soup.find_all("a", href=True):
        m = pattern.search(a["href"])
        if not m:
            continue
        leaflet_id = m.group(1)
        if leaflet_id in seen_ids:
            continue
        text_hint = a.get_text(" ", strip=True).lower()
        if "archiwalna" in text_hint or "niedostępna" in text_hint:
            continue
        seen_ids.add(leaflet_id)
        urls.append(urljoin(store_url, f"/sklep/{store}/gazetka/{leaflet_id}/"))

    return urls


def leaflet_id_from_url(leaflet_url: str) -> str:
    match = re.search(r"/gazetka/(\d+)/?", leaflet_url)
    if match is None:
        raise ValueError(f"Leaflet URL has no numeric ID: {leaflet_url}")
    return match.group(1)


def select_newest_unanalyzed_leaflet_urls(
    store: str,
    leaflet_urls: List[str],
    analyzed_keys: set[tuple[str, str]],
    limit: int,
) -> List[str]:
    candidates = []
    for url in leaflet_urls:
        leaflet_id = leaflet_id_from_url(url)
        if not leaflet_was_analyzed(store, leaflet_id, analyzed_keys):
            candidates.append((int(leaflet_id), url))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    return [url for _, url in candidates[:limit]]


def extract_leaflet_page_urls(session: requests.Session, leaflet_url: str) -> List[str]:
    """Extract ordered page image URLs for a single blix.pl leaflet."""
    id_match = re.search(r"/gazetka/(\d+)/?", leaflet_url)
    leaflet_id = id_match.group(1) if id_match else None

    resp = session.get(leaflet_url, timeout=20)
    resp.raise_for_status()
    raw_html = html.unescape(resp.text.replace(r"\/", "/"))

    candidates: List[str] = []
    if leaflet_id:
        # Blix serves leaflet page scans via imgproxy.blix.pl/image/leaflet/{id}/...
        imgproxy_re = re.compile(
            rf"https://imgproxy\.blix\.pl/image/leaflet/{re.escape(leaflet_id)}/[^\s\"'<>\\)]+"
        )
        candidates.extend(imgproxy_re.findall(raw_html))

    if not candidates:
        # Fallback: inspect <img> tags for any leaflet scan URLs
        soup = BeautifulSoup(resp.text, "html.parser")
        for img in soup.find_all("img"):
            for attr in ("src", "data-src"):
                src = img.get(attr)
                if src and "/leaflet/" in src:
                    candidates.append(src)

    # Deduplicate by base image path (ignoring query-string resize variants), keep order
    deduped: List[str] = []
    seen_bases = set()
    for url in candidates:
        if "$$$" in url:
            print("  [WARN] Ignoring unresolved image URL template from Blix.")
            continue
        base = url.split("?")[0]
        if base in seen_bases:
            continue
        seen_bases.add(base)
        # Request a readable bucket size if it's an imgproxy URL without query params
        if "imgproxy.blix.pl" in url and "?" not in url:
            url = f"{url}?ext=webp&bucket=800"
        deduped.append(url)

    return deduped


def detect_image_mime(data: bytes, header_mime: str = "") -> str:
    """Detect real MIME type via magic bytes so inline parts always match image format."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    mime = header_mime.split(";")[0].strip().lower()
    return mime if mime in {"image/jpeg", "image/png", "image/webp"} else "image/jpeg"


def download_image(session: requests.Session, url: str) -> tuple[bytes, str]:
    resp = session.get(url, timeout=25)
    resp.raise_for_status()
    data = resp.content
    mime = detect_image_mime(data, resp.headers.get("Content-Type", ""))
    return data, mime


# ---------------------------------------------------------------------------
# Local Folder Loader (--local-dir alternative)
# ---------------------------------------------------------------------------
def load_local_pages(local_dir: Path) -> dict[str, list[tuple[str, list[tuple[int, bytes, str]]]]]:
    """
    Expects structure:
      local_dir/{store_name}/*.{jpg,jpeg,png,webp,pdf}
      local_dir/{store_name}/{leaflet_name}/*.{jpg,jpeg,png,webp}
    Returns {store: [(leaflet_name, [(page_num, img_bytes, mime_type), ...]), ...]}.
    """
    grouped: dict[str, list[tuple[str, list[tuple[int, bytes, str]]]]] = {}

    for store_dir in sorted(p for p in local_dir.iterdir() if p.is_dir()):
        store = store_dir.name.lower()
        leaflets = []

        # Loose image files inside store folder -> treated as one leaflet
        img_files = sorted(
            p for p in store_dir.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
        )
        if img_files:
            pages = []
            for idx, img_path in enumerate(img_files, start=1):
                data = img_path.read_bytes()
                pages.append((idx, data, detect_image_mime(data)))
            leaflets.append((store_dir.name, pages))

        for leaflet_dir in sorted(p for p in store_dir.iterdir() if p.is_dir()):
            leaflet_img_files = sorted(
                p for p in leaflet_dir.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
            )
            if leaflet_img_files:
                pages = []
                for idx, img_path in enumerate(leaflet_img_files, start=1):
                    data = img_path.read_bytes()
                    pages.append((idx, data, detect_image_mime(data)))
                leaflets.append((leaflet_dir.name, pages))

        # PDF files inside store folder -> rendered page-by-page using PyMuPDF
        pdf_files = sorted(p for p in store_dir.iterdir() if p.suffix.lower() == ".pdf")
        if pdf_files:
            try:
                import fitz  # PyMuPDF
            except ImportError as exc:
                raise RuntimeError("Install pymupdf (`pip install pymupdf`) to process local PDFs.") from exc

            for pdf_path in pdf_files:
                doc = fitz.open(pdf_path)
                pages = []
                for idx, page in enumerate(doc, start=1):
                    pix = page.get_pixmap(dpi=130)
                    img_bytes = pix.tobytes("jpeg", jpg_quality=80)
                    pages.append((idx, img_bytes, "image/jpeg"))
                doc.close()
                leaflets.append((pdf_path.stem, pages))

        if leaflets:
            grouped[store] = leaflets

    return grouped


# ---------------------------------------------------------------------------
# Batching & Gemini Analysis
# ---------------------------------------------------------------------------
def chunk_pages(pages: list, size: int = BATCH_SIZE):
    for i in range(0, len(pages), size):
        yield pages[i : i + size]


def is_model_fallback_error(exc: Exception) -> bool:
    status_code = getattr(exc, "code", getattr(exc, "status_code", None))
    return status_code in {404, 429, 500, 502, 503, 504}


def analyze_batch(
    client: genai.Client,
    store: str,
    leaflet_id: str,
    batch_pages: list[tuple[int, bytes, str]],
    max_retries: int = 3,
) -> tuple[BatchExtraction, set[str]]:
    """Analyze leaflet pages, trying the configured free-tier models in order."""
    total_bytes = sum(len(b) for _, b, _ in batch_pages)
    if total_bytes > MAX_INLINE_BYTES:
        # Recursively split batch if images are unusually large
        if len(batch_pages) > 1:
            mid = len(batch_pages) // 2
            left, left_models = analyze_batch(client, store, leaflet_id, batch_pages[:mid], max_retries)
            right, right_models = analyze_batch(client, store, leaflet_id, batch_pages[mid:], max_retries)
            return (
                BatchExtraction(
                    leaflet_validity=left.leaflet_validity or right.leaflet_validity,
                    items=left.items + right.items,
                ),
                left_models | right_models,
            )

    page_nums = [p for p, _, _ in batch_pages]
    contents: list = [
        (
            f"You are analyzing Polish supermarket promotional leaflet pages from '{store.upper()}' "
            f"(leaflet: {leaflet_id}, pages: {page_nums[0]}-{page_nums[-1]}).\n"
            "For Biedronka only, classify this leaflet as `traditional_counter` only when page 1 "
            "explicitly identifies it as `lada tradycyjna`; otherwise use `regular`. "
            "Do not infer the traditional-counter type from products or offers. "
            "Extract every identifiable product deal from every page shown below; do not omit lower-value offers. "
            "Focus on real discounts, multi-buy promos (1+1 gratis, 2+1, etc.), staple foods, "
            "loyalty-app deals (Moja Biedronka, Lidl Plus, Kaufland Card), and strong non-food bargains. "
            "For `discount_percent`, report the effective average savings per item across the qualifying "
            "quantity, not the markdown on only the cheapest item. For example, an equal-price pair with "
            "the second item 80% off averages 40%; for mixed-price cheaper-item deals, use both regular "
            "prices if visible, otherwise leave the percentage null. "
            "Read unit prices, pack sizes, purchase limits, and validity dates accurately. "
            "Never invent a price. For unclear multi-buy math, use null for promo_price_pln, explain the deal in "
            "promo_mechanism, and retain the printed terms in notes. "
            "Set `page_number` using the label preceding each image. "
            "If a page is only a banner/recipe/info with no priced items, skip it."
        )
    ]

    for page_num, img_bytes, mime_type in batch_pages:
        contents.append(f"--- PAGE {page_num} ---")
        contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime_type))

    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=BatchExtraction,
        temperature=0.1,
        # LOW keeps latency/cost low while handling multi-buy math reliably (MINIMAL is also supported).
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
    )

    last_error: Optional[Exception] = None
    for model_id in MODEL_IDS:
        for attempt in range(1, max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=model_id,
                    contents=contents,
                    config=config,
                )
                parsed = response.parsed
                if parsed is None:
                    parsed = BatchExtraction.model_validate_json(response.text)
                if model_id != MODEL_ID:
                    print(f"    [INFO] Using fallback model {model_id}.")
                return parsed, {model_id}
            except Exception as exc:
                if not is_model_fallback_error(exc):
                    raise
                last_error = exc
                if getattr(exc, "code", None) == 404:
                    print(f"    [WARN] {model_id} is unavailable; trying the next model.")
                    break
                if attempt < max_retries:
                    wait = 2 ** attempt
                    print(
                        f"    [WARN] {model_id} attempt {attempt} failed ({exc}); "
                        f"retrying in {wait}s..."
                    )
                    time.sleep(wait)
                else:
                    print(f"    [WARN] {model_id} failed after {max_retries} attempts ({exc}).")

    raise RuntimeError(f"All configured Gemini models failed. Last error: {last_error}") from last_error


def deduplicate_items(items: list[dict]) -> list[dict]:
    """Keep the most informative copy of same-name, same-price offers in one leaflet."""
    selected = {}
    for item in items:
        key = (
            " ".join(item["product_name"].casefold().split()),
            round(float(item["promo_price_pln"]), 2)
            if item.get("promo_price_pln") is not None
            else None,
        )
        previous = selected.get(key)
        if previous is None or _scraped_offer_information_score(item) > _scraped_offer_information_score(
            previous
        ):
            selected[key] = item
    unique = list(selected.values())
    unique.sort(
        key=lambda x: (
            -x.get("value_score", 0),
            x.get("promo_price_pln") is None,
            x.get("promo_price_pln") or float("inf"),
        )
    )
    return unique


def _scraped_offer_information_score(item: dict) -> int:
    brand = (item.get("brand") or "").strip().casefold()
    if brand in {"różne", "rozne", "różne marki", "various"}:
        brand = ""
    details = (
        brand,
        item.get("category"),
        item.get("regular_price_pln"),
        item.get("discount_percent"),
        item.get("pack_size"),
        item.get("unit_price"),
        item.get("promo_mechanism"),
        item.get("loyalty_required"),
        item.get("purchase_limit"),
        item.get("valid_dates"),
        item.get("notes"),
    )
    return sum(value is not None and bool(str(value).strip()) for value in details)


def leaflet_was_analyzed(store: str, leaflet_id: str, analyzed_keys: set[tuple[str, str]]) -> bool:
    return (store.strip().lower(), str(leaflet_id)) in analyzed_keys


def normalize_store_variant(store: str, value: str | None) -> str:
    if store.strip().lower() == "biedronka" and (value or "").strip().lower() == "traditional_counter":
        return "traditional_counter"
    return "regular"


def _batches_with_cover_page(pages: list, batch_size: int):
    cover_pages = [page for page in pages if page[0] == 1]
    other_pages = [page for page in pages if page[0] != 1]
    if cover_pages:
        yield cover_pages
    yield from chunk_pages(other_pages, batch_size)


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Collect Polish supermarket leaflets and extract deals via Gemini.")
    parser.add_argument(
        "--batch-size",
        type=int,
        default=BATCH_SIZE,
        help=f"Pages per Gemini request after the cover page (default: {BATCH_SIZE}).",
    )
    parser.add_argument(
        "--max-leaflets",
        type=int,
        default=MAX_LEAFLETS_PER_STORE,
        help="Maximum newest unanalyzed active leaflets to analyze per store.",
    )
    parser.add_argument(
        "--local-dir",
        type=Path,
        default=None,
        help=(
            "Optional local folder structured as local_dir/{store}/*.{jpg,png,webp,pdf} "
            "or local_dir/{store}/{leaflet}/*.{jpg,png,webp} instead of scraping."
        ),
    )
    parser.add_argument(
        "--download-dir",
        type=Path,
        default=Path(__file__).with_name("downloaded_leaflets"),
        help="Folder where downloaded leaflet page images are saved before analysis.",
    )
    args = parser.parse_args()
    if args.max_leaflets < 1:
        parser.error("--max-leaflets must be at least 1")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

    load_dotenv(Path(__file__).with_name(".env"))

    if not os.getenv("GEMINI_API_KEY"):
        raise SystemExit("Please set GEMINI_API_KEY environment variable first.")

    initialize_database()
    analyzed_leaflets = get_analyzed_leaflet_keys()
    print(f"Found {len(analyzed_leaflets)} previously analyzed leaflet(s) in PostgreSQL.")
    client = genai.Client()
    result = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "model": MODEL_ID,
        "models_used": [],
        "batch_size": args.batch_size,
        "stores": {},
    }
    models_used: set[str] = set()

    if args.local_dir:
        local_data = load_local_pages(args.local_dir)
        for store, leaflets in local_data.items():
            print(f"\n=== Store: {store.upper()} (local) ===")
            store_leaflets = []
            for leaflet_name, pages in leaflets:
                key = (store.strip().lower(), str(leaflet_name))
                if leaflet_was_analyzed(store, leaflet_name, analyzed_leaflets):
                    print(f"  Leaflet '{leaflet_name}' was already analyzed; skipping.")
                    continue
                print(f"  Leaflet '{leaflet_name}': {len(pages)} pages")
                items, validity = [], None
                store_variant = "regular"
                for batch_idx, batch in enumerate(
                    _batches_with_cover_page(pages, args.batch_size), start=1
                ):
                    print(f"    -> Batch {batch_idx}: pages {batch[0][0]}-{batch[-1][0]}")
                    parsed, batch_models = analyze_batch(client, store, leaflet_name, batch)
                    models_used.update(batch_models)
                    validity = validity or parsed.leaflet_validity
                    if any(page_number == 1 for page_number, _, _ in batch):
                        store_variant = normalize_store_variant(store, parsed.store_variant)
                    items.extend(p.model_dump() for p in parsed.items)
                store_leaflets.append(
                    {
                        "leaflet_id": leaflet_name,
                        "validity": validity,
                        "store_variant": store_variant,
                        "pages_processed": len(pages),
                        "offers_count": len(deduplicate_items(items)),
                        "offers": deduplicate_items(items),
                    }
                )
                analyzed_leaflets.add(key)
            result["stores"][store] = store_leaflets
    else:
        session = create_session()
        for store, store_url in STORES.items():
            print(f"\n=== Store: {store.upper()} ({store_url}) ===")
            try:
                leaflet_urls = fetch_leaflet_urls(session, store, store_url)
            except Exception as exc:
                print(f"  [ERROR] Could not load store page: {exc}")
                result["stores"][store] = []
                continue

            selected_leaflet_urls = select_newest_unanalyzed_leaflet_urls(
                store, leaflet_urls, analyzed_leaflets, args.max_leaflets
            )
            print(
                f"  Found {len(leaflet_urls)} active leaflet(s); "
                f"selected {len(selected_leaflet_urls)} newest unanalyzed."
            )
            store_leaflets = []

            for leaflet_url in selected_leaflet_urls:
                leaflet_id = leaflet_id_from_url(leaflet_url)
                print(f"  Leaflet {leaflet_id}: {leaflet_url}")
                key = (store.strip().lower(), str(leaflet_id))
                if leaflet_was_analyzed(store, leaflet_id, analyzed_leaflets):
                    print("    Already analyzed; skipping.")
                    continue

                try:
                    page_urls = extract_leaflet_page_urls(session, leaflet_url)
                except Exception as exc:
                    print(f"    [ERROR] Could not extract pages: {exc}")
                    continue

                if not page_urls:
                    print("    [WARN] No page images found (site may render dynamically via JS).")
                    continue

                print(f"    Found {len(page_urls)} page(s); downloading & batching by {args.batch_size}...")
                all_items: list[dict] = []
                validity: Optional[str] = None
                saved_pages = 0
                store_variant = "regular"
                leaflet_dir = args.download_dir / store / leaflet_id
                numbered_urls = list(enumerate(page_urls, start=1))

                for batch_idx, url_batch in enumerate(
                    _batches_with_cover_page(numbered_urls, args.batch_size), start=1
                ):
                    downloaded_batch: list[tuple[int, bytes, str]] = []
                    for page_num, img_url in url_batch:
                        try:
                            data, mime = download_image(session, img_url)
                        except Exception as exc:
                            print(f"    [WARN] Skipping page {page_num} ({exc})")
                            continue

                        image_path = leaflet_dir / f"page_{page_num:03d}{IMAGE_SUFFIXES[mime]}"
                        image_path.parent.mkdir(parents=True, exist_ok=True)
                        image_path.write_bytes(data)
                        saved_pages += 1
                        downloaded_batch.append((page_num, data, mime))

                    if not downloaded_batch:
                        continue

                    print(
                        f"    -> Batch {batch_idx}: sending pages "
                        f"{downloaded_batch[0][0]}-{downloaded_batch[-1][0]} to Gemini "
                        f"(primary: {MODEL_ID}; fallbacks enabled)..."
                    )
                    parsed, batch_models = analyze_batch(client, store, leaflet_id, downloaded_batch)
                    models_used.update(batch_models)
                    validity = validity or parsed.leaflet_validity
                    if any(page_number == 1 for page_number, _, _ in downloaded_batch):
                        store_variant = normalize_store_variant(store, parsed.store_variant)
                    all_items.extend(p.model_dump() for p in parsed.items)

                if saved_pages != len(page_urls):
                    print(
                        f"    [WARN] Only {saved_pages}/{len(page_urls)} pages downloaded; "
                        "this leaflet will not be recorded and can be retried next run."
                    )
                    continue

                print(f"    Saved {saved_pages} page image(s) to {leaflet_dir.resolve()}")
                deduped = deduplicate_items(all_items)
                store_leaflets.append(
                    {
                        "leaflet_id": leaflet_id,
                        "source_url": leaflet_url,
                        "validity": validity,
                        "store_variant": store_variant,
                        "pages_processed": len(page_urls),
                        "offers_count": len(deduped),
                        "offers": deduped,
                    }
                )
                analyzed_leaflets.add(key)
                print(f"    Extracted {len(deduped)} unique offers.")

            result["stores"][store] = store_leaflets

    result["models_used"] = sorted(models_used)
    saved = persist_scrape_result(result)
    print(f"\nDone! Saved {saved} offers across {sum(map(len, result['stores'].values()))} leaflets to PostgreSQL.")


if __name__ == "__main__":
    main()