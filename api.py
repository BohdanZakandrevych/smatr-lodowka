import hashlib
import hmac
import logging
import os
import re
import secrets
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Generator, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import PlainTextResponse, Response
from PIL import Image
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session
from starlette.staticfiles import StaticFiles
from xml.sax.saxutils import escape

from database import ApiKey, ApiToken, ApiUsageDaily, Leaflet, Offer, User, initialize_database, session_scope


ROOT = Path(__file__).resolve().parent
IMAGE_DIR = Path(os.getenv("DOWNLOAD_DIR", str(ROOT / "downloaded_leaflets")))
logger = logging.getLogger(__name__)
TOKEN_TTL_DAYS = int(os.getenv("TOKEN_TTL_DAYS", "30"))
PUBLIC_SITE_URL = os.getenv("PUBLIC_SITE_URL", "").strip().rstrip("/")
API_PORTAL_URL = os.getenv("API_PORTAL_URL", "").strip().rstrip("/")
API_ENDPOINTS_URL = os.getenv("API_ENDPOINTS_URL", "").strip().rstrip("/")
CORS_ALLOWED_ORIGINS = [origin for origin in (PUBLIC_SITE_URL, API_PORTAL_URL) if origin]
PASSWORD_ITERATIONS = 310_000
_SEARCH_STOPWORDS = {"do", "i", "na", "od", "oraz", "w", "we", "z", "ze"}
_SEARCH_SYNONYM_GROUPS = (
    {
        "noga",
        "nogi",
        "noge",
        "nogach",
        "nogami",
        "udko",
        "udka",
        "udek",
        "udo",
        "uda",
        "udzie",
        "podudzie",
        "podudzia",
        "podudzi",
        "cwiartka",
        "cwiartki",
        "cwiartke",
    },
)
bearer_scheme = HTTPBearer(auto_error=False)


def _read_boolean_setting(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be set to true or false.")


ALLOW_REGISTRATION = _read_boolean_setting("ALLOW_REGISTRATION")
SHOW_BIEDRONKA_VARIANTS = _read_boolean_setting("SHOW_BIEDRONKA_VARIANTS")
_VALIDITY_DATE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?!\d)")
_DAY_RANGE = re.compile(r"(?<!\d)(\d{1,2})\s*[-–]\s*(\d{1,2})\.(\d{1,2})(?!\d)")
_BUY_FREE_DEAL = re.compile(
    r"(?<!\d)(\d+)\s*\+\s*(\d+)\s*(?:szt(?:uk)?\.?\s*)?(?:gratis|free)\b",
    re.IGNORECASE,
)
_SECOND_ITEM_DISCOUNT = re.compile(
    r"\b(?:drugi|second|2(?:nd)?)(?:\s+(?:produkt|item))?\b"
    r".*?(?:[-−–]\s*(\d{1,3})\s*%|(\d{1,3})\s*%\s*(?:taniej|off)\b)",
    re.IGNORECASE,
)
_NTH_ITEM_FIXED_PRICE = re.compile(
    r"\b(?P<ordinal>trzeci|third|3(?:rd)?|drugi|second|2(?:nd)?)"
    r"(?:\s+(?:produkt|item|szt(?:uka|uk)?\.?))?\s*"
    r"(?:za|for)\s*(?P<price>\d+(?:[.,]\d{1,2})?)\s*(?:zł|zl|pln)\b",
    re.IGNORECASE,
)

app = FastAPI(
    title="Promocje Skrapper API",
    version="1.0.0",
    servers=[{"url": API_ENDPOINTS_URL}] if API_ENDPOINTS_URL else None,
)


def _domain_aware_openapi() -> dict[str, Any]:
    if app.openapi_schema is not None:
        return app.openapi_schema

    schema = get_openapi(
        title=app.title,
        version=app.version,
        routes=app.routes,
        servers=app.servers,
    )
    for path, path_item in schema["paths"].items():
        if path.startswith("/api/auth/") and API_PORTAL_URL:
            path_item["servers"] = [{"url": API_PORTAL_URL}]
        elif path.startswith("/api/public/") and PUBLIC_SITE_URL:
            path_item["servers"] = [{"url": PUBLIC_SITE_URL}]

    app.openapi_schema = schema
    return schema


app.openapi = _domain_aware_openapi

if CORS_ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOWED_ORIGINS,
        allow_methods=["GET"],
        allow_headers=["Authorization"],
    )
app.mount("/images", StaticFiles(directory=str(IMAGE_DIR), check_dir=False), name="images")


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class ApiKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


