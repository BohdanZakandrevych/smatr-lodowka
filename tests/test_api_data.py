import unittest
from datetime import date, datetime, timedelta, timezone
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from PIL import Image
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

    def test_database_initialization_adds_store_variant_to_legacy_schema(self) -> None:
        legacy_engine = create_engine("sqlite://")
        with legacy_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE leaflets ("
                "id INTEGER PRIMARY KEY, store VARCHAR(80) NOT NULL, "
                "leaflet_id VARCHAR(120) NOT NULL, source_url TEXT, "
                "validity VARCHAR(160), pages_processed INTEGER NOT NULL, "
                "generated_at DATETIME NOT NULL, models_used TEXT NOT NULL)"
            )
        with patch.object(database, "engine", legacy_engine):
            database.initialize_database()

        columns = {column["name"] for column in database.inspect(legacy_engine).get_columns("leaflets")}
        self.assertIn("store_variant", columns)
        legacy_engine.dispose()

    def test_database_initialization_adds_subcategory_and_migrates_zero_price(self) -> None:
        with database.session_scope() as session:
            session.add(
                database.Leaflet(
                    store="lidl",
                    leaflet_id="legacy-category",
                    validity="01.01-02.01",
                    generated_at=datetime.now(timezone.utc),
                    offers=[
                        database.Offer(
                            product_name="Legacy multi-buy",
                            category="drinks",
                            promo_price_pln=0,
                            page_number=1,
                            value_score=5,
                        )
                    ],
                )
            )
            session.flush()
            offer_id = session.scalar(select(database.Offer.id))

        database.initialize_database()
        with database.session_scope() as session:
            offer = session.get(database.Offer, offer_id)
            self.assertEqual(offer.subcategory, "Legacy: drinks")
            self.assertIsNone(offer.promo_price_pln)
            self.assertEqual(offer.valid_dates, "01.01-02.01")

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

    def test_api_keys_are_revocable_and_usage_is_aggregated(self) -> None:
        with database.session_scope() as session:
            user = database.User(email="api-user@example.com", password_hash="unused")
            session.add(user)
            session.flush()
            generated = api.create_api_key(api.ApiKeyRequest(name="test client"), user, session)
            self.assertTrue(generated["api_key"].startswith("lo_"))
            self.assertEqual(generated["key_prefix"], generated["api_key"][:12])
            user_id = user.id
            api_key_id = generated["id"]
            api_key_value = generated["api_key"]

        with database.session_scope() as session:
            user = session.get(database.User, user_id)
            request = SimpleNamespace(state=SimpleNamespace())
            credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=api_key_value)
            authenticated = api.get_api_key_user(request, credentials, session)
            self.assertEqual(authenticated.id, user_id)
            self.assertEqual(request.state.api_key_id, api_key_id)

        api._record_api_usage(api_key_id, "/api/offers", 200)
        api._record_api_usage(api_key_id, "/api/offers", 200)
        api._record_api_usage(api_key_id, "/api/offers", 401)
        with database.session_scope() as session:
            user = session.get(database.User, user_id)
            metrics = api.api_usage(user, session)
            self.assertEqual(metrics["total_requests"], 3)
            self.assertEqual(metrics["by_endpoint"], [{"endpoint": "/api/offers", "requests": 3}])
            self.assertEqual(
                {row["status_code"]: row["requests"] for row in metrics["by_status"]},
                {200: 2, 401: 1},
            )
            api.revoke_api_key(api_key_id, user, session)

        with database.session_scope() as session:
            request = SimpleNamespace(state=SimpleNamespace())
            credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=api_key_value)
            with self.assertRaises(HTTPException) as error:
                api.get_api_key_user(request, credentials, session)
            self.assertEqual(error.exception.status_code, 401)

    def test_public_viewer_routes_are_open_and_api_data_routes_require_keys(self) -> None:
        schema = api.app.openapi()
        protected = schema["paths"]["/api/offers"]["get"]
        public = schema["paths"]["/api/public/offers"]["get"]
        public_config = schema["paths"]["/api/public/config"]["get"]
        public_tree = schema["paths"]["/api/public/category-tree"]["get"]
        protected_tree = schema["paths"]["/api/category-tree"]["get"]
        public_leaflet = schema["paths"]["/api/public/leaflets/{leaflet_id}/offers"]["get"]
        protected_leaflet = schema["paths"]["/api/leaflets/{leaflet_id}/offers"]["get"]
        public_search_parameters = {
            parameter["name"]
            for parameter in public["parameters"]
        }

        self.assertIn("security", protected)
        self.assertNotIn("security", public)
        self.assertNotIn("security", public_config)
        self.assertNotIn("security", public_tree)
        self.assertIn("security", protected_tree)
        self.assertNotIn("security", public_leaflet)
        self.assertIn("security", protected_leaflet)
        self.assertIn("promotion_date", public_search_parameters)

    def test_openapi_routes_use_their_assigned_domain_hosts(self) -> None:
        previous_schema = api.app.openapi_schema
        try:
            with (
                patch.object(api.app, "servers", [{"url": "https://endpoints.example"}]),
                patch.object(api, "API_PORTAL_URL", "https://api.example"),
                patch.object(api, "PUBLIC_SITE_URL", "https://site.example"),
            ):
                api.app.openapi_schema = None
                schema = api.app.openapi()
        finally:
            api.app.openapi_schema = previous_schema

        self.assertEqual(schema["servers"], [{"url": "https://endpoints.example"}])
        self.assertEqual(
            schema["paths"]["/api/auth/token"]["servers"],
            [{"url": "https://api.example"}],
        )
        self.assertEqual(
            schema["paths"]["/api/public/offers"]["servers"],
            [{"url": "https://site.example"}],
        )
        self.assertNotIn("/api/health", schema["paths"])
        self.assertNotIn("/robots.txt", schema["paths"])
        self.assertNotIn("/sitemap.xml", schema["paths"])

    def test_biedronka_variant_display_flag_defaults_off(self) -> None:
        with patch.dict(environ):
            environ.pop("SHOW_BIEDRONKA_VARIANTS", None)
            self.assertFalse(api._read_boolean_setting("SHOW_BIEDRONKA_VARIANTS"))
        with patch.object(api, "SHOW_BIEDRONKA_VARIANTS", False):
            self.assertFalse(api.public_config()["show_biedronka_variants"])
        with patch.object(api, "SHOW_BIEDRONKA_VARIANTS", True):
            self.assertTrue(api.public_config()["show_biedronka_variants"])

    def test_sitemap_and_robots_use_configured_public_origin(self) -> None:
        request = api.Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/sitemap.xml",
                "scheme": "http",
                "server": ("internal-api", 8000),
                "client": ("127.0.0.1", 12345),
                "headers": [(b"host", b"internal-api:8000")],
                "query_string": b"",
                "http_version": "1.1",
            }
        )
        with (
            patch.object(api, "PUBLIC_SITE_URL", "https://promocjes.example"),
            patch.object(api, "API_PORTAL_URL", "https://api.promocjes.example"),
        ):
            robots = api.robots_txt(request).body.decode()
            sitemap = api.sitemap_xml(request).body.decode()

        self.assertIn("Sitemap: https://promocjes.example/sitemap.xml", robots)
        self.assertIn("Disallow: /api/", robots)
        self.assertIn("<loc>https://api.promocjes.example/api-guide</loc>", sitemap)
        self.assertIn("<loc>https://api.promocjes.example/api-access</loc>", sitemap)
        self.assertNotIn("internal-api", sitemap)
        self.assertNotIn("https://promocjes.example/about</loc>", sitemap)

    def test_public_config_exposes_three_configured_origins(self) -> None:
        with (
            patch.object(api, "PUBLIC_SITE_URL", "https://promocjes.example"),
            patch.object(api, "API_PORTAL_URL", "https://api.promocjes.example"),
            patch.object(api, "API_ENDPOINTS_URL", "https://endpoints.promocjes.example"),
        ):
            config = api.public_config()

        self.assertEqual(config["public_site_url"], "https://promocjes.example")
        self.assertEqual(config["api_portal_url"], "https://api.promocjes.example")
        self.assertEqual(config["api_endpoints_url"], "https://endpoints.promocjes.example")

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
            stored = session.scalar(select(database.Offer))
            leaflet = session.scalar(select(database.Leaflet))
            search_result = api.search_offers(
                None,
                session,
                q="lidl plus",
                limit=30,
                offset=0,
                include_expired=True,
            )
            self.assertEqual(search_result["total"], 1)
            self.assertEqual(stored.product_name, "Test milk")
            self.assertEqual(leaflet.store, "lidl")
            self.assertEqual(leaflet.store_variant, "regular")
            self.assertEqual(len(leaflet.offers), 1)

        analyzed_keys = database.get_analyzed_leaflet_keys()
        self.assertIn(("lidl", "test-1"), analyzed_keys)
        self.assertTrue(main.leaflet_was_analyzed("LIDL", "test-1", analyzed_keys))
        self.assertFalse(main.leaflet_was_analyzed("biedronka", "test-1", analyzed_keys))

    def test_biedronka_magazine_variant_is_persisted_and_selectable(self) -> None:
        database.persist_scrape_result(
            {
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "stores": {
                    "biedronka": [
                        {
                            "leaflet_id": "regular-leaflet",
                            "store_variant": "regular",
                            "pages_processed": 1,
                            "offers": [],
                        },
                        {
                            "leaflet_id": "traditional-leaflet",
                            "store_variant": main.normalize_store_variant(
                                "biedronka", "traditional_counter"
                            ),
                            "pages_processed": 1,
                            "offers": [],
                        },
                    ]
                },
            }
        )
        with database.session_scope() as session:
            regular = api._latest_leaflet_record(session, "biedronka", "regular")
            traditional = api._latest_leaflet_record(session, "biedronka", "traditional_counter")
            self.assertEqual(regular.leaflet_id, "regular-leaflet")
            self.assertEqual(traditional.leaflet_id, "traditional-leaflet")
            self.assertEqual(
                main.normalize_store_variant("lidl", "traditional_counter"),
                "regular",
            )

    def test_latest_leaflet_uses_numeric_source_id_before_scrape_time(self) -> None:
        for leaflet_id, generated_at in (
            ("546357", datetime(2026, 12, 29, tzinfo=timezone.utc)),
            ("546351", datetime(2026, 12, 30, tzinfo=timezone.utc)),
        ):
            database.persist_scrape_result(
                {
                    "generated_at_utc": generated_at.isoformat(),
                    "stores": {
                        "biedronka": [
                            {
                                "leaflet_id": leaflet_id,
                                "pages_processed": 1,
                                "offers": [],
                            }
                        ]
                    },
                }
            )

        with database.session_scope() as session:
            latest = api._latest_leaflet_record(session, "biedronka")

        self.assertEqual(latest.leaflet_id, "546357")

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
        january_promotion = SimpleNamespace(
            valid_dates="01.01 DO 31.01.2027"
        )
        december_date = date(2026, 12, 28)
        self.assertFalse(
            api._is_current_promotion(
                january_promotion, SimpleNamespace(validity=None), december_date
            )
        )
        self.assertTrue(
            api._is_future_promotion(
                january_promotion, SimpleNamespace(validity=None), december_date
            )
        )

    def test_offer_search_hides_legacy_by_default_without_deleting_it(self) -> None:
        today = date.today()
        offers = [
            ("Active promotion", today.strftime("%d.%m.%Y")),
            ("Expired promotion", (today - timedelta(days=1)).strftime("%d.%m.%Y")),
            ("Undated legacy offer", None),
            ("Future promotion", (today + timedelta(days=1)).strftime("%d.%m.%Y")),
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
                session.scalar(select(func.count()).select_from(database.Offer)), 4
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

    def test_search_matches_chicken_leg_synonyms_across_phrase_tokens(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        with database.session_scope() as session:
            session.add(
                database.Leaflet(
                    store="biedronka",
                    leaflet_id="chicken-leg-search",
                    validity=today,
                    generated_at=datetime.now(timezone.utc),
                    offers=[
                        database.Offer(
                            product_name="Świeże udo lub podudzie z kurczaka",
                            category="meat",
                            promo_price_pln=7.99,
                            valid_dates=today,
                            page_number=40,
                            value_score=7,
                        ),
                        database.Offer(
                            product_name="Filet z piersi kurczaka",
                            category="meat",
                            promo_price_pln=15.99,
                            valid_dates=today,
                            page_number=41,
                            value_score=7,
                        ),
                    ],
                )
            )
            session.flush()

            result = api.public_search_offers(
                session, q="noga z kurczaka", limit=30, offset=0
            )
            typo_result = api.public_search_offers(
                session, q="kurczka noag", limit=30, offset=0
            )
            latest_result = api._latest_store_offers(
                "biedronka", session, q="kurczka noag"
            )

        self.assertEqual(result["total"], 1)
        self.assertEqual(
            result["items"][0]["product_name"],
            "Świeże udo lub podudzie z kurczaka",
        )
        self.assertEqual(typo_result["total"], 1)
        self.assertEqual(
            typo_result["items"][0]["product_name"],
            "Świeże udo lub podudzie z kurczaka",
        )
        self.assertEqual(latest_result["total"], 1)
        self.assertEqual(
            latest_result["items"][0]["product_name"],
            "Świeże udo lub podudzie z kurczaka",
        )

    def test_search_ignores_diacritics_and_matches_small_typos(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        with database.session_scope() as session:
            session.add(
                database.Leaflet(
                    store="biedronka",
                    leaflet_id="diacritic-search",
                    validity=today,
                    generated_at=datetime.now(timezone.utc),
                    offers=[
                        database.Offer(
                            product_name="Świeża ćwiartka z kurczaka",
                            category="meat",
                            promo_price_pln=4.99,
                            valid_dates=today,
                            page_number=41,
                            value_score=8,
                        )
                    ],
                )
            )
            session.flush()

            result = api.public_search_offers(
                session, q="cwiartka kurczka", limit=30, offset=0
            )

        self.assertEqual(result["total"], 1)
        self.assertEqual(
            result["items"][0]["product_name"],
            "Świeża ćwiartka z kurczaka",
        )

    def test_category_tree_and_multiple_category_filters(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        with database.session_scope() as session:
            session.add_all(
                [
                    database.Leaflet(
                        store="lidl",
                        leaflet_id="milk",
                        validity=today,
                        generated_at=datetime.now(timezone.utc),
                        offers=[
                            database.Offer(
                                product_name="Milk",
                                category="dairy",
                                subcategory="milk",
                                promo_price_pln=3.0,
                                valid_dates=today,
                                page_number=1,
                                value_score=5,
                            )
                        ],
                    ),
                    database.Leaflet(
                        store="kaufland",
                        leaflet_id="cheese",
                        validity=today,
                        generated_at=datetime.now(timezone.utc),
                        offers=[
                            database.Offer(
                                product_name="Cheese",
                                category="dairy",
                                subcategory="cheese",
                                promo_price_pln=4.0,
                                valid_dates=today,
                                page_number=1,
                                value_score=5,
                            )
                        ],
                    ),
                ]
            )
            session.flush()

            tree = api.public_category_tree(session)
            result = api.public_search_offers(
                session,
                limit=30,
                offset=0,
                include_expired=True,
                category_filter=["dairy::milk", "dairy::cheese"],
            )
            parent_result = api.public_search_offers(
                session,
                limit=30,
                offset=0,
                include_expired=True,
                category_filter=["dairy::"],
            )

        dairy = next(item for item in tree if item["category"] == "dairy")
        self.assertIn("milk", dairy["subcategories"])
        self.assertIn("cheese", dairy["subcategories"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(parent_result["total"], 2)

    def test_search_can_sort_by_promotion_validity(self) -> None:
        today = date.today()
        later = today - timedelta(days=1)
        earlier = today - timedelta(days=2)
        generated_at = datetime.now(timezone.utc)
        with database.session_scope() as session:
            for name, valid_date in (("Later offer", later), ("Earlier offer", earlier)):
                date_text = valid_date.strftime("%d.%m.%Y")
                session.add(
                    database.Leaflet(
                        store="lidl",
                        leaflet_id=name,
                        validity=date_text,
                        generated_at=generated_at,
                        offers=[
                            database.Offer(
                                product_name=name,
                                category="dairy",
                                subcategory="milk",
                                promo_price_pln=2.0,
                                valid_dates=date_text,
                                page_number=1,
                                value_score=5,
                            )
                        ],
                    )
                )
            session.flush()
            result = api.public_search_offers(
                session,
                limit=30,
                offset=0,
                include_expired=True,
                sort_by="validity_asc",
            )

        self.assertEqual(
            [item["product_name"] for item in result["items"]],
            ["Earlier offer", "Later offer"],
        )

    def test_search_can_sort_by_effective_discount_percentage(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        generated_at = datetime.now(timezone.utc)
        offers = [
            ("2+1 free", None, "2+1 gratis"),
            ("Explicit discount", 20, None),
            ("Unknown discount", None, None),
        ]
        with database.session_scope() as session:
            for name, discount, mechanism in offers:
                session.add(
                    database.Leaflet(
                        store="lidl",
                        leaflet_id=name,
                        validity=today,
                        generated_at=generated_at,
                        offers=[
                            database.Offer(
                                product_name=name,
                                category="dairy",
                                promo_price_pln=None,
                                discount_percent=discount,
                                promo_mechanism=mechanism,
                                valid_dates=today,
                                page_number=1,
                                value_score=5,
                            )
                        ],
                    )
                )
            session.flush()
            descending = api.public_search_offers(
                session, limit=30, offset=0, sort_by="discount_desc"
            )
            ascending = api.public_search_offers(
                session, limit=30, offset=0, sort_by="discount_asc"
            )

        self.assertEqual(
            [item["product_name"] for item in descending["items"]],
            ["2+1 free", "Explicit discount", "Unknown discount"],
        )
        self.assertEqual(
            [item["product_name"] for item in ascending["items"]],
            ["Explicit discount", "2+1 free", "Unknown discount"],
        )

    def test_search_filters_offers_valid_on_a_selected_historical_date(self) -> None:
        selected_date = date.today() - timedelta(days=14)
        offers = [
            ("Promotion on selected date", selected_date),
            ("Expired before selected date", selected_date - timedelta(days=1)),
            ("Future from selected date", selected_date + timedelta(days=1)),
            ("Undated legacy offer", None),
        ]
        generated_at = datetime.now(timezone.utc)
        with database.session_scope() as session:
            for name, valid_date in offers:
                date_text = valid_date.strftime("%d.%m.%Y") if valid_date else None
                session.add(
                    database.Leaflet(
                        store="lidl",
                        leaflet_id=name,
                        validity=None,
                        generated_at=generated_at,
                        offers=[
                            database.Offer(
                                product_name=name,
                                category="dairy",
                                subcategory="milk",
                                promo_price_pln=2.0,
                                valid_dates=date_text,
                                page_number=1,
                                value_score=5,
                            )
                        ],
                    )
                )
            session.add(
                database.Leaflet(
                    store="lidl",
                    leaflet_id="January 2027 promotion",
                    validity=None,
                    generated_at=generated_at,
                    offers=[
                        database.Offer(
                            product_name="January 2027 promotion",
                            category="dairy",
                            subcategory="milk",
                            promo_price_pln=2.0,
                            valid_dates="01.01 DO 31.01.2027",
                            page_number=1,
                            value_score=5,
                        )
                    ],
                )
            )
            session.flush()

            result = api.public_search_offers(
                session,
                limit=30,
                offset=0,
                promotion_date=selected_date,
                include_expired=True,
            )

        self.assertEqual(result["total"], 3)
        self.assertEqual(
            {item["product_name"] for item in result["items"]},
            {
                "Promotion on selected date",
                "Expired before selected date",
                "Undated legacy offer",
            },
        )

    def test_offer_search_keeps_richest_duplicate_across_leaflets_and_stores(self) -> None:
        today = date.today().strftime("%d.%m.%Y")
        generated_at = datetime.now(timezone.utc)
        offers = [
            (
                "newer-but-sparse",
                generated_at + timedelta(days=1),
                "lidl",
                "Wszystkie piwa w butelce",
                None,
                None,
                "Limit 24 but. na kupon",
                "8 w cenie 4",
                None,
                None,
            ),
            (
                "older-but-richer",
                generated_at,
                "lidl",
                "Wszystkie piwa w butelce",
                "Żywiec",
                "butelka",
                "Limit 24 but. na kupon",
                "8 w cenie 4",
                5.99,
                "3,99 zł/l",
            ),
            (
                "other-deal",
                generated_at,
                "lidl",
                "Wszystkie piwa w puszce",
                "Różne",
                "puszka",
                "Limit 24 but. na kupon",
                "2+1 gratis",
                None,
                None,
            ),
            (
                "same-offer-other-store",
                generated_at,
                "biedronka",
                "Wszystkie piwa w butelce",
                "Żywiec",
                "butelka",
                "Limit 24 but. na kupon",
                "8 w cenie 4",
                5.99,
                "3,99 zł/l",
            ),
        ]
        with database.session_scope() as session:
            for (
                leaflet_id,
                date_added,
                store,
                product_name,
                brand,
                pack_size,
                purchase_limit,
                mechanism,
                regular_price,
                unit_price,
            ) in offers:
                session.add(
                    database.Leaflet(
                        store=store,
                        leaflet_id=leaflet_id,
                        validity=today,
                        generated_at=date_added,
                        offers=[
                            database.Offer(
                                product_name=product_name,
                                brand=brand,
                                category="drinks",
                                promo_price_pln=0,
                                regular_price_pln=regular_price,
                                discount_percent=30 if regular_price else None,
                                pack_size=pack_size,
                                unit_price=unit_price,
                                promo_mechanism=mechanism,
                                loyalty_required="Lidl Plus" if store == "lidl" else None,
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
                None, session, q="piwo", limit=30, offset=0
            )
            all_result = api.search_offers(
                None, session, q="piwo", limit=30, offset=0, include_expired=True
            )
            saved_count = session.scalar(select(func.count()).select_from(database.Offer))

        self.assertEqual(active_result["total"], 3)
        self.assertEqual(all_result["total"], 3)
        self.assertEqual(saved_count, 4)
        eight_for_four = next(
            item
            for item in active_result["items"]
            if item["store"] == "lidl" and item["product_name"] == "Wszystkie piwa w butelce"
        )
        self.assertEqual(eight_for_four["leaflet_id"], "older-but-richer")
        self.assertEqual(eight_for_four["brand"], "Żywiec")
        self.assertEqual(eight_for_four["unit_price"], "3,99 zł/l")
        self.assertEqual(
            sum(item["product_name"] == "Wszystkie piwa w butelce" for item in active_result["items"]),
            2,
        )

    def test_scraper_consolidates_same_name_and_price_using_richer_record(self) -> None:
        sparse = {
            "product_name": "Piwo",
            "promo_price_pln": 5.0,
            "pack_size": None,
            "value_score": 4,
        }
        richer = {
            **sparse,
            "brand": "Brand",
            "pack_size": "500 ml",
            "promo_mechanism": "2+1 gratis",
        }

        self.assertEqual(main.deduplicate_items([sparse, richer]), [richer])

    def test_scraper_preserves_unknown_multi_buy_price_as_null(self) -> None:
        item = main.PromoItem(
            product_name="10+10 piw",
            category="drinks",
            subcategory="beer",
            promo_price_pln=None,
            promo_mechanism="10+10",
            page_number=1,
            value_score=5,
        )

        deduplicated = main.deduplicate_items([item.model_dump()])

        self.assertIsNone(deduplicated[0]["promo_price_pln"])
        self.assertEqual(deduplicated[0]["promo_mechanism"], "10+10")

    def test_scraper_keeps_cover_page_first_and_splits_remaining_pages_by_batch(self) -> None:
        pages = [(page, b"page", "image/jpeg") for page in range(1, 13)]

        batches = list(main._batches_with_cover_page(pages, 5))

        self.assertEqual([[page[0] for page in batch] for batch in batches], [
            [1],
            [2, 3, 4, 5, 6],
            [7, 8, 9, 10, 11],
            [12],
        ])

    def test_leaflet_id_endpoint_returns_full_leaflet_and_rejects_ambiguous_ids(self) -> None:
        with database.session_scope() as session:
            session.add_all(
                [
                    database.Leaflet(
                        store=store,
                        leaflet_id="shared-id",
                        validity="01.01-02.01",
                        generated_at=datetime.now(timezone.utc),
                        offers=[
                            database.Offer(
                                product_name=f"Offer from {store}",
                                category="dairy",
                                subcategory="milk",
                                promo_price_pln=3.0,
                                page_number=1,
                                value_score=5,
                            )
                        ],
                    )
                    for store in ("lidl", "biedronka")
                ]
            )
            session.flush()

            with self.assertRaises(HTTPException) as error:
                api._leaflet_by_id(session, "shared-id", None)
            self.assertEqual(error.exception.status_code, 409)

            leaflet = api._leaflet_by_id(session, "shared-id", "lidl")
            result = api._serialize_leaflet(leaflet)

        self.assertEqual(result["leaflet_id"], "shared-id")
        self.assertEqual([offer["product_name"] for offer in result["offers"]], ["Offer from lidl"])

    def test_webp_leaflet_pages_include_a_jpeg_fallback(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            image_directory = Path(temporary_directory) / "lidl" / "webp-leaflet"
            image_directory.mkdir(parents=True)
            webp_path = image_directory / "page_001.webp"
            Image.new("RGB", (4, 3), "white").save(webp_path, format="WEBP")
            leaflet = SimpleNamespace(
                store="lidl",
                leaflet_id="webp-leaflet",
                store_variant="regular",
                source_url=None,
                validity=None,
                pages_processed=1,
                generated_at=datetime.now(timezone.utc),
                models_used="",
                offers=[],
            )

            with patch.object(api, "IMAGE_DIR", Path(temporary_directory)):
                result = api._serialize_leaflet(leaflet)

            page = result["local_pages"][0]
            self.assertEqual(page["url"], "/images/lidl/webp-leaflet/page_001.webp")
            self.assertEqual(
                page["fallback_url"], "/images/lidl/webp-leaflet/page_001.jpg"
            )
            with Image.open(image_directory / "page_001.jpg") as fallback:
                self.assertEqual(fallback.format, "JPEG")

    def test_free_item_promotions_get_effective_discount_percent(self) -> None:
        cases = {
            "2+1 gratis": 33,
            "1 + 1 GRATIS": 50,
            "3+2 szt. gratis": 40,
            "10+10": None,
            "second item -50%": 25,
        }
        for mechanism, expected in cases.items():
            with self.subTest(mechanism=mechanism):
                offer = SimpleNamespace(
                    discount_percent=None,
                    promo_mechanism=mechanism,
                )
                self.assertEqual(api._effective_discount_percent(offer), expected)

        explicit_discount = SimpleNamespace(
            discount_percent=25,
            promo_mechanism="2+1 gratis",
        )
        self.assertEqual(api._effective_discount_percent(explicit_discount), 33)

        second_discount = SimpleNamespace(
            discount_percent=84,
            promo_mechanism="drugi 84% taniej",
            regular_price_pln=6.99,
            promo_price_pln=3.99,
        )
        self.assertEqual(api._effective_discount_percent(second_discount), 42)

        cheaper_second_discount = SimpleNamespace(
            discount_percent=80,
            promo_mechanism="Każda z 2 sztuk drugi, tańszy produkt -80%",
            regular_price_pln=None,
            promo_price_pln=None,
        )
        self.assertEqual(api._effective_discount_percent(cheaper_second_discount), 40)

        ai_calculated_cheaper_discount = SimpleNamespace(
            discount_percent=31,
            promo_mechanism="Każda z 2 sztuk drugi, tańszy produkt -80%",
            regular_price_pln=30.0,
            promo_price_pln=5.0,
        )
        self.assertEqual(api._effective_discount_percent(ai_calculated_cheaper_discount), 31)

        unknown_cheaper_discount = SimpleNamespace(
            discount_percent=None,
            promo_mechanism="Każda z 2 sztuk drugi, tańszy produkt -80%",
            regular_price_pln=None,
            promo_price_pln=None,
        )
        self.assertIsNone(api._effective_discount_percent(unknown_cheaper_discount))

        third_for_one_zloty = SimpleNamespace(
            discount_percent=87,
            promo_mechanism="trzeci za 1 zł",
            regular_price_pln=7.99,
            promo_price_pln=1.0,
        )
        self.assertEqual(api._effective_discount_percent(third_for_one_zloty), 29)

        no_regular_price = SimpleNamespace(
            discount_percent=87,
            promo_mechanism="trzeci za 1 zł",
            regular_price_pln=None,
            promo_price_pln=1.0,
        )
        self.assertIsNone(api._effective_discount_percent(no_regular_price))

        offer = SimpleNamespace(
            id=1,
            product_name="Test product",
            brand=None,
            category="other",
            subcategory=None,
            promo_price_pln=None,
            regular_price_pln=None,
            discount_percent=None,
            pack_size=None,
            unit_price=None,
            promo_mechanism="2+1 gratis",
            loyalty_required=None,
            purchase_limit=None,
            valid_dates=None,
            page_number=1,
            value_score=5,
            notes=None,
        )
        leaflet = SimpleNamespace(
            store="lidl",
            store_variant="regular",
            leaflet_id="discount-test",
            validity=None,
            generated_at=datetime.now(timezone.utc),
        )
        serialized = api._serialize_offer(offer, leaflet)
        self.assertIsNone(serialized["promo_price_pln"])
        self.assertEqual(serialized["discount_percent"], 33)


if __name__ == "__main__":
    unittest.main()
