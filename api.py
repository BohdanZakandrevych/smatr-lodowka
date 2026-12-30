import hashlib
import hmac
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Generator

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement
from starlette.staticfiles import StaticFiles

from database import ApiToken, Leaflet, Offer, User, initialize_database, session_scope


ROOT = Path(__file__).resolve().parent
IMAGE_DIR = Path(os.getenv("DOWNLOAD_DIR", str(ROOT / "downloaded_leaflets")))
TOKEN_TTL_DAYS = int(os.getenv("TOKEN_TTL_DAYS", "30"))
PASSWORD_ITERATIONS = 310_000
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
_VALIDITY_DATE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?!\d)")
_DAY_RANGE = re.compile(r"(?<!\d)(\d{1,2})\s*[-–]\s*(\d{1,2})\.(\d{1,2})(?!\d)")

app = FastAPI(title="Leaflet Offers API", version="1.0.0")
app.mount("/images", StaticFiles(directory=str(IMAGE_DIR), check_dir=False), name="images")


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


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


def _create_token(session: Session, user: User) -> dict:
    token = secrets.token_urlsafe(40)
    expires_at = datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)
    session.add(ApiToken(token_hash=_token_digest(token), user_id=user.id, expires_at=expires_at))
    return {"access_token": token, "token_type": "bearer", "expires_at": expires_at}


