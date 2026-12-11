from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from flask import Flask

from app.account_linking import link_max_account, link_telegram_account
from app.extensions import db
from app.max_bot import create_max_bot
from app.models import AppUser, EmailCode
from app.routes import main_bp
from app.telegram_bot import command_start, prompt_account_connection


class MessengerConnectionTests(unittest.TestCase):
    def setUp(self):
        project = Path(__file__).resolve().parents[1]
        self.app = Flask(__name__, template_folder=str(project / "templates"))
        self.app.config.update(
            TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://",
            PUBLIC_BASE_URL="https://example.test", MAX_BOT_LINK="https://max.ru/example_bot",
            TG_BOT_LINK="https://t.me/example_bot", MAX_BOT_TOKEN="max-token", TG_BOT_TOKEN="telegram-token",
            EMAIL_VERIFICATION_RESEND_INTERVAL_SECONDS=60, EMAIL_VERIFICATION_CODE_TTL_MINUTES=10,
        )
        db.init_app(self.app)
        self.app.register_blueprint(main_bp)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            db.session.add(AppUser(id=1, name="Test", email="test@example.test", phone="", email_verified=True))
            db.session.commit()

    @staticmethod
    def signed_init_data(channel, sender=7, age=0):
        fields = {
            "user": json.dumps({"id": sender, "username": "bot_user"}),
            "auth_date": str(int(time.time()) - age),
        }
        data = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", f"{channel}-token".encode(), hashlib.sha256).digest()
        return urlencode({**fields, "hash": hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()})

    def test_account_buttons_open_each_bot_with_a_one_time_payload(self):
        with self.client.session_transaction() as state:
            state["app_user_id"] = 1
        account = self.client.get("/account")
        for channel, label in [("telegram", "Telegram"), ("max", "MAX")]:
            self.assertIn(f'aria-label="Привязать {label}"', account.text)
            self.assertIn(f'/account/channels/{channel}/link', account.text)
        with self.client.session_transaction() as state:
            csrf = state["account_channel_csrf"]
        for channel, host, link in [
            ("telegram", "t.me", lambda payload, sender: link_telegram_account(
                payload=payload, telegram_user_id=sender, telegram_username="bot_user")),
            ("max", "max.ru", lambda payload, sender: link_max_account(payload=payload, max_user_id=sender)),
        ]:
            response = self.client.post(f"/account/channels/{channel}/link", data={"csrf_token": csrf})
            self.assertEqual(response.status_code, 303)
            url = urlsplit(response.location)
            self.assertEqual(url.hostname, host)
            payload = parse_qs(url.query)["start"][0]
            with self.app.app_context():
                self.assertIsNotNone(link(payload, 7))
                self.assertIsNone(link(payload, 8))

    @patch("app.routes._send_messenger_notice", return_value=True)
    @patch("app.services.email_auth.send_email_code")
    def test_five_digit_code_is_signed_scoped_to_sender_and_consumed(self, send_email, notify):
        for channel in ("telegram", "max"):
            path = f"/api/connect-account/{channel}"
            email = "test@example.test"
            request_data = {"action": "send", "email": email, "init_data": self.signed_init_data(channel)}
            self.assertEqual(self.client.post(path, json={**request_data, "init_data": "user=7"}).status_code, 401)
            stale = self.signed_init_data(channel, age=3601)
            self.assertEqual(self.client.post(path, json={**request_data, "init_data": stale}).status_code, 401)
            self.assertEqual(self.client.post(path, json=request_data).status_code, 200)
            code = send_email.call_args.kwargs["code"]
            self.assertRegex(code, r"^[0-9]{5}$")
            verify = {**request_data, "action": "verify", "code": code}
            stranger = self.signed_init_data(channel, sender=8)
            self.assertEqual(self.client.post(path, json={**verify, "init_data": stranger}).status_code, 400)
            response = self.client.post(path, json=verify)
            self.assertEqual(response.json, {"ok": True, "notified": True})
            notify.assert_called_with(channel, 7, linked=True)
            self.assertEqual(self.client.post(path, json=verify).status_code, 400)
            with self.app.app_context():
                user = db.session.get(AppUser, 1)
                self.assertEqual(getattr(user, f"{channel}_user_id"), 7)
                entry = EmailCode.query.order_by(EmailCode.id.desc()).first()
                self.assertEqual(entry.failed_attempts, 0)

    @patch("app.routes._send_messenger_notice", return_value=True)
    @patch("app.services.email_auth.send_email_code")
    def test_new_email_creates_and_links_an_account_only_after_code_and_consent(self, send_email, notify):
        for channel in ("telegram", "max"):
            email = f"new-{channel}@example.test"
            path = f"/api/connect-account/{channel}"
            data = {"email": email, "init_data": self.signed_init_data(channel)}
            sent = self.client.post(path, json={**data, "action": "send"})
            self.assertEqual(sent.json, {"ok": True, "registration_required": True})
            code = send_email.call_args.kwargs["code"]
            self.assertRegex(code, r"^[0-9]{5}$")
            self.assertEqual(send_email.call_args.kwargs["email"], email)
            verify = {**data, "action": "verify", "code": code}
            with self.app.app_context():
                self.assertIsNone(AppUser.query.filter_by(email=email).first())
                self.assertIsNone(EmailCode.query.filter_by(email=email).one().app_user_id)

            wrong_code = f"{(int(code) + 1) % 100000:05d}"
            self.assertEqual(self.client.post(path, json={**verify, "code": wrong_code, "consent_to_personal_data": True}).status_code, 400)
            without_consent = self.client.post(path, json=verify)
            self.assertEqual(without_consent.status_code, 400)
            self.assertTrue(without_consent.json["registration_required"])
            with self.app.app_context():
                self.assertIsNone(AppUser.query.filter_by(email=email).first())
                self.assertIsNone(EmailCode.query.filter_by(email=email).one().consumed_at)

            confirmed = self.client.post(path, json={**verify, "consent_to_personal_data": True})
            self.assertEqual(confirmed.json, {"ok": True, "notified": True})
            notify.assert_called_with(channel, 7, linked=True)
            self.assertEqual(self.client.post(path, json={**verify, "consent_to_personal_data": True}).status_code, 400)
            with self.app.app_context():
                user = AppUser.query.filter_by(email=email).one()
                self.assertTrue(user.email_verified)
                self.assertTrue(user.consent_to_personal_data)
                self.assertEqual(getattr(user, f"{channel}_user_id"), 7)
                self.assertEqual(EmailCode.query.filter_by(email=email).one().app_user_id, user.id)

    @patch("app.routes._send_messenger_notice")
    @patch("app.services.email_auth.send_email_code")
    def test_existing_messenger_link_does_not_leave_an_extra_account(self, send_email, notify):
        with self.app.app_context():
            db.session.get(AppUser, 1).max_user_id = 7
            db.session.commit()
        email = "other@example.test"
        data = {"email": email, "init_data": self.signed_init_data("max")}
        path = "/api/connect-account/max"
        self.assertEqual(self.client.post(path, json={**data, "action": "send"}).status_code, 200)
        code = send_email.call_args.kwargs["code"]
        response = self.client.post(path, json={
            **data, "action": "verify", "code": code, "consent_to_personal_data": True,
        })
        self.assertEqual(response.status_code, 409)
        with self.app.app_context():
            self.assertIsNone(AppUser.query.filter_by(email=email).first())
            self.assertIsNone(EmailCode.query.filter_by(email=email).one().consumed_at)
            self.assertEqual(db.session.get(AppUser, 1).max_user_id, 7)
        notify.assert_not_called()

    def test_unlinked_bots_offer_the_email_miniapp(self):
        context = SimpleNamespace(args=[], application=SimpleNamespace(bot_data={"flask_app": self.app}))
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=77, username="new", is_bot=False),
            effective_chat=SimpleNamespace(type="private"),
            effective_message=message,
        )
        for handler in (command_start, prompt_account_connection):
            asyncio.run(handler(update, context))
            keyboard = message.reply_text.call_args.kwargs["reply_markup"]
            button = keyboard.inline_keyboard[0][0]
            self.assertEqual(button.text, "Подключиться к аккаунту")
            self.assertEqual(button.web_app.url, "https://example.test/connect-account/telegram")
        with patch("app.max_bot.MaxHeaderClient", return_value=Mock()) as api:
            bot = create_max_bot(self.app)
            for text in ("Привет", "/start"):
                bot.handle_update({
                    "update_type": "message_created",
                    "message": {"sender": {"user_id": 88}, "recipient": {"chat_type": "dialog", "chat_id": 90},
                                "body": {"mid": "test", "text": text}},
                })
                body = api.return_value.send_message.call_args.kwargs["body"]
                button = body["attachments"][0]["payload"]["buttons"][0][0]
                self.assertEqual(button, {"type": "open_app", "text": "Подключиться к аккаунту",
                                          "payload": "connect_account", "web_app": "example_bot"})
            self.assertEqual(api.return_value.send_message.call_count, 2)

    @patch("app.routes._send_messenger_notice")
    def test_unlinked_max_start_offers_the_form_without_a_duplicate_bot_message(self, notify):
        init_data = self.signed_init_data("max")
        for signed_in in (False, True):
            if signed_in:
                with self.client.session_transaction() as state:
                    state["app_user_id"] = 1
            picker = self.client.get("/max/miniapp")
            self.assertIn('data-max-auth-url="/auth/max-miniapp"', picker.text)
            self.assertIn('data-max-connect-account-url="/connect-account/max"', picker.text)
            response = self.client.post("/auth/max-miniapp", json={"init_data": init_data, "connect_in_app": True})
            self.assertEqual(response.status_code, 404)
            self.assertTrue(response.json["connect_required"])
            self.assertFalse(response.json["close_app"])
        notify.assert_not_called()
        self.assertIn("Пятизначный код из письма", self.client.get("/connect-account/max").text)

    @patch("app.routes._send_messenger_notice")
    def test_telegram_main_app_offers_the_form_only_for_an_unlinked_account(self, notify):
        picker = self.client.get("/miniapp?source=telegram-miniapp")
        self.assertIn('data-telegram-connect-account-url="/connect-account/telegram"', picker.text)
        path = "/auth/telegram-miniapp"
        data = {"init_data": self.signed_init_data("telegram"), "connect_in_app": True}
        response = self.client.post(path, json=data)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.json["connect_required"])
        self.assertFalse(response.json["close_app"])
        notify.assert_not_called()
        self.assertIn("Пятизначный код из письма", self.client.get("/connect-account/telegram").text)
        with self.app.app_context():
            db.session.get(AppUser, 1).telegram_user_id = 7
            db.session.commit()
        self.assertTrue(self.client.post(path, json=data).json["ok"])
        notify.assert_not_called()

    def test_max_start_command_links_the_sender_and_confirms(self):
        with self.client.session_transaction() as state:
            state["app_user_id"] = 1
        self.client.get("/account")
        with self.client.session_transaction() as state:
            csrf = state["account_channel_csrf"]
        response = self.client.post("/account/channels/max/link", data={"csrf_token": csrf})
        token = parse_qs(urlsplit(response.location).query)["start"][0]
        with patch("app.max_bot.MaxHeaderClient", return_value=Mock()) as api:
            create_max_bot(self.app).handle_update({
                "update_type": "message_created",
                "message": {"sender": {"user_id": 88}, "recipient": {"chat_id": 90, "user_id": 99},
                            "body": {"mid": "test", "text": f"/start {token}"}},
            })
            self.assertIn("аккаунт подключен", api.return_value.send_message.call_args.kwargs["body"]["text"])
        with self.app.app_context():
            self.assertEqual(db.session.get(AppUser, 1).max_user_id, 88)