def _password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${derived.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations, salt_hex, expected_hex = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(derived.hex(), expected_hex)
    except (ValueError, TypeError):
        return False


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_db() -> Generator[Session, None, None]:
    with session_scope() as session:
        yield session


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    session: Annotated[Session, Depends(get_db)],
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer token required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_record = session.scalar(
        select(ApiToken).where(ApiToken.token_hash == _token_digest(credentials.credentials))
    )
    now = datetime.now(timezone.utc)
    if token_record is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    expires_at = token_record.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token_record.user


def get_api_key_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    session: Annotated[Session, Depends(get_db)],
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key required. Use Authorization: Bearer <api_key>.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    api_key = session.scalar(
        select(ApiKey).where(
            ApiKey.key_hash == _token_digest(credentials.credentials),
            ApiKey.revoked_at.is_(None),
        )
    )
    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key is invalid or revoked.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    now = datetime.now(timezone.utc)
    api_key.last_used_at = now
    request.state.api_key_id = api_key.id
    return api_key.user


def _create_token(session: Session, user: User) -> dict:
    token = secrets.token_urlsafe(40)
    expires_at = datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)
    session.add(ApiToken(token_hash=_token_digest(token), user_id=user.id, expires_at=expires_at))
    return {"access_token": token, "token_type": "bearer", "expires_at": expires_at}


def _record_api_usage(api_key_id: int, endpoint: str, status_code: int) -> None:
    today = datetime.now(timezone.utc).date()
    values = {
        "api_key_id": api_key_id,
        "usage_date": today,
        "endpoint": endpoint[:200],
        "status_code": status_code,
        "request_count": 1,
    }
    with session_scope() as session:
        session.query(ApiUsageDaily).filter(ApiUsageDaily.usage_date < today - timedelta(days=89)).delete()
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
        else:
            raise RuntimeError(f"API usage counters do not support database dialect {dialect}.")
        statement = insert(ApiUsageDaily).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=["api_key_id", "usage_date", "endpoint", "status_code"],
            set_={"request_count": ApiUsageDaily.request_count + 1},
        )
        session.execute(statement)


@app.middleware("http")
async def track_api_usage(request: Request, call_next):
    response = await call_next(request)
    api_key_id = getattr(request.state, "api_key_id", None)
    if api_key_id is not None:
        route = request.scope.get("route")
        endpoint = getattr(route, "path", request.url.path)
        _record_api_usage(api_key_id, endpoint, response.status_code)
    return response


def _serialize_offer(offer: Offer, leaflet: Leaflet) -> dict:
    return {
        "id": offer.id,
        "store": leaflet.store,
        "store_variant": leaflet.store_variant,
        "leaflet_id": leaflet.leaflet_id,
        "validity": leaflet.validity,
        "generated_at": leaflet.generated_at,
        "product_name": offer.product_name,
        "brand": offer.brand,
        "category": offer.category,
        "subcategory": offer.subcategory,
        "promo_price_pln": offer.promo_price_pln,
        "regular_price_pln": offer.regular_price_pln,
        "discount_percent": _effective_discount_percent(offer),
        "pack_size": offer.pack_size,
        "unit_price": offer.unit_price,
        "promo_mechanism": offer.promo_mechanism,
        "loyalty_required": offer.loyalty_required,
        "purchase_limit": offer.purchase_limit,
        "valid_dates": offer.valid_dates,
        "page_number": offer.page_number,
        "value_score": offer.value_score,
        "notes": offer.notes,
    }


def _effective_discount_percent(offer: Offer) -> int | None:
    mechanism = offer.promo_mechanism or ""
    match = _BUY_FREE_DEAL.search(mechanism)
    if not match:
        match = _SECOND_ITEM_DISCOUNT.search(mechanism)
        if match:
            percentage = int(match.group(1) or match.group(2))
            if percentage > 100:
                return None
            effective_percentage = round(percentage / 2)
            if re.search(r"\b(?:tańsz\w*|cheaper)\b", mechanism, re.IGNORECASE):
                extracted_percentage = offer.discount_percent
                if extracted_percentage is None:
                    return None
                if extracted_percentage not in {percentage, effective_percentage}:
                    return extracted_percentage
            return effective_percentage

        match = _NTH_ITEM_FIXED_PRICE.search(mechanism)
        if match:
            ordinal = match.group("ordinal").casefold()
            quantity = 3 if ordinal in {"trzeci", "third", "3", "3rd"} else 2
            regular_price = offer.regular_price_pln
            special_price = float(match.group("price").replace(",", "."))
            if regular_price is None or regular_price <= 0 or special_price >= regular_price:
                return None
            return round(
                (regular_price - special_price) * 100 / (regular_price * quantity)
            )

        return offer.discount_percent

    paid_quantity, free_quantity = (int(value) for value in match.groups())
    total_quantity = paid_quantity + free_quantity
    if paid_quantity <= 0 or free_quantity <= 0 or total_quantity <= 0:
        return None
    return round(free_quantity * 100 / total_quantity)


def _normalize_search_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(character for character in decomposed if not unicodedata.combining(character))


def _search_tokens(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _normalize_search_text(value))


def _search_word_forms(word: str) -> set[str]:
    forms = {word}
    stem = _polish_search_stem(word)
    if stem:
        forms.add(stem)
    return forms


def _max_search_typos(left: str, right: str) -> int:
    longest = max(len(left), len(right))
    if longest < 4:
        return 0
    return 1 if longest <= 7 else 2


