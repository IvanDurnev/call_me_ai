from __future__ import annotations

import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from flask import Flask

from app.routes import main_bp
from app.extensions import db
from app.models import AppUser, Hero, SubscriptionPurchase


class MiniappPickerVisibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        self.app = Flask(
            __name__,
            template_folder=str(project_root / "templates"),
            static_folder=str(project_root / "static"),
        )
        self.app.config.update(
            SECRET_KEY="test-secret",
            TESTING=True,
            PUBLIC_BASE_URL="https://example.test",
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        self.app.register_blueprint(main_bp)
        db.init_app(self.app)
        with self.app.app_context():
            db.create_all()
            db.session.add(AppUser(id=7, email="user@example.com", name="User", phone="", email_verified=True))
            db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def test_telegram_picker_shows_only_active_characters(self) -> None:
        characters = [
            {
                "slug": "active-hero",
                "name": "Active Hero",
                "description": "Visible character",
                "emoji": "A",
                "is_active": True,
            },
            {
                "slug": "inactive-hero",
                "name": "Inactive Hero",
                "description": "Should be hidden",
                "emoji": "I",
                "is_active": False,
            },
            {
                "slug": "inactive-hero-string",
                "name": "Inactive Hero String",
                "description": "Should be hidden",
                "emoji": "S",
                "is_active": "false",
            },
        ]

        with patch("app.routes.list_characters", return_value=characters):
            response = self.client.get("/miniapp")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Active Hero", html)
        self.assertNotIn("Inactive Hero", html)
        self.assertNotIn("Inactive Hero String", html)

    def _create_max_heroes(self):
        with self.app.app_context():
            db.session.add_all([
                Hero(slug="max-visible", name="MAX Visible Hero", realtime_settings_json={"show_in_max": True}),
                Hero(slug="max-hidden", name="MAX Hidden Hero"),
                Hero(slug="max-inactive", name="MAX Inactive Hero", is_active=False,
                     realtime_settings_json={"show_in_max": True}),
            ])
            db.session.commit()

    def test_max_picker_requires_access_and_lists_only_enabled_heroes(self):
        self._create_max_heroes()
        path = "/max/miniapp"
        anonymous = self.client.get(path)
        self.assertIn("Войдите", anonymous.text)
        self.assertNotIn("MAX Visible Hero", anonymous.text)
        self.assertEqual(self.client.get(path + "/max-visible").location, path)

        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        self.app.config["TRY_CALLS_NUMBER"] = 0
        self.assertIn("Доступные минуты закончились", self.client.get(path).text)
        self.assertNotIn("MAX Visible Hero", self.client.get(path).text)
        self.assertEqual(self.client.get(path + "/max-visible").location, path)

        self.app.config["TRY_CALLS_NUMBER"] = 1
        response = self.client.get(path)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("Нажмите на персонажа, чтобы позвонить ему", response.text)
        self.assertIn("MAX Visible Hero", response.text)
        self.assertNotIn("MAX Hidden Hero", response.text)
        self.assertNotIn("MAX Inactive Hero", response.text)
        self.assertEqual(self.client.get(path + "/max-visible").status_code, 200)
        self.assertEqual(self.client.get(path + "/max-hidden").status_code, 404)
        self.assertEqual(self.client.post("/api/call-sessions/start", json={
            "character_slug": "max-hidden", "started_from": "max-miniapp",
        }).status_code, 403)

    def test_max_picker_accepts_paid_minutes_and_requires_verified_email(self):
        self._create_max_heroes()
        self.app.config["TRY_CALLS_NUMBER"] = 0
        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        with self.app.app_context():
            db.session.add(SubscriptionPurchase(
                app_user_id=7, invoice_id="max-test-paid", plan_name="Пакет",
                amount=99, paid_at=datetime.utcnow(), status="paid",
                provider_payload_json={"pricing_plan": {"kind": "call_package", "minutes_included": 10}},
            ))
            db.session.commit()
        self.assertIn("MAX Visible Hero", self.client.get("/max/miniapp").text)

        with self.app.app_context():
            db.session.get(AppUser, 7).email_verified = False
            db.session.commit()
        response = self.client.get("/max/miniapp")
        self.assertIn("Подтвердите почту", response.text)
        self.assertNotIn("MAX Visible Hero", response.text)

    def test_index_links_to_web_messenger_without_telegram_source(self) -> None:
        characters = [
            {
                "slug": "active-hero",
                "name": "Active Hero",
                "description": "Visible character",
                "emoji": "A",
                "is_active": True,
            }
        ]

        with patch("app.routes.list_characters", return_value=characters):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('href="/web"', html)
        self.assertNotIn("source=telegram-miniapp", html)

    def test_anonymous_web_miniapp_redirects_to_login(self) -> None:
        response = self.client.get("/miniapp/active-hero")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers["Location"]).path, "/login")

    def test_anonymous_web_messenger_redirects_to_login(self) -> None:
        response = self.client.get("/web")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers["Location"]).path, "/login")

    def test_web_messenger_renders_single_page_chat_switcher(self) -> None:
        characters = [
            {
                "slug": "active-hero",
                "name": "Active Hero",
                "description": "Visible character",
                "emoji": "A",
                "is_active": True,
            },
            {
                "slug": "second-hero",
                "name": "Second Hero",
                "description": "Second visible character",
                "emoji": "B",
                "is_active": True,
            },
        ]

        with (
            patch("app.routes._current_app_user", return_value=SimpleNamespace(id=7, email="user@example.com")),
            patch("app.routes._app_user_ready_for_calls", return_value=True),
            patch("app.routes._app_user_access_state", return_value={"has_call_access": True}),
            patch("app.routes._list_user_calls", return_value=[]),
            patch("app.routes.list_characters", return_value=characters),
        ):
            response = self.client.get("/web")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Беседы", html)
        self.assertIn("web-characters-data", html)
        self.assertIn("Second Hero", html)
        self.assertIn('class="web-contact-card is-active"', html)
        self.assertNotIn('href="/web/active-hero"', html)

    def test_web_slug_redirects_to_single_web_route(self) -> None:
        response = self.client.get("/web/second-hero", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/web")

    def test_web_chat_api_returns_character_reply(self) -> None:
        with (
            patch("app.routes._current_app_user", return_value=SimpleNamespace(id=7, email="user@example.com")),
            patch("app.routes._app_user_ready_for_calls", return_value=True),
            patch("app.routes.get_character", return_value={"slug": "active-hero", "name": "Active Hero", "description": "Visible character"}),
            patch("app.routes.generate_chat_reply", return_value="Привет! Я рядом.") as generate_reply,
        ):
            self.app.config["OPENAI_API_KEY"] = "test-key"
            self.app.config["OPENAI_CHAT_MODEL"] = "gpt-4o-mini"
            response = self.client.post(
                "/api/web-chat",
                json={
                    "character_slug": "active-hero",
                    "messages": [{"role": "user", "text": "Привет"}],
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["message"]["text"], "Привет! Я рядом.")
        generate_reply.assert_called_once()

    def test_web_chat_api_requires_last_user_message(self) -> None:
        with (
            patch("app.routes._current_app_user", return_value=SimpleNamespace(id=7, email="user@example.com")),
            patch("app.routes._app_user_ready_for_calls", return_value=True),
            patch("app.routes.get_character", return_value={"slug": "active-hero", "name": "Active Hero", "description": "Visible character"}),
        ):
            self.app.config["OPENAI_API_KEY"] = "test-key"
            response = self.client.post(
                "/api/web-chat",
                json={
                    "character_slug": "active-hero",
                    "messages": [{"role": "assistant", "text": "Привет"}],
                },
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Last message must be from the user", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
