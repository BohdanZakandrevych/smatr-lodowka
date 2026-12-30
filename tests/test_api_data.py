import unittest
from datetime import date, datetime, timedelta, timezone
from os import environ
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import create_engine, func, select
from sqlalchemy.pool import StaticPool

import api
import database
import main


class ApiDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_engine = database.engine
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        database.engine = self.engine
        database.SessionLocal.configure(bind=self.engine)
        database.initialize_database()

    def tearDown(self) -> None:
        database.Base.metadata.drop_all(self.engine)
        self.engine.dispose()
        database.engine = self.previous_engine
        database.SessionLocal.configure(bind=self.previous_engine)

    def test_password_hash_and_bearer_token_authentication(self) -> None:
        password_hash = api._password_hash("correct horse battery")
        self.assertTrue(api._verify_password("correct horse battery", password_hash))
        self.assertFalse(api._verify_password("incorrect password", password_hash))

        with database.session_scope() as session:
            user = database.User(email="reader@example.com", password_hash=password_hash)
            session.add(user)
            session.flush()
            token = "test-access-token"
            session.add(
                database.ApiToken(
                    token_hash=api._token_digest(token),
                    user_id=user.id,
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                )
            )
            session.flush()
            credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
            self.assertEqual(api.get_current_user(credentials, session).email, user.email)
            with self.assertRaises(HTTPException) as error:
                api.get_current_user(None, session)
            self.assertEqual(error.exception.status_code, 401)

    def test_expired_bearer_token_is_rejected(self) -> None:
        with database.session_scope() as session:
            user = database.User(email="expired@example.com", password_hash="unused")
            session.add(user)
            session.flush()
            token = "expired-access-token"
            session.add(
                database.ApiToken(
                    token_hash=api._token_digest(token),
                    user_id=user.id,
                    expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                )
            )
            session.flush()
            credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
            with self.assertRaises(HTTPException) as error:
                api.get_current_user(credentials, session)
            self.assertEqual(error.exception.status_code, 401)

    def test_registration_flag_defaults_off_and_controls_signup(self) -> None:
        with patch.dict(environ):
            environ.pop("ALLOW_REGISTRATION", None)
            self.assertFalse(api._read_boolean_setting("ALLOW_REGISTRATION"))
        with patch.dict(environ, {"ALLOW_REGISTRATION": "true"}):
            self.assertTrue(api._read_boolean_setting("ALLOW_REGISTRATION"))
        with patch.dict(environ, {"ALLOW_REGISTRATION": "false"}):
            self.assertFalse(api._read_boolean_setting("ALLOW_REGISTRATION"))

        payload = api.RegisterRequest(email="new-reader@example.com", password="long-enough-password")
        with patch.object(api, "ALLOW_REGISTRATION", False):
            self.assertFalse(api.auth_config()["registration_enabled"])
            with database.session_scope() as session:
                with self.assertRaises(HTTPException) as error:
                    api.register(payload, session)
                self.assertEqual(error.exception.status_code, 403)
                self.assertIsNone(session.scalar(select(database.User)))

        with patch.object(api, "ALLOW_REGISTRATION", True):
            self.assertTrue(api.auth_config()["registration_enabled"])
            with database.session_scope() as session:
                token = api.register(payload, session)
                self.assertTrue(token["access_token"])

    def test_persistence_and_search_cover_all_offer_fields(self) -> None:
        database.persist_scrape_result(
            {
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "models_used": ["test-model"],
                "stores": {
                    "lidl": [
                        {
                            "leaflet_id": "test-1",
                            "validity": "today",
                            "pages_processed": 1,
                            "offers": [
                                {
                                    "product_name": "Test milk",
                                    "brand": "Farm",
                                    "category": "dairy",
                                    "promo_price_pln": 2.5,
                                    "regular_price_pln": None,
                                    "discount_percent": None,
                                    "pack_size": "500 g",
                                    "unit_price": "5 zł/kg",
                                    "promo_mechanism": None,
                                    "loyalty_required": "Lidl Plus",
                                    "purchase_limit": None,
                                    "valid_dates": "today",
                                    "page_number": 1,
                                    "value_score": 8,
                                    "notes": None,
                                }
                            ],
                        }
                    ]
                },
            }
        )

        with database.session_scope() as session:
            stored = session.scalars(
                select(database.Offer).where(api._offer_search_filter("Lidl Plus"))
            ).one()
            self.assertEqual(stored.product_name, "Test milk")
            leaflet = session.scalar(select(database.Leaflet))
            self.assertEqual(leaflet.store, "lidl")
            self.assertEqual(len(leaflet.offers), 1)

        analyzed_keys = database.get_analyzed_leaflet_keys()
        self.assertIn(("lidl", "test-1"), analyzed_keys)
        self.assertTrue(main.leaflet_was_analyzed("LIDL", "test-1", analyzed_keys))
        self.assertFalse(main.leaflet_was_analyzed("biedronka", "test-1", analyzed_keys))

    def test_extract_leaflet_pages_ignores_unresolved_image_templates(self) -> None:
        session = Mock()
        session.get.return_value.text = (
            "https://imgproxy.blix.pl/image/leaflet/123/page_1.jpeg "
            "https://imgproxy.blix.pl/image/leaflet/123/page_2.jpeg"
            "?ext=$$$EXT$$$&bucket=$$$BUCKET$$$"
        )

        page_urls = main.extract_leaflet_page_urls(
            session, "https://blix.pl/sklep/lidl/gazetka/123/"
        )

        self.assertEqual(
            page_urls,
            ["https://imgproxy.blix.pl/image/leaflet/123/page_1.jpeg?ext=webp&bucket=800"],
        )

    def test_leaflet_limit_selects_newest_after_skipping_analyzed_ids(self) -> None:
        leaflet_ids = [
            "546264",
            "546348",
            "544437",
            "545727",
            "545721",
            "546339",
            "546357",
            "546351",
            "546354",
        ]
        session = Mock()
        session.get.return_value.text = "".join(
            f'<a href="/sklep/biedronka/gazetka/{leaflet_id}/">Promo</a>'
            for leaflet_id in leaflet_ids
        )

        leaflet_urls = main.fetch_leaflet_urls(
            session, "biedronka", "https://blix.pl/sklep/biedronka/"
        )
        selected = main.select_newest_unanalyzed_leaflet_urls(
            "biedronka",
            leaflet_urls,
            {
                ("biedronka", "546264"),
                ("biedronka", "546348"),
                ("biedronka", "544437"),
                ("biedronka", "546339"),
            },
            limit=3,
        )

        self.assertEqual(len(leaflet_urls), len(leaflet_ids))
        self.assertEqual(
            [main.leaflet_id_from_url(url) for url in selected],
            ["546357", "546354", "546351"],
        )

    def test_promotion_validity_handles_year_rollover_and_fallback(self) -> None:
        today = date(2026, 12, 30)
        current_leaflet = SimpleNamespace(validity="28.12.2026 - 2.01.2027")

        self.assertTrue(
            api._is_current_promotion(
                SimpleNamespace(valid_dates="28.12-2.01"), current_leaflet, today
            )
        )
        self.assertTrue(
            api._is_current_promotion(
                SimpleNamespace(valid_dates=None), current_leaflet, today
            )
        )
        self.assertTrue(
            api._is_current_promotion(
                SimpleNamespace(valid_dates="od 28.12"), current_leaflet, today
            )
        )
        self.assertFalse(
            api._is_current_promotion(
                SimpleNamespace(valid_dates="20.12-24.12"), current_leaflet, today
            )
        )

    def test_offer_search_hides_legacy_by_default_without_deleting_it(self) -> None:
        today = date.today()
        offers = [
            ("Active promotion", today.strftime("%d.%m.%Y")),
            ("Expired promotion", (today - timedelta(days=1)).strftime("%d.%m.%Y")),
            ("Undated legacy offer", None),
        ]
        with database.session_scope() as session:
            for index, (name, valid_dates) in enumerate(offers):
                session.add(
                    database.Leaflet(
                        store="lidl",
                        leaflet_id=f"validity-test-{index}",
                        validity=None,
                        generated_at=datetime.now(timezone.utc),
                        offers=[
                            database.Offer(
                                product_name=name,
                                category="other",
                                promo_price_pln=1,
                                valid_dates=valid_dates,
                                page_number=1,
                                value_score=1,
                            )
                        ],
                    )
                )
            session.flush()

            active_result = api.search_offers(None, session, limit=30, offset=0)
            self.assertEqual(active_result["total"], 1)
            self.assertEqual(
                [item["product_name"] for item in active_result["items"]],
                ["Active promotion"],
            )

            all_result = api.search_offers(
                None, session, limit=30, offset=0, include_expired=True
            )
            self.assertEqual(all_result["total"], 3)
            self.assertEqual(
                session.scalar(select(func.count()).select_from(database.Offer)), 3
            )

    def test_search_matches_polish_inflections_for_offer_names(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        with database.session_scope() as session:
            session.add(
                database.Leaflet(
                    store="lidl",
                    leaflet_id="beer-search",
                    validity=today,
                    generated_at=datetime.now(timezone.utc),
                    offers=[
                        database.Offer(
                            product_name="8 w cenie 4 piwa",
                            category="drinks",
                            promo_price_pln=20,
                            valid_dates=today,
                            page_number=1,
                            value_score=8,
                        )
                    ],
                )
            )
            session.flush()

            result = api.search_offers(
                None, session, q="piwo", store="lidl", limit=30, offset=0
            )

        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["product_name"], "8 w cenie 4 piwa")

    def test_offer_search_deduplicates_across_leaflets_but_preserves_sources(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        generated_at = datetime.now(timezone.utc)
        offers = [
            ("older", generated_at - timedelta(days=1), None, None, "Limit 24 but. na kupon", "8 w cenie 4"),
            ("newer", generated_at, "Różne", "butelka", "limit 24 but. na kupon", "8 w cenie 4"),
            ("other-deal", generated_at, "Różne", "butelka", "limit 24 but. na kupon", "2+1 gratis"),
        ]
        with database.session_scope() as session:
            for leaflet_id, date_added, brand, pack_size, purchase_limit, mechanism in offers:
                session.add(
                    database.Leaflet(
                        store="lidl",
                        leaflet_id=leaflet_id,
                        validity=today,
                        generated_at=date_added,
                        offers=[
                            database.Offer(
                                product_name="Wszystkie piwa w butelce",
                                brand=brand,
                                category="drinks",
                                promo_price_pln=0,
                                pack_size=pack_size,
                                promo_mechanism=mechanism,
                                loyalty_required="Lidl Plus",
                                purchase_limit=purchase_limit,
                                valid_dates=today,
                                page_number=5,
                                value_score=8,
                            )
                        ],
                    )
                )
            session.flush()

            active_result = api.search_offers(
                None, session, q="piwo", store="lidl", limit=30, offset=0
            )
            all_result = api.search_offers(
                None, session, q="piwo", store="lidl", limit=30, offset=0, include_expired=True
            )
            saved_count = session.scalar(select(func.count()).select_from(database.Offer))

        self.assertEqual(active_result["total"], 2)
        self.assertEqual(all_result["total"], 2)
        self.assertEqual(saved_count, 3)
        eight_for_four = next(
            item for item in active_result["items"] if item["promo_mechanism"] == "8 w cenie 4"
        )
        self.assertEqual(eight_for_four["leaflet_id"], "newer")


if __name__ == "__main__":
    unittest.main()