def _within_search_edit_distance(left: str, right: str, maximum: int) -> bool:
    if abs(len(left) - len(right)) > maximum:
        return False
    if left == right:
        return True

    previous_previous: list[int] | None = None
    previous = list(range(len(right) + 1))
    for row_index, left_character in enumerate(left, start=1):
        current = [row_index] + [0] * len(right)
        row_minimum = current[0]
        for column_index, right_character in enumerate(right, start=1):
            current[column_index] = min(
                previous[column_index] + 1,
                current[column_index - 1] + 1,
                previous[column_index - 1] + (left_character != right_character),
            )
            if (
                previous_previous is not None
                and row_index > 1
                and column_index > 1
                and left_character == right[column_index - 2]
                and left[row_index - 2] == right_character
            ):
                current[column_index] = min(
                    current[column_index],
                    previous_previous[column_index - 2] + 1,
                )
            row_minimum = min(row_minimum, current[column_index])
        if row_minimum > maximum:
            return False
        previous_previous, previous = previous, current
    return previous[-1] <= maximum


def _search_query_forms(token: str) -> tuple[set[str], set[str]]:
    typo_sources = _search_word_forms(token)
    forms = set(typo_sources)
    for group in _SEARCH_SYNONYM_GROUPS:
        if any(
            _within_search_edit_distance(
                token,
                synonym,
                _max_search_typos(token, synonym),
            )
            for synonym in group
        ):
            for synonym in group:
                forms.update(_search_word_forms(synonym))
    return forms, typo_sources


def _offer_search_forms(offer: Offer, leaflet: Leaflet) -> set[str]:
    values = (
        leaflet.store,
        leaflet.leaflet_id,
        leaflet.validity,
        offer.product_name,
        offer.brand,
        offer.category,
        offer.pack_size,
        offer.unit_price,
        offer.promo_mechanism,
        offer.loyalty_required,
        offer.purchase_limit,
        offer.valid_dates,
        offer.notes,
        str(offer.promo_price_pln),
        str(offer.regular_price_pln or ""),
        str(offer.discount_percent or ""),
        str(offer.page_number),
        str(offer.value_score),
    )
    forms: set[str] = set()
    for value in values:
        for token in _search_tokens(value or ""):
            forms.update(_search_word_forms(token))
    return forms


def _filter_search_rows(
    query: str,
    rows: list[tuple[Offer, Leaflet]],
) -> list[tuple[Offer, Leaflet]]:
    tokens = _search_tokens(query)
    if len(tokens) > 1:
        tokens = [token for token in tokens if token not in _SEARCH_STOPWORDS]
    if not tokens:
        return []

    query_groups = [_search_query_forms(token) for token in tokens]
    row_forms = [_offer_search_forms(offer, leaflet) for offer, leaflet in rows]
    vocabulary = set().union(*row_forms) if row_forms else set()
    matched_groups: list[set[str]] = []

    vocabulary_by_length: dict[int, set[str]] = {}
    for word in vocabulary:
        vocabulary_by_length.setdefault(len(word), set()).add(word)

    for forms, typo_sources in query_groups:
        matches = forms & vocabulary
        for source in typo_sources:
            maximum = _max_search_typos(source, source)
            if not maximum:
                continue
            for length in range(max(4, len(source) - maximum), len(source) + maximum + 1):
                for candidate in vocabulary_by_length.get(length, ()):
                    if _within_search_edit_distance(
                        source,
                        candidate,
                        _max_search_typos(source, candidate),
                    ):
                        matches.add(candidate)
        if not matches:
            return []
        matched_groups.append(matches)

    return [
        row
        for row, forms in zip(rows, row_forms)
        if all(forms & matches for matches in matched_groups)
    ]


