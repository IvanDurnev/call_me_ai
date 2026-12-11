"""One server-side retry for an authenticated ElevenLabs call."""

import json
from contextlib import suppress
from datetime import datetime, timedelta
from socket import SHUT_RDWR
from threading import BoundedSemaphore, Event, Thread
from urllib.parse import urlsplit

from flask import current_app, request, session
from simple_websocket import ConnectionClosed
from websocket import ABNF, WebSocketException, create_connection

from .call_failures import BUSY_CLOSE, BUSY_CODE, ProviderBusy, is_quota_error, mark_unconnected_failed
from .extensions import db
from .models import CallSession
from .services.elevenlabs_audio import get_signed_url


# Leave capacity for ordinary HTTP requests and direct calls.
relay_slots = BoundedSemaphore(32)


def claim_browser_call(call_id, provider):
    from .characters import get_character
    from .corporate import corporate_access
    from .routes import _current_app_user, _hero_provider

    origin = urlsplit(request.headers.get("Origin", ""))
    if origin.scheme not in {"https", "http"} or origin.netloc != request.host:
        return None
    if not session.get("app_user_id"):
        return None
    user = _current_app_user()
    if not user:
        return None
    call = CallSession.query.filter_by(id=call_id, app_user_id=user.id).with_for_update().first()
    if not call or call.status != "active" or call.ended_at:
        return None
    meta = call.meta_json or {}
    if (meta.get("provider") != provider
            or meta.get("connected_at") or meta.get("relay_used")
            or call.started_at < datetime.utcnow() - timedelta(minutes=2)):
        return None
    character = get_character(call.character_slug, include_inactive=False)
    if not character or _hero_provider(character) != provider:
        return None
    if call.corporate_page_id and not corporate_access(user, call.corporate_page_id, call.character_slug):
        return None
    if provider == "elevenlabs" and not meta.get("relay_allowed"):
        return None
    call.meta_json = {**meta, "relay_used": True}
    db.session.commit()
    return {**character, "corporate_call_instructions": meta.get("corporate_call_instructions", "")}


def claim_retry(call_id):
    from .routes import _resolve_elevenlabs_agent_id

    character = claim_browser_call(call_id, "elevenlabs")
    return _resolve_elevenlabs_agent_id(character) if character else None


def fail_claimed_call(call_id, reason):
    try:
        call = CallSession.query.filter_by(id=call_id).with_for_update().first()
        if call:
            mark_unconnected_failed(call, reason)
            db.session.commit()
    finally:
        db.session.remove()


def forward_audio(browser, upstream, *, to_provider=None, to_browser=None, on_unconnected_close=None):
    stopped = Event()
    close_code = 1011
    admitted = False
    queued = False

    def send_to_browser():
        nonlocal close_code, admitted, queued
        try:
            while not stopped.is_set():
                opcode, data = upstream.recv_data()
                if opcode == ABNF.OPCODE_CLOSE:
                    code = int.from_bytes(data[:2], "big")
                    if code != 4300 and is_quota_error(data[2:].decode("utf-8", errors="replace")):
                        close_code = BUSY_CLOSE
                    elif code in {1000, 1001, 1008, 1011, 1012, 1013} or 3000 <= code <= 4999:
                        close_code = code
                    break
                if opcode == ABNF.OPCODE_TEXT:
                    message = data.decode("utf-8")
                    message = to_browser(message) if to_browser else message
                    if message is not None:
                        if on_unconnected_close and not admitted:
                            event = json.loads(message)
                            kind = event.get("type")
                            if kind == "error" and is_quota_error(event):
                                raise ProviderBusy
                            if kind == "queue_status":
                                status = (event.get("queue_status_event") or {}).get("status")
                                queued = status == "waiting"
                                admitted = status == "admitted"
                            elif not queued and kind in {"audio", "user_transcript", "agent_response", "agent_response_correction"}:
                                admitted = True
                        browser.send(message)
                elif opcode == ABNF.OPCODE_BINARY and not to_browser:
                    browser.send(bytes(data))
        except ProviderBusy:
            close_code = BUSY_CLOSE
        except (ConnectionClosed, WebSocketException, OSError, EOFError, ValueError):
            pass
        finally:
            stopped.set()

    reader = Thread(target=send_to_browser, daemon=True)
    reader.start()
    try:
        while not stopped.is_set():
            message = browser.receive(timeout=0.25)
            if message is not None and not stopped.is_set():
                if len(message) > 256 * 1024:
                    close_code = 1009
                    break
                if isinstance(message, str):
                    message = to_provider(message) if to_provider else message
                    if message is not None:
                        upstream.send(message)
                elif not to_provider:
                    upstream.send_binary(message)
    except (ConnectionClosed, OSError, EOFError, WebSocketException, ValueError):
        pass
    finally:
        stopped.set()
        with suppress(OSError):
            upstream.abort()
        reader.join(timeout=1)
        if on_unconnected_close and not admitted:
            reason = BUSY_CODE if close_code == BUSY_CLOSE else "queue_timeout" if close_code == 4300 else "disconnect"
            on_unconnected_close(reason)
        if reader.is_alive():
            with suppress(OSError):
                browser.sock.shutdown(SHUT_RDWR)
        else:
            with suppress(ConnectionClosed, OSError):
                browser.close(reason=close_code)


def serve(browser, call_id):
    acquired = False
    claimed = False
    upstream = None
    try:
        try:
            agent_id = claim_retry(call_id)
        finally:
            db.session.remove()
        if not agent_id:
            browser.close(reason=1008)
            return
        claimed = True
        acquired = relay_slots.acquire(blocking=False)
        if not acquired:
            raise ProviderBusy
        signed_url = get_signed_url(agent_id=agent_id, timeout_seconds=5)
        target = urlsplit(signed_url)
        if (target.scheme != "wss" or target.netloc.lower() != "api.elevenlabs.io"
                or target.path != "/v1/convai/conversation"):
            raise ValueError("Unexpected ElevenLabs WebSocket URL")
        upstream = create_connection(signed_url, timeout=5, redirect_limit=0)
        if upstream.getstatus() != 101:
            raise ValueError("ElevenLabs did not upgrade the connection")
        upstream.settimeout(30)
        forward_audio(browser, upstream, on_unconnected_close=lambda reason: fail_claimed_call(call_id, reason))
    except Exception as error:
        # Provider errors can contain the signed URL.
        current_app.logger.warning("ElevenLabs relay failed (%s)", type(error).__name__)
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
