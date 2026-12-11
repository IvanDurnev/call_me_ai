from __future__ import annotations

import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from flask import Flask

from app.account_linking import build_link_payload, link_max_account, link_telegram_account
from app.max_miniapp_session import MAX_SESSION_COOKIE
from app.routes import main_bp
from app.extensions import db
from app.models import AppUser, CallSession, Hero, PricingPlan, SubscriptionPurchase
from app.services.call_balance_notices import call_balance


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
            response = self.client.get("/miniapp?source=telegram-miniapp")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("<h1>Мои контакты</h1>", html)
        self.assertIn("max-picker.css", html)
        self.assertIn('<ul class="max-start-characters"', html)
        self.assertIn('href="/miniapp/active-hero?source=telegram-miniapp"', html)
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

    def test_purchase_link_opens_plan_selection_after_login(self):
        self.app.config.update(CLOUDPAYMENTS_PUBLIC_ID="test-id", CLOUDPAYMENTS_API_PASSWORD="test-key")
        with self.app.app_context():
            db.session.add(PricingPlan(code="minutes", name="Пакет минут", price=100, calls_included=10, is_active=True))
            db.session.commit()

        self.assertIn("1 минута звонков после регистрации", self.client.get("/register").text)
        login = self.client.get("/account?plans=1")
        self.assertEqual(login.status_code, 302)
        self.assertIn("account?plans%3D1", login.location)

        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        account = self.client.get("/account?plans=1").text
        self.assertIn('data-open-on-load="true"', account)
        self.assertIn("Перейти к оплате", account)

    def test_trial_allowance_in_admin_applies_to_subsequent_registrations(self):
        path = "/admin/pricing-plans"
        self.assertEqual(self.client.get(path).status_code, 302)
        with patch("app.routes._current_admin", return_value=True):
            page = self.client.get(path)
            self.assertIn("Минуты после регистрации", page.text)
            with self.client.session_transaction() as state:
                token = state["admin_trial_settings_csrf"]
            self.assertEqual(self.client.post(path, data={"trial_minutes": 5}).status_code, 400)
            self.assertEqual(self.client.post(path, data={"csrf_token": token, "trial_minutes": -1}).status_code, 400)
            response = self.client.post(path, data={"csrf_token": token, "trial_minutes": 5}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn("Лимит сохранён.", response.text)
        self.assertIn("5 мин. звонков после регистрации", self.client.get("/register").text)

        with self.app.app_context():
            earlier = db.session.get(AppUser, 7)
            later = AppUser(email="later@example.test", name="Later", phone="")
            db.session.add(later)
            db.session.commit()
            self.assertEqual(call_balance(earlier)["trial_remaining_seconds"], 60)
            self.assertEqual(call_balance(later)["trial_remaining_seconds"], 300)
            later_id = later.id

        with patch("app.routes._current_admin", return_value=True):
            response = self.client.post(path, data={"csrf_token": token, "trial_minutes": 0})
            self.assertEqual(response.status_code, 302)
        self.assertIn("Создайте аккаунт", self.client.get("/register").text)
        with self.app.app_context():
            latest = AppUser(email="latest@example.test", name="Latest", phone="")
            db.session.add(latest)
            db.session.commit()
            self.assertEqual(call_balance(latest)["trial_remaining_seconds"], 0)
            self.assertEqual(call_balance(db.session.get(AppUser, later_id))["trial_remaining_seconds"], 300)

    def test_telegram_visibility_only_hides_the_character_in_telegram(self):
        self._create_max_heroes()
        self.app.config["TRY_CALLS_NUMBER"] = 1
        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        with self.app.app_context():
            hero = Hero.query.filter_by(slug="max-visible").one()
            hero.realtime_settings_json = {"show_in_max": True, "show_in_telegram": False}
            db.session.commit()

        contacts = self.client.get("/miniapp?source=telegram-miniapp").text
        self.assertIn("MAX Hidden Hero", contacts)
        self.assertNotIn("MAX Visible Hero", contacts)
        self.assertIn("MAX Visible Hero", self.client.get("/max/miniapp").text)
        self.assertEqual(self.client.get("/miniapp/max-visible?source=telegram-miniapp").status_code, 404)
        self.assertEqual(self.client.get("/miniapp/max-visible").status_code, 200)
        payload = {"character_slug": "max-visible", "started_from": "telegram-miniapp"}
        self.assertEqual(self.client.post("/api/call-sessions/start", json=payload).status_code, 403)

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
        self.assertIn("<h1>Мои контакты</h1>", response.text)
        self.assertIn('href="/max/miniapp/max-visible"', response.text)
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

    def test_max_contacts_and_calls_work_with_only_the_embedded_session_cookie(self):
        self._create_max_heroes()
        self.app.config.update(TRY_CALLS_NUMBER=1, MAX_BOT_TOKEN="test-token")
        base = "https://example.test"
        with self.app.app_context():
            user = db.session.get(AppUser, 7)
            user.max_user_id = 101
            db.session.commit()
        self.assertEqual(self.client.get("/auth/max-miniapp/session", base_url=base).status_code, 401)

        payload = {"auth_date": str(int(time.time())), "user": json.dumps({"id": 101})}
        secret = hmac.new(b"WebAppData", b"test-token", hashlib.sha256).digest()
        signed = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
        payload["hash"] = hmac.new(secret, signed.encode(), hashlib.sha256).hexdigest()
        authenticated = self.client.post("/auth/max-miniapp", base_url=base, json={"init_data": urlencode(payload)})
        self.assertEqual(authenticated.status_code, 200)
        cookie = next(value for value in authenticated.headers.getlist("Set-Cookie") if value.startswith(MAX_SESSION_COOKIE))
        for attribute in ("Secure", "HttpOnly", "SameSite=None", "Partitioned"):
            self.assertIn(attribute, cookie)

        self.client.delete_cookie(self.app.config["SESSION_COOKIE_NAME"], domain="example.test")
        self.assertEqual(self.client.get("/auth/max-miniapp/session", base_url=base).status_code, 200)
        self.assertIn("MAX Visible Hero", self.client.get("/max/miniapp", base_url=base).text)
        self.assertEqual(self.client.get("/max/miniapp/max-visible", base_url=base).status_code, 200)
        self.assertEqual(self.client.get("/account", base_url=base).status_code, 302)
        data = {"character_slug": "max-visible", "started_from": "max-miniapp"}
        self.assertEqual(self.client.post(
            "/api/call-sessions/start", base_url=base, json=data, headers={"Origin": "https://other.test"},
        ).status_code, 401)
        self.assertEqual(self.client.post(
            "/api/call-sessions/start", base_url=base, json=data, headers={"Origin": base},
        ).status_code, 200)

        with self.app.app_context():
            db.session.get(AppUser, 7).max_link_uuid = "new-link-key"
            db.session.commit()
        self.assertEqual(self.client.get("/auth/max-miniapp/session", base_url=base).status_code, 401)

    def test_max_call_availability_tracks_other_calls_on_the_same_provider(self):
        self._create_max_heroes()
        self.app.config.update(
            TRY_CALLS_NUMBER=1, YANDEX_MAX_CONCURRENT_CALLS=1,
            YANDEX_API_KEY="test-key", YANDEX_FOLDER_ID="test-folder",
        )
        path = "/api/max/miniapp/max-visible/availability"
        self.assertEqual(self.client.get(path).status_code, 401)
        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        with self.app.app_context():
            hero = Hero.query.filter_by(slug="max-visible").one()
            hero.description = "Описание персонажа"
            hero.realtime_settings_json = {"show_in_max": True, "provider": "yandex"}
            db.session.commit()
        html = self.client.get("/max/miniapp/max-visible").text
        self.assertIn(f'data-call-availability-url="{path}"', html)
        self.assertLess(html.index("Описание персонажа</p>"), html.index('id="connection-state"'))
        self.assertIn('id="max-mic-settings"', html)
        sdk_url = "https://st.max.ru/js/max-web-app.js"
        self.assertLess(html.index(sdk_url), html.index("/static/call.js"))
        self.assertIn(sdk_url, self.client.get("/max/miniapp").text)
        self.assertNotIn(sdk_url, self.client.get("/miniapp/max-visible").text)
        self.assertEqual(self.client.get(path).headers["Cache-Control"], "no-store")
        self.assertEqual(self.client.get(path).json, {"state": "ready"})
        self.assertEqual(self.client.get("/api/max/miniapp/max-hidden/availability").status_code, 404)

        with self.app.app_context():
            now = datetime.utcnow()
            db.session.add_all([
                CallSession(character_slug="other", status="active", meta_json={"provider": "elevenlabs"}),
                CallSession(character_slug="other", status="active", started_at=now - timedelta(minutes=5),
                            meta_json={"provider": "yandex"}),
            ])
            db.session.commit()
        self.assertEqual(self.client.get(path).json, {"state": "ready"})
        with self.app.app_context():
            call = CallSession(character_slug="other", status="active", meta_json={"provider": "yandex"})
            db.session.add(call)
            db.session.commit()
            call_id = call.id
        self.assertEqual(self.client.get(path).json, {"state": "busy"})
        with self.app.app_context():
            db.session.get(CallSession, call_id).mark_finished()
            db.session.commit()
        self.assertEqual(self.client.get(path).json, {"state": "ready"})

    def test_max_call_availability_reflects_elevenlabs_queue_until_admitted(self):
        self._create_max_heroes()
        self.app.config.update(
            TRY_CALLS_NUMBER=1, REALTIME_API_PROVIDER="elevenlabs",
            ELEVEN_LABS_API_KEY="test-key", ELEVENLABS_AGENT_ID="test-agent",
        )
        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        with self.app.app_context():
            call = CallSession(
                app_user_id=7, character_slug="max-visible", status="active",
                meta_json={"provider": "elevenlabs", "queue_aware": True},
            )
            db.session.add(call)
            db.session.commit()
            call_id = call.id
        path = "/api/max/miniapp/max-visible/availability"
        self.assertEqual(self.client.post(f"/api/call-sessions/{call_id}/queued").status_code, 200)
        self.assertEqual(self.client.get(path).json, {"state": "busy"})
        self.assertEqual(self.client.post(f"/api/call-sessions/{call_id}/connected").status_code, 200)
        self.assertEqual(self.client.get(path).json, {"state": "ready"})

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

    def test_account_unlinks_each_channel_and_revokes_its_old_link(self):
        with self.app.app_context():
            user = db.session.get(AppUser, 7)
            user.telegram_user_id, user.telegram_username, user.max_user_id = 101, "telegram_name", 201
            db.session.commit()
            stable_uuid = user.user_uuid
            old_link = build_link_payload(user, "telegram")
        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        account = self.client.get("/account")
        self.assertIn('aria-label="Отвязать Telegram"', account.text)
        self.assertIn('aria-label="Отвязать MAX"', account.text)
        with self.client.session_transaction() as state:
            csrf = state["account_channel_csrf"]

        telegram_url = "/account/channels/telegram/unlink"
        self.assertEqual(self.client.post(telegram_url).status_code, 400)
        self.assertEqual(self.client.get(telegram_url).status_code, 405)
        response = self.client.post(telegram_url, data={"csrf_token": csrf}, follow_redirects=True)
        self.assertEqual(response.history[0].status_code, 303)
        self.assertNotIn('aria-label="Отвязать Telegram"', response.text)
        self.assertIn('aria-label="Отвязать MAX"', response.text)
        with self.app.app_context():
            user = db.session.get(AppUser, 7)
            self.assertIsNone(user.telegram_user_id)
            self.assertIsNone(user.telegram_username)
            self.assertEqual(user.max_user_id, 201)
            self.assertEqual(user.user_uuid, stable_uuid)
            self.assertEqual(build_link_payload(user, "max"), old_link)
            telegram_link = build_link_payload(user, "telegram")
            self.assertNotEqual(telegram_link, old_link)
            self.assertIsNone(link_telegram_account(payload=old_link, telegram_user_id=101, telegram_username="telegram_name"))
            self.assertIsNotNone(link_telegram_account(payload=telegram_link, telegram_user_id=101, telegram_username="telegram_name"))
            telegram_link_after_use = build_link_payload(db.session.get(AppUser, 7), "telegram")
            self.assertNotEqual(telegram_link_after_use, telegram_link)

        response = self.client.post("/account/channels/max/unlink", data={"csrf_token": csrf}, follow_redirects=True)
        self.assertIn('aria-label="Отвязать Telegram"', response.text)
        self.assertNotIn('aria-label="Отвязать MAX"', response.text)
        with self.app.app_context():
            user = db.session.get(AppUser, 7)
            self.assertIsNone(user.max_user_id)
            self.assertEqual(user.telegram_user_id, 101)
            self.assertEqual(build_link_payload(user, "telegram"), telegram_link_after_use)
            max_link = build_link_payload(user, "max")
            self.assertIsNone(link_max_account(payload=old_link, max_user_id=201))
            self.assertIsNotNone(link_max_account(payload=max_link, max_user_id=201))

    def test_account_unlink_requires_verified_session(self):
        path = "/account/channels/telegram/unlink"
        self.assertTrue(self.client.post(path).location.startswith("/login"))
        with self.client.session_transaction() as state:
            state["app_user_id"] = 7
        with self.app.app_context():
            user = db.session.get(AppUser, 7)
            user.telegram_user_id = 101
            user.email_verified = False
            db.session.commit()
        self.assertIn("verify", self.client.post(path).location)
        with self.app.app_context():
            self.assertEqual(db.session.get(AppUser, 7).telegram_user_id, 101)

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
