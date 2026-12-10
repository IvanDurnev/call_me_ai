import json
import unittest

from app.yandex_realtime import BrowserEvents, session_update, translate_input


class YandexRealtimeTests(unittest.TestCase):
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
