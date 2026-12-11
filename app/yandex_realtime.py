"""Translate Yandex Realtime events to the browser's streaming call protocol."""

import json
from contextlib import suppress
from socket import SHUT_RDWR
from time import monotonic
from urllib.parse import urlencode

from flask import current_app
from simple_websocket import ConnectionClosed
from websocket import create_connection

from .call_failures import BUSY_CLOSE, BUSY_CODE, ProviderBusy, is_quota_error
from .characters import build_runtime_instructions
from .elevenlabs_relay import claim_browser_call, fail_claimed_call, forward_audio, relay_slots
from .extensions import db
from .yandex_voices import DEFAULT_VOICE, VOICES

INPUT_RATE = 16000
OUTPUT_RATE = 24000
MODEL = "speech-realtime-max-tts-live/latest"


def session_update(character):
    settings = character.get("realtime_settings") or {}
    voice = settings.get("yandex_voice", DEFAULT_VOICE)
    roles = VOICES[voice][1]
    role = settings.get("yandex_role")
    instructions = build_runtime_instructions(character, end_call_mode="marker")
    instructions += "\n\nНачни разговор первым. " + (character.get("greeting_prompt") or "Коротко поздоровайся по-русски.")
    output = {"format": {"type": "audio/pcm", "rate": OUTPUT_RATE}, "voice": voice}
    if role in roles:
        output["role"] = role
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": INPUT_RATE},
                    "languages": ["ru-RU"],
                    "turn_detection": {"type": "server_vad", "threshold": 0.5, "silence_duration_ms": 400},
                },
                "output": output,
            },
        },
    }


def translate_input(raw):
    event = json.loads(raw)
    chunk = event.get("user_audio_chunk") if isinstance(event, dict) else None
    if isinstance(chunk, str) and chunk:
        return json.dumps({"type": "input_audio_buffer.append", "audio": chunk})


class BrowserEvents:
    def __init__(self):
        self.response_id = None

    def translate(self, raw):
        event = json.loads(raw)
        kind = event.get("type")
        if kind == "response.created":
            self.response_id = event.get("response", {}).get("id")
        elif kind == "input_audio_buffer.speech_started":
            self.response_id = None
            return json.dumps({"type": "interruption"})
        elif kind == "response.output_audio.delta" and self.response_id and event.get("response_id") == self.response_id:
            return json.dumps({"type": "audio", "audio_event": {"audio_base_64": event["delta"]}})
        elif kind == "conversation.item.input_audio_transcription.completed" and event.get("transcript"):
            return json.dumps({"type": "user_transcript", "user_transcription_event": {"user_transcript": event["transcript"]}})
        elif kind == "response.output_audio_transcript.done" and event.get("transcript"):
            return json.dumps({"type": "agent_response", "agent_response_event": {"agent_response": event["transcript"]}})
        elif kind == "error":
            if is_quota_error(event):
                raise ProviderBusy
            return json.dumps({"type": "error", "message": "Яндекс не смог обработать голосовой запрос."})


def serve(browser, call_id):
    acquired = False
    claimed = False
    upstream = None
    try:
        try:
            character = claim_browser_call(call_id, "yandex")
        finally:
            db.session.remove()
        if not character:
            browser.close(reason=1008)
            return
        claimed = True
        acquired = relay_slots.acquire(blocking=False)
        if not acquired:
            raise ProviderBusy
        key = current_app.config["YANDEX_API_KEY"]
        folder = current_app.config["YANDEX_FOLDER_ID"]
        query = urlencode({"model": f"gpt://{folder}/{MODEL}"})
        upstream = create_connection(
            f"wss://ai.api.cloud.yandex.net/v1/realtime/openai?{query}",
            header={"Authorization": f"Api-Key {key}"},
            timeout=5,
            redirect_limit=0,
        )
        if upstream.getstatus() != 101:
            raise ValueError("Yandex did not upgrade the connection")
        upstream.send(json.dumps(session_update(character), ensure_ascii=False))
        deadline = monotonic() + 5
        while monotonic() < deadline:
            upstream.settimeout(max(0.1, deadline - monotonic()))
            event = json.loads(upstream.recv())
            if event.get("type") == "session.updated":
                break
            if event.get("type") == "error":
                if is_quota_error(event):
                    raise ProviderBusy
                raise ValueError("Yandex rejected the session settings")
        else:
            raise TimeoutError("Yandex session setup timed out")

        browser.send(json.dumps({
            "type": "conversation_initiation_metadata",
            "conversation_initiation_metadata_event": {
                "user_input_audio_format": f"pcm_{INPUT_RATE}",
                "agent_output_audio_format": f"pcm_{OUTPUT_RATE}",
            },
        }))
        upstream.send(json.dumps({"type": "response.create"}))
        upstream.settimeout(30)
        forward_audio(
            browser, upstream,
            to_provider=translate_input,
            to_browser=BrowserEvents().translate,
            on_unconnected_close=lambda reason: fail_claimed_call(call_id, reason),
        )
    except Exception as error:
        current_app.logger.warning("Yandex voice connection failed (%s)", type(error).__name__)
        busy = is_quota_error(error)
        if claimed:
            fail_claimed_call(call_id, BUSY_CODE if busy else "setup_failed")
        with suppress(ConnectionClosed, OSError):
            browser.close(reason=BUSY_CLOSE if busy else 1011)
    finally:
        try:
            if upstream:
                upstream.shutdown()
        finally:
            with suppress(OSError):
                browser.sock.shutdown(SHUT_RDWR)
            if acquired:
                relay_slots.release()