def _serialize_offer(offer: Offer, leaflet: Leaflet) -> dict:
    return {
        "id": offer.id,
        "store": leaflet.store,
        "leaflet_id": leaflet.leaflet_id,
        "validity": leaflet.validity,
        "generated_at": leaflet.generated_at,
        "product_name": offer.product_name,
        "brand": offer.brand,
        "category": offer.category,
        "promo_price_pln": offer.promo_price_pln,
        "regular_price_pln": offer.regular_price_pln,
        "discount_percent": offer.discount_percent,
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


def _offer_search_filter(query: str) -> ColumnElement[bool]:
    terms = [query]
    stem = _polish_search_stem(query)
    if stem and stem.casefold() != query.casefold():
        terms.append(stem)

    fields = (
        Offer.product_name,
        Offer.brand,
        Offer.category,
        Offer.pack_size,
        Offer.unit_price,
        Offer.promo_mechanism,
        Offer.loyalty_required,
        Offer.purchase_limit,
        Offer.valid_dates,
        Offer.notes,
        cast(Offer.promo_price_pln, String),
        cast(Offer.regular_price_pln, String),
        cast(Offer.discount_percent, String),
        cast(Offer.page_number, String),
        cast(Offer.value_score, String),
    )
    return or_(*(field.ilike(f"%{term}%") for term in terms for field in fields))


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


def _offer_duplicate_signature(offer: Offer, leaflet: Leaflet) -> tuple[tuple, tuple]:
    brand = _normalized_offer_text(offer.brand)
    if brand in {"różne", "rozne", "różne marki", "various"}:
        brand = ""
    core = (
        _normalized_offer_text(leaflet.store),
        _normalized_offer_text(offer.product_name),
        _normalized_offer_text(offer.category),
        round(float(offer.promo_price_pln), 2),
        round(float(offer.regular_price_pln), 2) if offer.regular_price_pln is not None else None,
        offer.discount_percent,
        _normalized_offer_text(offer.promo_mechanism),
        _normalized_offer_text(offer.loyalty_required),
    )
    details = (
        brand,
        _normalized_offer_text(offer.pack_size),
        _normalized_offer_text(offer.unit_price),
        _normalized_offer_text(offer.purchase_limit),
        _normalized_offer_text(offer.valid_dates or leaflet.validity),
    )
    return core, details


def _deduplicate_search_rows(rows: list[tuple[Offer, Leaflet]]) -> list[tuple[Offer, Leaflet]]:
    seen: dict[tuple, list[tuple]] = {}
    unique = []
    for offer, leaflet in rows:
        core, details = _offer_duplicate_signature(offer, leaflet)
        previous_details = seen.setdefault(core, [])
        if any(
            all(
                not old_value or not new_value or old_value == new_value
                for old_value, new_value in zip(old, details)
            )
            for old in previous_details
        ):
            continue
        previous_details.append(details)
        unique.append((offer, leaflet))
    return unique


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
    possible_start_years = (
        [int(start_year) + (2000 if len(start_year) == 2 else 0)]
        if start_year
        else range(today.year - 1, today.year + 2)
    )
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


def _serialize_leaflet(leaflet: Leaflet) -> dict:
    leaflet_dir = IMAGE_DIR / leaflet.store / leaflet.leaflet_id
    local_pages = []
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
                local_pages.append({"number": number, "url": f"/images/{leaflet.store}/{leaflet.leaflet_id}/{path.name}"})
    local_pages.sort(key=lambda page: page["number"])
    return {
        "store": leaflet.store,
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


@app.on_event("startup")
def startup() -> None:
    initialize_database()


@app.get("/api/health")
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


@app.get("/api/stores")
def stores(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    names = session.scalars(select(Leaflet.store).distinct().order_by(Leaflet.store)).all()
    return [{"name": name} for name in names]


@app.get("/api/stores/{store}/latest")
def latest_leaflet(
    store: str,
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> dict:
    leaflet = session.scalar(
        select(Leaflet)
        .where(func.lower(Leaflet.store) == store.lower())
        .order_by(Leaflet.generated_at.desc(), Leaflet.id.desc())
        .limit(1)
    )
    if leaflet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No leaflet found for this store.")
    return _serialize_leaflet(leaflet)


def _latest_store_offers(
    store: str,
    session: Session,
    category: str | None = None,
    q: str | None = None,
) -> dict:
    leaflet = session.scalar(
        select(Leaflet)
        .where(func.lower(Leaflet.store) == store.lower())
        .order_by(Leaflet.generated_at.desc(), Leaflet.id.desc())
        .limit(1)
    )
    if leaflet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No leaflet found for this store.")
    query = select(Offer).where(Offer.leaflet_pk == leaflet.id)
    if category:
        query = query.where(func.lower(Offer.category) == category.lower())
    if q:
        query = query.where(_offer_search_filter(q))
    offers = session.scalars(query.order_by(Offer.value_score.desc(), Offer.product_name)).all()
    return {
        "store": leaflet.store,
        "leaflet_id": leaflet.leaflet_id,
        "validity": leaflet.validity,
        "items": [_serialize_offer(offer, leaflet) for offer in offers],
        "total": len(offers),
    }


@app.get("/api/stores/{store}/latest/offers")
def latest_store_offers(
    store: str,
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
    category: str | None = None,
    q: str | None = None,
) -> dict:
    return _latest_store_offers(store, session, category, q)


@app.get("/api/offers/latest")
def latest_offers(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
    store: str,
    category: str | None = None,
    q: str | None = None,
) -> dict:
    return _latest_store_offers(store, session, category, q)


@app.get("/api/offers")
def search_offers(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
    q: str | None = None,
    store: str | None = None,
    category: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_expired: bool = False,
) -> dict:
    query = select(Offer, Leaflet).join(Leaflet, Offer.leaflet_pk == Leaflet.id)
    filters = []
    if q:
        filters.append(_offer_search_filter(q))
    if store:
        filters.append(func.lower(Leaflet.store) == store.lower())
    if category:
        filters.append(func.lower(Offer.category) == category.lower())
    if filters:
        query = query.where(*filters)
    ordered_query = query.order_by(
        Leaflet.generated_at.desc(), Offer.value_score.desc(), Offer.product_name
    )
    rows = session.execute(ordered_query).all()
    if not include_expired:
        current_date = datetime.now(timezone.utc).date()
        rows = [
            row for row in rows
            if _is_current_promotion(row[0], row[1], current_date)
        ]
    unique_rows = _deduplicate_search_rows(rows)
    total = len(unique_rows)
    rows = unique_rows[offset : offset + limit]
    return {"items": [_serialize_offer(offer, leaflet) for offer, leaflet in rows], "total": total}


@app.get("/api/categories")
def categories(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db)],
) -> list[str]:
    return session.scalars(select(Offer.category).distinct().order_by(Offer.category)).all()