def _polish_search_stem(query: str) -> str | None:
    word = query.strip().casefold()
    if not re.fullmatch(r"[a-ząćęłńóśźż]+", word):
        return None

    for suffix in ("ami", "ach", "owie", "ów", "em", "om", "ie", "a", "y", "i", "u", "e", "o"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return None


def _normalized_offer_text(value: str | None) -> str:
    normalized = " ".join((value or "").casefold().split())
    return re.sub(r"\s*([-–])\s*", r"\1", normalized)


def _offer_duplicate_signature(offer: Offer, leaflet: Leaflet) -> tuple:
    return (
        _normalized_offer_text(leaflet.store),
        _normalized_offer_text(offer.product_name),
        round(float(offer.promo_price_pln), 2) if offer.promo_price_pln is not None else None,
    )


def _offer_information_score(offer: Offer, leaflet: Leaflet) -> int:
    brand = _normalized_offer_text(offer.brand)
    if brand in {"różne", "rozne", "różne marki", "various"}:
        brand = None
    details = (
        brand,
        offer.category,
        offer.regular_price_pln,
        offer.discount_percent,
        offer.pack_size,
        offer.unit_price,
        offer.promo_mechanism,
        offer.loyalty_required,
        offer.purchase_limit,
        offer.valid_dates or leaflet.validity,
        offer.notes,
    )
    return sum(value is not None and bool(str(value).strip()) for value in details)


def _deduplicate_search_rows(rows: list[tuple[Offer, Leaflet]]) -> list[tuple[Offer, Leaflet]]:
    selected: dict[tuple, tuple[Offer, Leaflet]] = {}
    for offer, leaflet in rows:
        signature = _offer_duplicate_signature(offer, leaflet)
        previous = selected.get(signature)
        if previous is None or _offer_information_score(offer, leaflet) > _offer_information_score(
            *previous
        ):
            selected[signature] = (offer, leaflet)
    return list(selected.values())


def _validity_intervals(value: str | None, today: date) -> list[tuple[date, date]]:
    if not value:
        return []

    matches = list(_VALIDITY_DATE.finditer(value))
    if len(matches) < 2:
        shorthand = _DAY_RANGE.search(value)
        if shorthand:
            first_day, last_day, month = (int(part) for part in shorthand.groups())
            tokens = [(first_day, month, None), (last_day, month, None)]
        elif matches:
            match = matches[0]
            tokens = [(int(match.group(1)), int(match.group(2)), match.group(3))]
        else:
            return []
    else:
        tokens = [
            (int(match.group(1)), int(match.group(2)), match.group(3))
            for match in matches[:2]
        ]

    intervals = []
    start_day, start_month, start_year = tokens[0]
    end_day, end_month, end_year = tokens[-1]
    if start_year:
        possible_start_years = [
            int(start_year) + (2000 if len(start_year) == 2 else 0)
        ]
    elif end_year:
        explicit_end_year = int(end_year) + (2000 if len(end_year) == 2 else 0)
        crosses_year = (end_month, end_day) < (start_month, start_day)
        possible_start_years = [
            explicit_end_year - (1 if crosses_year else 0)
        ]
    else:
        possible_start_years = range(today.year - 1, today.year + 2)
    for candidate_year in possible_start_years:
        try:
            start = date(candidate_year, start_month, start_day)
            resolved_end_year = (
                int(end_year) + (2000 if len(end_year) == 2 else 0)
                if end_year
                else candidate_year + ((end_month, end_day) < (start_month, start_day))
            )
            end = date(resolved_end_year, end_month, end_day)
        except ValueError:
            continue
        if end >= start:
            intervals.append((start, end))
    return intervals


def _is_current_promotion(offer: Offer, leaflet: Leaflet, today: date | None = None) -> bool:
    current_date = today or datetime.now(timezone.utc).date()
    offer_intervals = _validity_intervals(offer.valid_dates, current_date)
    if offer_intervals:
        if any(start <= current_date <= end for start, end in offer_intervals):
            return True
        if re.search(r"\b(?:od|from)\b", offer.valid_dates or "", re.IGNORECASE):
            leaflet_intervals = _validity_intervals(leaflet.validity, current_date)
            if any(
                start <= current_date <= end and offer_start <= current_date
                for start, end in leaflet_intervals
                for offer_start, _ in offer_intervals
            ):
                return True
        return False
    return any(
        start <= current_date <= end
        for start, end in _validity_intervals(leaflet.validity, current_date)
    )


def _is_future_promotion(offer: Offer, leaflet: Leaflet, target_date: date) -> bool:
    intervals = _validity_intervals(offer.valid_dates, target_date)
    if not intervals:
        intervals = _validity_intervals(leaflet.validity, target_date)
    if not intervals or any(start <= target_date <= end for start, end in intervals):
        return False

    nearest_start, nearest_end = min(
        intervals,
        key=lambda interval: (
            (interval[0] - target_date).days
            if target_date < interval[0]
            else (target_date - interval[1]).days
        ),
    )
    return nearest_start > target_date


def _serialize_leaflet(leaflet: Leaflet) -> dict:
    leaflet_dir = IMAGE_DIR / leaflet.store / leaflet.leaflet_id
    image_paths: dict[int, dict[str, Path]] = {}
    if leaflet_dir.is_dir():
        for path in leaflet_dir.iterdir():
            if path.is_file() and path.name.startswith("page_") and path.suffix.lower() in {
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
            }:
                try:
                    number = int(path.stem.removeprefix("page_"))
                except ValueError:
                    continue
                image_format = "jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else path.suffix.lower()[1:]
                image_paths.setdefault(number, {})[image_format] = path

    local_pages = []
    for number, formats in sorted(image_paths.items()):
        webp_path = formats.get("webp")
        if webp_path:
            fallback_path = _create_jpeg_fallback(webp_path)
            page = {
                "number": number,
                "url": f"/images/{leaflet.store}/{leaflet.leaflet_id}/{webp_path.name}",
            }
            if fallback_path:
                page["fallback_url"] = (
                    f"/images/{leaflet.store}/{leaflet.leaflet_id}/{fallback_path.name}"
                )
        else:
            image_path = formats.get("jpeg") or formats.get("png")
            page = {
                "number": number,
                "url": f"/images/{leaflet.store}/{leaflet.leaflet_id}/{image_path.name}",
            }
        local_pages.append(page)

    return {
        "store": leaflet.store,
        "store_variant": leaflet.store_variant,
        "leaflet_id": leaflet.leaflet_id,
        "source_url": leaflet.source_url,
        "validity": leaflet.validity,
        "pages_processed": leaflet.pages_processed,
        "generated_at": leaflet.generated_at,
        "models_used": leaflet.models_used.split(", ") if leaflet.models_used else [],
        "offers_count": len(leaflet.offers),
        "local_pages": local_pages,
        "offers": [_serialize_offer(offer, leaflet) for offer in leaflet.offers],
    }


def _create_jpeg_fallback(webp_path: Path) -> Path | None:
    fallback_path = webp_path.with_suffix(".jpg")
    if fallback_path.is_file():
        return fallback_path

    temporary_path = fallback_path.with_name(
        f".{fallback_path.name}.{secrets.token_hex(4)}.tmp"
    )
    try:
        with Image.open(webp_path) as source:
            if "A" in source.getbands():
                rgba = source.convert("RGBA")
                jpeg_image = Image.new("RGB", rgba.size, "white")
                jpeg_image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                jpeg_image = source.convert("RGB")
            jpeg_image.save(temporary_path, format="JPEG", quality=90, optimize=True)
        os.replace(temporary_path, fallback_path)
        return fallback_path
    except (OSError, ValueError) as error:
        logger.warning("Could not create JPEG fallback for %s: %s", webp_path, error)
        return None
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


@app.on_event("startup")
def startup() -> None:
    initialize_database()


@app.get("/api/health", include_in_schema=False)
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/auth/config")
def auth_config() -> dict:
    return {"registration_enabled": ALLOW_REGISTRATION}


@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest, session: Annotated[Session, Depends(get_db)]) -> dict:
    if not ALLOW_REGISTRATION:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is disabled. Ask the administrator for an account.",
        )
    email = str(payload.email).strip().lower()
    existing = session.scalar(select(User).where(func.lower(User.email) == email))
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered.")
    user = User(email=email, password_hash=_password_hash(payload.password))
    session.add(user)
    session.flush()
    return _create_token(session, user)


