import os
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Generator

from sqlalchemy import (
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker


database_url = os.getenv("DATABASE_URL")
if database_url:
    engine = create_engine(database_url, pool_pre_ping=True)
else:
    engine = create_engine(
        URL.create(
            "postgresql+psycopg",
            username=os.getenv("POSTGRES_USER", "offers"),
            password=os.getenv("POSTGRES_PASSWORD", "offers"),
            host=os.getenv("POSTGRES_HOST", "localhost"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB", "offers"),
        ),
        pool_pre_ping=True,
    )
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    tokens: Mapped[list["ApiToken"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    user: Mapped[User] = relationship(back_populates="tokens")


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(100))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    user: Mapped[User] = relationship()


class ApiUsageDaily(Base):
    __tablename__ = "api_usage_daily"

    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id", ondelete="CASCADE"), primary_key=True)
    usage_date: Mapped[date] = mapped_column(Date, primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(200), primary_key=True)
    status_code: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_count: Mapped[int] = mapped_column(Integer, default=0)


class Leaflet(Base):
    __tablename__ = "leaflets"

    id: Mapped[int] = mapped_column(primary_key=True)
    store: Mapped[str] = mapped_column(String(80), index=True)
    store_variant: Mapped[str] = mapped_column(String(40), default="regular", index=True)
    leaflet_id: Mapped[str] = mapped_column(String(120))
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    validity: Mapped[str | None] = mapped_column(String(160), nullable=True)
    pages_processed: Mapped[int] = mapped_column(Integer, default=0)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    models_used: Mapped[str] = mapped_column(Text, default="")
    offers: Mapped[list["Offer"]] = relationship(back_populates="leaflet", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint("store", "leaflet_id", name="uq_leaflet_store_id"),)


class Offer(Base):
    __tablename__ = "offers"

    id: Mapped[int] = mapped_column(primary_key=True)
    leaflet_pk: Mapped[int] = mapped_column(ForeignKey("leaflets.id", ondelete="CASCADE"), index=True)
    product_name: Mapped[str] = mapped_column(Text)
    brand: Mapped[str | None] = mapped_column(String(250), nullable=True)
    category: Mapped[str] = mapped_column(String(120), index=True)
    subcategory: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    promo_price_pln: Mapped[float | None] = mapped_column(Float, nullable=True)
    regular_price_pln: Mapped[float | None] = mapped_column(Float, nullable=True)
    discount_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pack_size: Mapped[str | None] = mapped_column(String(250), nullable=True)
    unit_price: Mapped[str | None] = mapped_column(String(250), nullable=True)
    promo_mechanism: Mapped[str | None] = mapped_column(Text, nullable=True)
    loyalty_required: Mapped[str | None] = mapped_column(String(250), nullable=True)
    purchase_limit: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid_dates: Mapped[str | None] = mapped_column(String(250), nullable=True)
    page_number: Mapped[int] = mapped_column(Integer, index=True)
    value_score: Mapped[int] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    leaflet: Mapped[Leaflet] = relationship(back_populates="offers")


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def initialize_database() -> None:
    Base.metadata.create_all(engine)
    leaflet_columns = {column["name"] for column in inspect(engine).get_columns("leaflets")}
    if "store_variant" not in leaflet_columns:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE leaflets ADD COLUMN store_variant VARCHAR(40) NOT NULL DEFAULT 'regular'")
            )

    offer_columns = {column["name"]: column for column in inspect(engine).get_columns("offers")}
    with engine.begin() as connection:
        if "subcategory" not in offer_columns:
            connection.execute(text("ALTER TABLE offers ADD COLUMN subcategory VARCHAR(160)"))
        if engine.dialect.name == "postgresql" and not offer_columns["promo_price_pln"]["nullable"]:
            connection.execute(text("ALTER TABLE offers ALTER COLUMN promo_price_pln DROP NOT NULL"))
        connection.execute(
            text(
                "UPDATE offers SET subcategory = 'Legacy: ' || category "
                "WHERE subcategory IS NULL OR trim(subcategory) = ''"
            )
        )
        connection.execute(
            text(
                "UPDATE offers SET valid_dates = ("
                "SELECT leaflets.validity FROM leaflets WHERE leaflets.id = offers.leaflet_pk"
                ") WHERE (valid_dates IS NULL OR trim(valid_dates) = '') "
                "AND EXISTS (SELECT 1 FROM leaflets WHERE leaflets.id = offers.leaflet_pk "
                "AND leaflets.validity IS NOT NULL AND trim(leaflets.validity) <> '')"
            )
        )
        connection.execute(
            text("UPDATE offers SET promo_price_pln = NULL WHERE promo_price_pln = 0")
        )


def get_analyzed_leaflet_keys() -> set[tuple[str, str]]:
    with session_scope() as session:
        rows = session.execute(select(Leaflet.store, Leaflet.leaflet_id)).all()
    return {(store.strip().lower(), str(leaflet_id)) for store, leaflet_id in rows}


def persist_scrape_result(result: dict) -> int:
    generated_at = datetime.fromisoformat(result["generated_at_utc"])
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=timezone.utc)
    models_used = ", ".join(result.get("models_used", []))
    saved = 0

    with session_scope() as session:
        for store, leaflets in result.get("stores", {}).items():
            for data in leaflets:
                leaflet = session.scalar(
                    select(Leaflet).where(
                        Leaflet.store == store,
                        Leaflet.leaflet_id == str(data["leaflet_id"]),
                    )
                )
                if leaflet is None:
                    leaflet = Leaflet(
                        store=store,
                        leaflet_id=str(data["leaflet_id"]),
                        generated_at=generated_at,
                    )
                    session.add(leaflet)
                    session.flush()

                leaflet.store_variant = data.get("store_variant", "regular")
                leaflet.source_url = data.get("source_url")
                leaflet.validity = data.get("validity")
                leaflet.pages_processed = int(data.get("pages_processed") or 0)
                leaflet.generated_at = generated_at
                leaflet.models_used = models_used
                leaflet.offers.clear()
                offers = []
                for offer in data.get("offers", []):
                    offer_data = dict(offer)
                    offer_data["subcategory"] = offer_data.get("subcategory") or (
                        f"Legacy: {offer_data['category']}" if offer_data.get("category") else "Legacy"
                    )
                    offer_data["valid_dates"] = offer_data.get("valid_dates") or data.get("validity")
                    if offer_data.get("promo_price_pln") == 0:
                        offer_data["promo_price_pln"] = None
                    offers.append(Offer(**offer_data))
                leaflet.offers.extend(offers)
                saved += len(data.get("offers", []))

    return saved
