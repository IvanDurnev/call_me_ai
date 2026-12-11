from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from flask import Flask

from app.extensions import db
from app.max_bot import create_max_bot, max_bp
from app.models import AdminUser, AppUser, Hero, MaxBotSettings, MaxBotTurn, TelegramBotSettings, TelegramBotTurn
from app.routes import main_bp
from app.services.max_bot_media import MediaUnavailable, _download, prepare_user_message
from app.telegram_bot import handle_telegram_message


class MaxBotChatTests(unittest.TestCase):
    def setUp(self):
        project = Path(__file__).resolve().parents[1]
        self.app = Flask(__name__, template_folder=str(project / "templates"))
        self.app.config.update(
            TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://",
            OPENAI_API_KEY="test", OPENAI_CHAT_MODEL="gpt-4o-mini",
            MAX_BOT_TOKEN="test", MAX_BOT_MODE="webhook", MAX_WEBHOOK_SECRET="secret",
        )
        db.init_app(self.app)
        self.app.register_blueprint(main_bp)
        self.app.register_blueprint(max_bp, url_prefix="/max")
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                AdminUser(id=1, username="admin", password_hash="unused"),
                Hero(id=11, slug="first", name="Первый"),
                Hero(id=12, slug="second", name="Второй"),
                Hero(id=13, slug="inactive", name="Скрытый", is_active=False),
                AppUser(name="Первый", email="max7@example.test", phone="", max_user_id=7, telegram_user_id=7),
                AppUser(name="Второй", email="max8@example.test", phone="", max_user_id=8),
            ])
            db.session.commit()

    def _select_hero(self, hero_id=11, model="gpt-4.1-mini"):
        with self.app.app_context():
            settings = db.session.get(MaxBotSettings, 1)
            if settings:
                settings.hero_id, settings.model = hero_id, model
            else:
                db.session.add(MaxBotSettings(id=1, hero_id=hero_id, model=model))
            db.session.commit()

    @staticmethod
    def _message(mid, text=None, sender=7, chat_type="dialog", attachments=None):
        return {
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": sender, "is_bot": False},
                "recipient": {"chat_id": 100 + sender, "user_id": 501, "chat_type": chat_type},
                "body": {"mid": mid, "text": text, "attachments": attachments or []},
            },
        }

    def test_admin_can_save_one_responder_and_a_model(self):
        path = "/admin/chat-bots"
        self.assertEqual(self.client.get(path).status_code, 302)
        with self.client.session_transaction() as state:
            state["admin_user_id"] = 1
        response = self.client.get(path)
        self.assertIn("Отвечает в чат-бот", response.text)
        self.assertIn('<h2 id="bot-heading-telegram">Telegram</h2>', response.text)
        self.assertEqual(response.text.count("data-bot-model"), 2)
        self.assertNotIn("Скрытый", response.text)
        self.assertEqual(self.client.post(path, data={"hero_id": "11"}).status_code, 400)
        with self.client.session_transaction() as state:
            csrf = state["admin_chat_bots_csrf"]
        for value in ("11", "12"):
            result = self.client.post(path, data={"csrf_token": csrf, "hero_id": value, "model": "gpt-4.1-mini"})
            self.assertEqual(result.status_code, 302)
        response = self.client.post(path, data={"csrf_token": csrf, "hero_id": "13"})
        self.assertEqual(response.status_code, 400)
        telegram = self.client.post(path, data={
            "csrf_token": csrf, "platform": "telegram", "hero_id": "11", "model": "gpt-4o-mini",
        })
        self.assertEqual(telegram.status_code, 302)
        self.assertIn("saved=telegram", telegram.location)
        with self.app.app_context():
            settings = MaxBotSettings.query.one()
            self.assertEqual((settings.hero_id, settings.model), (12, "gpt-4.1-mini"))
            telegram_settings = TelegramBotSettings.query.one()
            self.assertEqual((telegram_settings.hero_id, telegram_settings.model), (11, "gpt-4o-mini"))

    @patch("app.routes._generate_text_chat_reply", return_value="Ответ")
    def test_telegram_uses_its_own_model_and_retains_only_its_own_context(self, generate):
        reply_text = AsyncMock()
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"flask_app": self.app}))

        def telegram_message(message_id, text):
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=7, is_bot=False),
                effective_message=SimpleNamespace(
                    chat_id=7, message_id=message_id, text=text, caption=None, reply_text=reply_text,
                ),
            )
            asyncio.run(handle_telegram_message(update, context))

        telegram_message(1, "Автоответы выключены")
        generate.assert_not_called()
        self._select_hero()
        with self.app.app_context():
            db.session.add(TelegramBotSettings(id=1, hero_id=11, model="gpt-4o-mini"))
            db.session.commit()
        with patch("app.max_bot.MaxHeaderClient", return_value=Mock()):
            create_max_bot(self.app).handle_update(self._message("max-1", "Контекст MAX"))
        telegram_message(2, "Контекст Telegram")
        self.assertEqual(generate.call_args.kwargs["normalized_messages"], [{"role": "user", "content": "Контекст Telegram"}])
        self.assertEqual(generate.call_args.kwargs["model"], "gpt-4o-mini")
        telegram_message(3, "Помнишь?")
        telegram_message(3, "Помнишь?")
        self.assertEqual(reply_text.await_count, 2)
        self.assertEqual(
            [message["content"] for message in generate.call_args.kwargs["normalized_messages"]],
            ["Контекст Telegram", "Ответ", "Помнишь?"],
        )
        with self.app.app_context():
            self.assertEqual(MaxBotTurn.query.count(), 1)
            self.assertEqual(TelegramBotTurn.query.count(), 2)

    @patch("app.routes._generate_text_chat_reply", return_value="Помню.")
    def test_context_survives_bot_restart_and_is_isolated_by_dialog_and_hero(self, generate):
        self._select_hero()
        with patch("app.max_bot.MaxHeaderClient", return_value=Mock()) as client:
            bot = create_max_bot(self.app)
            bot.handle_update(self._message("first", "Меня зовут Анна."))
            bot = create_max_bot(self.app)
            bot.handle_update(self._message("second", "Как меня зовут?"))
            messages = generate.call_args.kwargs["normalized_messages"]
            self.assertEqual([m["content"] for m in messages], ["Меня зовут Анна.", "Помню.", "Как меня зовут?"])
            self.assertEqual(generate.call_args.kwargs["model"], "gpt-4.1-mini")
            bot.handle_update(self._message("second", "Как меня зовут?"))
            self.assertEqual(client.return_value.send_message.call_count, 2)
            self.assertEqual(client.return_value.send_message.call_args.kwargs["chat_id"], 107)
            self.assertEqual(client.return_value.send_message.call_args.kwargs["body"]["link"]["mid"], "second")

            bot.handle_update(self._message("other-user", "Привет", sender=8))
            self.assertEqual(len(generate.call_args.kwargs["normalized_messages"]), 1)
            self._select_hero(hero_id=12)
            bot.handle_update(self._message("other-hero", "Привет"))
            self.assertEqual(len(generate.call_args.kwargs["normalized_messages"]), 1)
            self.assertEqual(generate.call_args.kwargs["character"]["slug"], "second")

    @patch("app.routes._generate_text_chat_reply", return_value="Вижу.")
    def test_commands_and_groups_keep_existing_behavior(self, generate):
        with patch("app.max_bot.MaxHeaderClient", return_value=Mock()) as client:
            bot = create_max_bot(self.app)
            bot.handle_update(self._message("disabled", "Привет"))
            bot.handle_update(self._message("start", "/start", sender=9))
            self._select_hero()
            bot.handle_update(self._message("group", "Привет", chat_type="chat"))
            self.assertEqual(client.return_value.send_message.call_count, 1)
            prompt = client.return_value.send_message.call_args.kwargs["body"]
            self.assertEqual(prompt["attachments"][0]["payload"]["buttons"][0][0]["type"], "open_app")
            generate.assert_not_called()
        self.assertEqual(self.client.post("/max/webhook", json=self._message("forged", "Привет")).status_code, 403)
        self.app.config["MAX_BOT_MODE"] = "polling"
        self.assertEqual(self.client.post("/max/webhook").status_code, 204)

    @patch("app.routes._generate_text_chat_reply", return_value="**Готовый ответ**")
    def test_repeated_delivery_can_send_a_saved_reply_after_a_send_failure(self, generate):
        self._select_hero()
        api = Mock()
        api.send_message.side_effect = [OSError(), None]
        with patch("app.max_bot.MaxHeaderClient", return_value=api):
            bot = create_max_bot(self.app)
            message = self._message("retry", "Привет")
            bot.handle_update(message)
            bot.handle_update(message)
            bot.handle_update(message)
        generate.assert_called_once()
        self.assertEqual(api.send_message.call_count, 2)
        for call in api.send_message.call_args_list:
            body = call.kwargs["body"]
            self.assertEqual(body["format"], "markdown")
            self.assertEqual(body["text"], "**Готовый ответ**")
        with self.app.app_context():
            self.assertIsNotNone(MaxBotTurn.query.one().sent_at)

    @patch("app.services.max_bot_media.build_openai_client")
    @patch("app.services.max_bot_media._download")
    def test_media_preparation_reads_supported_attachments(self, download, openai_client):
        download.side_effect = [b"OggS-audio", b"\xff\xd8\xffimage", b"%PDF-1.6"]
        client = openai_client.return_value.with_options.return_value.__enter__.return_value
        client.audio.transcriptions.create.return_value = SimpleNamespace(text="Это мой питомец.")
        client.responses.create.side_effect = [SimpleNamespace(output_text="Рыжий кот."), SimpleNamespace(output_text="Список покупок.")]
        url = {"url": "https://cdn.oneme.ru/media"}
        attachments = [
            {"type": "audio", "payload": url},
            {"type": "image", "payload": url},
            {"type": "file", "filename": "list.pdf", "payload": url},
            {"type": "location", "latitude": 55.75, "longitude": 37.61},
        ]
        with self.app.app_context():
            text = prepare_user_message("Посмотри.", attachments, Mock())
            contact = prepare_user_message("", [{"type": "contact", "payload": {"vcf_info": "FN:Анна\nTEL:123"}}], Mock())
        self.assertIn("мой питомец", text)
        self.assertIn("Рыжий кот", text)
        self.assertIn("Список покупок", text)
        self.assertIn("55.750000", text)
        self.assertIn("Анна · 123", contact)
        image, document = [
            call.kwargs["input"][0]["content"][1] for call in client.responses.create.call_args_list
        ]
        self.assertEqual(image["type"], "input_image")
        self.assertEqual(document["filename"], "list.pdf")

    @patch("app.services.max_bot_media.build_openai_client")
    @patch("app.services.max_bot_media._video_content")
    @patch("app.services.max_bot_media._download")
    def test_video_uses_max_mp4_url_and_describes_frames(self, download, video_content, openai_client):
        api = Mock()
        api.get_video_attachment_details.return_value = {"urls": {"mp4_360": "https://max.ru/video.mp4"}}
        video_content.return_value = ([{"type": "input_image", "image_url": "data:image/jpeg;base64,AA=="}], b"")
        client = openai_client.return_value.with_options.return_value.__enter__.return_value
        client.responses.create.return_value = SimpleNamespace(output_text="Кошка играет.")
        with self.app.app_context():
            text = prepare_user_message("", [{"type": "video", "payload": {"token": "test-token"}}], api)
        download.assert_called_once_with("https://max.ru/video.mp4")
        self.assertIn("Кошка играет.", text)
        with self.assertRaises(MediaUnavailable):
            _download("http://max.ru/private")
        with self.assertRaises(MediaUnavailable):
            _download("https://max.ru.example.com/media")

    @patch("app.routes._generate_text_chat_reply", return_value="Ответ")
    def test_context_is_bounded_and_only_successful_replies_are_saved(self, generate):
        self._select_hero()
        with patch("app.max_bot.MaxHeaderClient", return_value=Mock()):
            bot = create_max_bot(self.app)
            for idx in range(22):
                bot.handle_update(self._message(f"id-{idx}", f"Сообщение {idx}"))
        with self.app.app_context():
            self.assertEqual(MaxBotTurn.query.count(), 22)
            stored = MaxBotTurn.query.filter(MaxBotTurn.user_text.is_not(None)).count()
            self.assertEqual(stored, 20)
        history = generate.call_args.kwargs["normalized_messages"]
        self.assertEqual(len(history), 41)
        self.assertEqual(history[0]["content"], "Сообщение 1")