@app.post("/api/auth/token")
def create_access_token(payload: LoginRequest, session: Annotated[Session, Depends(get_db)]) -> dict:
    email = str(payload.email).strip().lower()
    user = session.scalar(select(User).where(func.lower(User.email) == email))
    if user is None or not _verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password.")
    return _create_token(session, user)


@app.get("/api/auth/me")
def current_user(user: Annotated[User, Depends(get_current_user)]) -> dict:
    return {"id": user.id, "email": user.email}


@app.post("/api/auth/api-keys", status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: ApiKeyRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> dict:
    key_name = payload.name.strip()
    if not key_name:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="API key name cannot be blank.")
    key = f"lo_{secrets.token_urlsafe(36)}"
    record = ApiKey(
        key_hash=_token_digest(key),
        key_prefix=key[:12],
        name=key_name,
        user_id=user.id,
    )
    session.add(record)
    session.flush()
    return {
        "id": record.id,
        "name": record.name,
        "api_key": key,
        "key_prefix": record.key_prefix,
        "created_at": record.created_at,
    }


@app.get("/api/auth/api-keys")
def list_api_keys(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    records = session.scalars(
        select(ApiKey)
        .where(ApiKey.user_id == user.id, ApiKey.revoked_at.is_(None))
        .order_by(ApiKey.created_at.desc())
    ).all()
    return [
        {
            "id": record.id,
            "name": record.name,
            "key_prefix": record.key_prefix,
            "created_at": record.created_at,
            "last_used_at": record.last_used_at,
        }
        for record in records
    ]


@app.delete("/api/auth/api-keys/{api_key_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    api_key_id: int,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> None:
    record = session.scalar(
        select(ApiKey).where(ApiKey.id == api_key_id, ApiKey.user_id == user.id)
    )
    if record is None or record.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found.")
    record.revoked_at = datetime.now(timezone.utc)


@app.get("/api/auth/usage")
def api_usage(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> dict:
    start_date = datetime.now(timezone.utc).date() - timedelta(days=89)
    rows = session.execute(
        select(ApiUsageDaily.usage_date, ApiUsageDaily.endpoint, ApiUsageDaily.status_code, ApiUsageDaily.request_count)
        .join(ApiKey, ApiUsageDaily.api_key_id == ApiKey.id)
        .where(ApiKey.user_id == user.id, ApiUsageDaily.usage_date >= start_date)
    ).all()
    by_day: dict[date, int] = {}
    by_endpoint: dict[str, int] = {}
    by_status: dict[int, int] = {}
    total = 0
    for usage_date, endpoint, code, count in rows:
        by_day[usage_date] = by_day.get(usage_date, 0) + count
        by_endpoint[endpoint] = by_endpoint.get(endpoint, 0) + count
        by_status[code] = by_status.get(code, 0) + count
        total += count
    days = [
        {
            "date": (start_date + timedelta(days=day)).isoformat(),
            "requests": by_day.get(start_date + timedelta(days=day), 0),
        }
        for day in range(90)
    ]
    return {
        "total_requests": total,
        "days": days,
        "by_endpoint": [
            {"endpoint": endpoint, "requests": count}
            for endpoint, count in sorted(by_endpoint.items(), key=lambda item: (-item[1], item[0]))
        ],
        "by_status": [
            {"status_code": code, "requests": count}
            for code, count in sorted(by_status.items())
        ],
    }


@app.get("/api/stores")
def stores(
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    rows = session.execute(
        select(Leaflet.store, Leaflet.store_variant).distinct().order_by(Leaflet.store, Leaflet.store_variant)
    ).all()
    return [{"name": name, "variants": [variant for variant in variants]} for name, variants in _group_store_variants(rows)]


def _group_store_variants(rows):
    grouped: dict[str, set[str]] = {}
    for store, variant in rows:
        grouped.setdefault(store, set()).add(variant or "regular")
    return [(store, sorted(variants)) for store, variants in sorted(grouped.items())]


@app.get("/api/public/stores")
def public_stores(session: Annotated[Session, Depends(get_db)]) -> list[dict]:
    rows = session.execute(
        select(Leaflet.store, Leaflet.store_variant).distinct().order_by(Leaflet.store, Leaflet.store_variant)
    ).all()
    return [{"name": name, "variants": variants} for name, variants in _group_store_variants(rows)]


@app.get("/api/public/config")
def public_config() -> dict:
    return {
        "show_biedronka_variants": SHOW_BIEDRONKA_VARIANTS,
        "public_site_url": PUBLIC_SITE_URL or None,
        "api_portal_url": API_PORTAL_URL or None,
        "api_endpoints_url": API_ENDPOINTS_URL or None,
    }


def _public_site_origin(request: Request) -> str:
    if PUBLIC_SITE_URL:
        return PUBLIC_SITE_URL
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",", 1)[0].strip()
    host = request.headers.get("host", request.url.netloc)
    return f"{scheme}://{host}".rstrip("/")


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
def robots_txt(request: Request) -> PlainTextResponse:
    origin = _public_site_origin(request)
    return PlainTextResponse(
        f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /images/\nSitemap: {origin}/sitemap.xml\n"
    )


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request) -> Response:
    site_origin = PUBLIC_SITE_URL or _public_site_origin(request)
    portal_origin = API_PORTAL_URL or site_origin
    locations = [
        (site_origin, path)
        for path in ("/", "/leaflets", "/search")
    ] + [
        (portal_origin, path)
        for path in ("/api-guide", "/api-access")
    ]
    urls = "".join(
        f"<url><loc>{escape(origin + path)}</loc></url>"
        for origin, path in locations
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{urls}</urlset>"
    )
    return Response(content=document, media_type="application/xml")


@app.get("/api/public/categories")
def public_categories(session: Annotated[Session, Depends(get_db)]) -> list[str]:
    return session.scalars(select(Offer.category).distinct().order_by(Offer.category)).all()


def _category_tree(session: Session) -> list[dict]:
    pairs = session.execute(
        select(Offer.category, Offer.subcategory)
        .distinct()
        .order_by(Offer.category, Offer.subcategory)
    ).all()
    tree: dict[str, set[str]] = {}
    for category, subcategory in pairs:
        tree.setdefault(category, set()).add(subcategory or f"Legacy: {category}")
    return [
        {"category": category, "subcategories": sorted(subcategories, key=str.casefold)}
        for category, subcategories in sorted(tree.items(), key=lambda item: item[0].casefold())
    ]


@app.get("/api/category-tree")
def category_tree(
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    return _category_tree(session)


@app.get("/api/public/category-tree")
def public_category_tree(session: Annotated[Session, Depends(get_db)]) -> list[dict]:
    return _category_tree(session)


@app.get("/api/stores/{store}/latest")
def latest_leaflet(
    store: str,
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
    store_variant: str | None = None,
) -> dict:
    leaflet = _latest_leaflet_record(session, store, store_variant)
    if leaflet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No leaflet found for this store.")
    return _serialize_leaflet(leaflet)


def _latest_leaflet_record(
    session: Session, store: str, store_variant: str | None = None
) -> Leaflet | None:
    query = select(Leaflet).where(func.lower(Leaflet.store) == store.lower())
    if store_variant:
        query = query.where(Leaflet.store_variant == store_variant)
    leaflets = session.scalars(
        query.order_by(Leaflet.generated_at.desc(), Leaflet.id.desc())
    ).all()
    if not leaflets:
        return None

    numeric_leaflets = [
        (int(leaflet.leaflet_id), leaflet)
        for leaflet in leaflets
        if leaflet.leaflet_id.isascii() and leaflet.leaflet_id.isdecimal()
    ]
    if numeric_leaflets:
        return max(numeric_leaflets, key=lambda item: (item[0], item[1].generated_at, item[1].id))[1]
    return leaflets[0]


@app.get("/api/public/stores/{store}/latest")
def public_latest_leaflet(
    store: str,
    session: Annotated[Session, Depends(get_db)],
    store_variant: str | None = None,
) -> dict:
    leaflet = _latest_leaflet_record(session, store, store_variant)
    if leaflet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No leaflet found for this store.")
    return _serialize_leaflet(leaflet)


def _leaflet_by_id(session: Session, leaflet_id: str, store: str | None) -> Leaflet:
    query = select(Leaflet).where(Leaflet.leaflet_id == leaflet_id)
    if store:
        query = query.where(func.lower(Leaflet.store) == store.casefold())
    leaflets = session.scalars(query.order_by(Leaflet.generated_at.desc())).all()
    if not leaflets:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leaflet not found.")
    if len(leaflets) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This leaflet ID exists for multiple stores; provide the store query parameter.",
        )
    return leaflets[0]


@app.get("/api/stores/{store}/leaflets/{leaflet_id}/offers")
def api_leaflet_offers_by_id(
    store: str,
    leaflet_id: str,
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
) -> dict:
    return _serialize_leaflet(_leaflet_by_id(session, leaflet_id, store))


@app.get("/api/leaflets/{leaflet_id}/offers")
def api_leaflet_offers_by_id_unscoped(
    leaflet_id: str,
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
    store: str | None = None,
) -> dict:
    return _serialize_leaflet(_leaflet_by_id(session, leaflet_id, store))


@app.get("/api/public/stores/{store}/leaflets/{leaflet_id}/offers")
def public_leaflet_offers_by_id(
    store: str,
    leaflet_id: str,
    session: Annotated[Session, Depends(get_db)],
) -> dict:
    return _serialize_leaflet(_leaflet_by_id(session, leaflet_id, store))


@app.get("/api/public/leaflets/{leaflet_id}/offers")
def public_leaflet_offers_by_id_unscoped(
    leaflet_id: str,
    session: Annotated[Session, Depends(get_db)],
    store: str | None = None,
) -> dict:
    return _serialize_leaflet(_leaflet_by_id(session, leaflet_id, store))


def _latest_store_offers(
    store: str,
    session: Session,
    category: str | None = None,
    q: str | None = None,
    store_variant: str | None = None,
) -> dict:
    leaflet = _latest_leaflet_record(session, store, store_variant)
    if leaflet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No leaflet found for this store.")
    query = select(Offer).where(Offer.leaflet_pk == leaflet.id)
    if category:
        query = query.where(func.lower(Offer.category) == category.lower())
    offers = session.scalars(query.order_by(Offer.value_score.desc(), Offer.product_name)).all()
    if q:
        offers = [
            offer
            for offer, _ in _filter_search_rows(q, [(offer, leaflet) for offer in offers])
        ]
    return {
        "store": leaflet.store,
        "store_variant": leaflet.store_variant,
        "leaflet_id": leaflet.leaflet_id,
        "validity": leaflet.validity,
        "items": [_serialize_offer(offer, leaflet) for offer in offers],
        "total": len(offers),
    }


@app.get("/api/stores/{store}/latest/offers")
def latest_store_offers(
    store: str,
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
    category: str | None = None,
    q: str | None = None,
    store_variant: str | None = None,
) -> dict:
    return _latest_store_offers(store, session, category, q, store_variant)


@app.get("/api/offers/latest")
def latest_offers(
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
    store: str,
    category: str | None = None,
    q: str | None = None,
    store_variant: str | None = None,
) -> dict:
    return _latest_store_offers(store, session, category, q, store_variant)


@app.get("/api/public/offers/latest")
def public_latest_offers(
    session: Annotated[Session, Depends(get_db)],
    store: str,
    category: str | None = None,
    q: str | None = None,
    store_variant: str | None = None,
) -> dict:
    return _latest_store_offers(store, session, category, q, store_variant)


@app.get("/api/offers")
def search_offers(
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
    q: str | None = None,
    store: str | None = None,
    category: str | None = None,
    store_variant: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_expired: bool = False,
    category_filter: Annotated[list[str] | None, Query()] = None,
    sort_by: Literal[
        "newest",
        "value",
        "validity_asc",
        "validity_desc",
        "discount_asc",
        "discount_desc",
    ] = "newest",
    promotion_date: date | None = None,
) -> dict:
    return _search_offers(
        session,
        q,
        store,
        category,
        store_variant,
        limit,
        offset,
        include_expired,
        category_filter,
        sort_by,
        promotion_date,
    )


@app.get("/api/public/offers")
def public_search_offers(
    session: Annotated[Session, Depends(get_db)],
    q: str | None = None,
    store: str | None = None,
    category: str | None = None,
    store_variant: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_expired: bool = False,
    category_filter: Annotated[list[str] | None, Query()] = None,
    sort_by: Literal[
        "newest",
        "value",
        "validity_asc",
        "validity_desc",
        "discount_asc",
        "discount_desc",
    ] = "newest",
    promotion_date: date | None = None,
) -> dict:
    return _search_offers(
        session,
        q,
        store,
        category,
        store_variant,
        limit,
        offset,
        include_expired,
        category_filter,
        sort_by,
        promotion_date,
    )


def _search_offers(
    session: Session,
    q: str | None,
    store: str | None,
    category: str | None,
    store_variant: str | None,
    limit: int,
    offset: int,
    include_expired: bool,
    category_filters: list[str] | None = None,
    sort_by: str = "newest",
    promotion_date: date | None = None,
) -> dict:
    query = select(Offer, Leaflet).join(Leaflet, Offer.leaflet_pk == Leaflet.id)
    filters = []
    if store:
        filters.append(func.lower(Leaflet.store) == store.lower())
    if category:
        filters.append(func.lower(Offer.category) == category.lower())
    parsed_categories = []
    for selection in category_filters or []:
        parent, separator, child = selection.partition("::")
        if not parent.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="category_filter must contain a category name.",
            )
        if separator and child:
            parsed_categories.append((parent.strip(), child.strip()))
        elif not child:
            parsed_categories.append((parent.strip(), None))
    if parsed_categories:
        filters.append(
            or_(
                *(
                    (func.lower(Offer.category) == parent.casefold())
                    if child is None
                    else and_(
                        func.lower(Offer.category) == parent.casefold(),
                        func.lower(Offer.subcategory) == child.casefold(),
                    )
                    for parent, child in parsed_categories
                )
            )
        )
    if store_variant:
        filters.append(Leaflet.store_variant == store_variant)
    if filters:
        query = query.where(*filters)
    ordered_query = query.order_by(
        Leaflet.generated_at.desc(), Offer.value_score.desc(), Offer.product_name
    )
    rows = session.execute(ordered_query).all()
    if q:
        rows = _filter_search_rows(q, rows)
    target_date = promotion_date or datetime.now(timezone.utc).date()
    rows = [
        row
        for row in rows
        if _is_current_promotion(row[0], row[1], target_date)
        or (
            include_expired
            and not _is_future_promotion(row[0], row[1], target_date)
        )
    ]
    unique_rows = _deduplicate_search_rows(rows)
    if sort_by in {"validity_asc", "validity_desc"}:
        current_date = target_date

        def validity_sort_key(row: tuple[Offer, Leaflet]) -> tuple[bool, int, str]:
            offer, leaflet = row
            intervals = _validity_intervals(offer.valid_dates or leaflet.validity, current_date)
            if not intervals:
                return (True, 0, offer.product_name.casefold())
            start, end = min(
                intervals,
                key=lambda interval: (
                    0 if interval[0] <= current_date <= interval[1] else 1,
                    abs((interval[0] - current_date).days),
                ),
            )
            ordinal = start.toordinal()
            return (False, -ordinal if sort_by == "validity_desc" else ordinal, offer.product_name.casefold())

        unique_rows.sort(key=validity_sort_key)
    elif sort_by == "value":
        unique_rows.sort(key=lambda row: row[0].value_score, reverse=True)
    elif sort_by in {"discount_asc", "discount_desc"}:
        descending = sort_by == "discount_desc"

        def discount_sort_key(row: tuple[Offer, Leaflet]) -> tuple[bool, int, str]:
            offer, _ = row
            discount = _effective_discount_percent(offer)
            if discount is None:
                return (True, 0, offer.product_name.casefold())
            return (
                False,
                -discount if descending else discount,
                offer.product_name.casefold(),
            )

        unique_rows.sort(key=discount_sort_key)
    total = len(unique_rows)
    rows = unique_rows[offset : offset + limit]
    return {"items": [_serialize_offer(offer, leaflet) for offer, leaflet in rows], "total": total}


@app.get("/api/categories")
def categories(
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
) -> list[str]:
    return session.scalars(select(Offer.category).distinct().order_by(Offer.category)).all()


@app.get("/api/store-variants")
def store_variants(
    _: Annotated[User, Depends(get_api_key_user)],
    session: Annotated[Session, Depends(get_db)],
    store: str,
) -> list[dict]:
    return _get_store_variants(session, store)


@app.get("/api/public/store-variants")
def public_store_variants(
    session: Annotated[Session, Depends(get_db)],
    store: str,
) -> list[dict]:
    return _get_store_variants(session, store)


def _get_store_variants(session: Session, store: str) -> list[dict]:
    variants = session.scalars(
        select(Leaflet.store_variant)
        .where(func.lower(Leaflet.store) == store.lower())
        .distinct()
        .order_by(Leaflet.store_variant)
    ).all()
    return [
        {
            "value": value,
            "label": "Lada Tradycyjna" if value == "traditional_counter" else "Regular store",
        }
        for value in variants
    ]
