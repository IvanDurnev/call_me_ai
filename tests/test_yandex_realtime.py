import json
import unittest
from unittest.mock import Mock, patch
from flask import Flask

from app.call_failures import ProviderBusy
from app.yandex_realtime import BrowserEvents, serve, session_update, translate_input


class YandexRealtimeTests(unittest.TestCase):
    def test_yandex_quota_error_during_setup_closes_and_finalizes(self):
        app = Flask(__name__)
        app.config.update(YANDEX_API_KEY="test", YANDEX_FOLDER_ID="test")
        browser, yandex = Mock(), Mock()
        yandex.getstatus.return_value = 101
        yandex.recv.return_value = '{"type":"error","error":{"code":"RESOURCE_EXHAUSTED"}}'
        with (
            app.app_context(),
            patch("app.yandex_realtime.claim_browser_call", return_value={"name": "Дед Мороз"}),
            patch("app.yandex_realtime.db.session.remove"),
            patch("app.yandex_realtime.create_connection", return_value=yandex),
            patch("app.yandex_realtime.fail_claimed_call") as fail,
        ):
            serve(browser, 12)
        browser.close.assert_called_once_with(reason=1013)
        fail.assert_called_once_with(12, "provider_busy")
        yandex.shutdown.assert_called_once()

    def test_yandex_quota_error_after_handshake_is_not_a_generic_error(self):
        with self.assertRaises(ProviderBusy):
            BrowserEvents().translate('{"type":"error","error":{"code":"rate_limit_exceeded"}}')

    def test_session_preserves_character_and_corporate_instructions(self):
        session = session_update({
            "name": "Дед Мороз",
            "system_prompt": "Говори коротко.",
            "corporate_call_instructions": "Спроси про подарки.",
            "greeting_prompt": "Пожелай доброго вечера.",
            "realtime_settings": {"yandex_voice": "denis", "yandex_role": "casual"},
        })["session"]
        self.assertIn("Спроси про подарки.", session["instructions"])
        self.assertIn("Пожелай доброго вечера.", session["instructions"])
        self.assertEqual(session["audio"]["output"]["voice"], "denis")
        self.assertEqual(session["audio"]["output"]["role"], "casual")

    def test_adapter_restricts_client_messages_and_drops_interrupted_audio(self):
        self.assertIsNone(translate_input('{"type":"session.update","session":{}}'))
        self.assertEqual(json.loads(translate_input('{"user_audio_chunk":"AAAA"}')), {
            "type": "input_audio_buffer.append", "audio": "AAAA",
        })
        adapter = BrowserEvents()
        adapter.translate('{"type":"response.created","response":{"id":"greeting"}}')
        delta = '{"type":"response.output_audio.delta","response_id":"greeting","delta":"AAAA"}'
        self.assertEqual(json.loads(adapter.translate(delta))["audio_event"]["audio_base_64"], "AAAA")
        self.assertEqual(json.loads(adapter.translate('{"type":"input_audio_buffer.speech_started"}'))["type"], "interruption")
        self.assertIsNone(adapter.translate(delta))
        transcript = adapter.translate('{"type":"response.output_audio_transcript.done","transcript":"Привет"}')
        self.assertEqual(json.loads(transcript)["agent_response_event"]["agent_response"], "Привет")
