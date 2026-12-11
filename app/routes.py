from __future__ import annotations

import json
import hashlib
import hmac
import logging
import re
import secrets
import shutil
import subprocess
import time
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from functools import wraps
from urllib.request import Request, urlopen
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import Blueprint, Response, abort, current_app, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from werkzeug.utils import secure_filename

from .services.chat_sync import begin_operation, retry_operation, merge_legacy_messages, ChatBusyError
from .account_linking import attach_messenger, build_link_payload, issue_messenger_link, link_max_account, link_telegram_account, unlink_account
from .characters import (
    build_realtime_session_config,
    build_corporate_call_instructions,
    build_runtime_instructions,
    DEFAULT_GREETING_PROMPT,
    ELEVENLABS_DEFAULT_LLM,
    NOISE_REDUCTION_OPTIONS,
    OPENAI_VOICE_OPTIONS,
    REALTIME_MODEL_OPTIONS,
    TRANSCRIPTION_MODEL_OPTIONS,
    get_character,
    list_characters,
    normalize_realtime_settings,
    shown_in_telegram,
)
from .call_failures import BUSY_CODE, BUSY_MESSAGE, is_quota_error, mark_unconnected_failed
from .extensions import db
from .max_miniapp_session import clear_max_miniapp_session, current_max_miniapp_user, set_max_miniapp_session
from .messenger_links import CONNECT_ACCOUNT_LABEL, build_bot_start_url, build_connect_account_url, max_connect_account_button
from .services.admin_users import build_admin_user_summaries
from .services.billing import initial_trial_minutes
from .services.bot_chat import BOT_LABELS, BOT_SETTINGS
from .services.call_balance_notices import call_balance, lock_call_account, record_exhausted_balance
from .services.email_auth import MESSENGER_LINK_PURPOSE, consume_messenger_link_code, issue_messenger_registration_code
from .services.openai_models import list_openai_models, supports_text_chat
from .models import AdminUser, AppUser, CallSession, CorporatePage, ChatMessage, ChatOperation, Hero, MobileAuthToken, PricingPlan, SubscriptionPurchase, TrialMinuteDefault
from .services import (
    build_user_access_state,
    build_voice_library_payload,
    cancel_cloudpayments_subscription,
    cloudpayments_enabled,
    convert_voice_sample_to_wav,
    create_agent,
    create_custom_voice,
    create_voice_consent,
    find_payment,
    get_agent,
    update_agent,
    get_conversation_details,
    get_signed_url,
    generate_chat_reply,
    generate_elevenlabs_speech_preview,
    list_elevenlabs_llms,
    list_elevenlabs_voices,
    generate_speech_preview,
    issue_email_code,
    verify_cloudpayments_webhook_signature,
    verify_email_code,
)
from .services.voice_library import iter_voice_directories, normalize_voice_name, pick_voice_sample


main_bp = Blueprint("main", __name__)

TEXT_FILE_EXTENSIONS = {".txt", ".md", ".markdown", ".json", ".csv", ".yaml", ".yml"}
IMAGE_FILE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ADMIN_SESSION_KEY = "admin_user_id"
APP_USER_SESSION_KEY = "app_user_id"
ACCOUNT_CHANNEL_CSRF_KEY = "account_channel_csrf"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PRICING_PLAN_KINDS = {"call_package", "unlimited"}
MAX_TRIAL_MINUTES = (2**31 - 1) // 60_000
EMAIL_SPAM_HINT = "Если не видите письмо во входящих, проверьте папку СПАМ."
LEGAL_BUSINESS_DETAILS = {
    "business_name": "ИП Дурнев И.В.",
    "inn": "281601583789",
    "ogrnip": "311282717200033",
    "phone": "89240254453",
    "email": "info@itd.dev",
}


def _coerce_bool(value, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def _realtime_provider() -> str:
    return (current_app.config.get("REALTIME_API_PROVIDER") or "openai").strip().lower() or "openai"


def _hero_provider(character: dict) -> str:
    """Return the realtime provider for this hero, falling back to the global env setting."""
    settings = normalize_realtime_settings(character.get("realtime_settings"))
    hero_prov = str(settings.get("provider") or "").strip().lower()
    if hero_prov in {"openai", "elevenlabs", "yandex"}:
        return hero_prov
    return _realtime_provider()


def _resolve_elevenlabs_agent_id(character: dict) -> str:
    settings = normalize_realtime_settings(character.get("realtime_settings"))
    return str(settings.get("elevenlabs_agent_id") or current_app.config.get("ELEVENLABS_AGENT_ID") or "").strip()


def _voice_options() -> dict[str, list[dict[str, str]]]:
    """Return voice options for both providers as a dict."""
    el_voices: list[dict[str, str]] = []
    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()
    if api_key:
        with suppress(Exception):
            voices = list_elevenlabs_voices(api_key=api_key, limit=100)
            el_voices = [
                {
                    "value": str(item.get("voice_id") or "").strip(),
                    "label": str(item.get("name") or item.get("voice_id") or "Unnamed voice").strip(),
                }
                for item in voices
                if str(item.get("voice_id") or "").strip()
            ]
    from .yandex_voices import voice_options

    return {"openai": list(OPENAI_VOICE_OPTIONS), "elevenlabs": el_voices, "yandex": voice_options()}


def _elevenlabs_llm_options() -> list[dict[str, str]]:
    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()
    if not api_key:
        return [{"value": ELEVENLABS_DEFAULT_LLM, "label": ELEVENLABS_DEFAULT_LLM}]

    with suppress(Exception):
        llms = list_elevenlabs_llms(api_key=api_key)
        options = []
        for item in llms:
            value = str(item.get("model_id") or item.get("llm") or item.get("id") or "").strip()
            label = str(item.get("name") or item.get("display_name") or value).strip()
            if value:
                options.append({"value": value, "label": label})
        if options:
            return options

    return [{"value": ELEVENLABS_DEFAULT_LLM, "label": ELEVENLABS_DEFAULT_LLM}]


def _elevenlabs_turn_eagerness_options() -> list[dict[str, str]]:
    return [
        {"value": "patient", "label": "Низкая (меньше реакций на шум)"},
        {"value": "normal", "label": "Нормальная"},
        {"value": "eager", "label": "Высокая (быстрее реагирует)"},
    ]


def _build_runtime_diagnostics(characters: list[dict]) -> dict[str, dict]:
    diagnostics: dict[str, dict] = {}

    elevenlabs_chars = []
    for character in characters:
        hero_prov = _hero_provider(character)
        if hero_prov == "elevenlabs":
            elevenlabs_chars.append(character)
        elif hero_prov == "yandex":
            configured = bool(current_app.config.get("YANDEX_API_KEY") and current_app.config.get("YANDEX_FOLDER_ID"))
            diagnostics[character["slug"]] = {
                "provider": "yandex",
                "summary": "Яндекс AI Studio Realtime",
                "checks": [{
                    "status": "ok" if configured else "error",
                    "label": "Доступ к API",
                    "detail": "Параметры подключения заданы." if configured else "Задайте YANDEX_API_KEY и YANDEX_FOLDER_ID на сервере.",
                }],
            }
        else:
            diagnostics[character["slug"]] = {
                "provider": hero_prov,
                "summary": "OpenAI realtime active",
                "checks": [
                    {"status": "ok", "label": "Provider", "detail": "Используется OpenAI realtime."},
                ],
            }

    if not elevenlabs_chars:
        return diagnostics

    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()
    voices_by_id: dict[str, dict] = {}
    if api_key:
        with suppress(Exception):
            voices = list_elevenlabs_voices(api_key=api_key, limit=100)
            voices_by_id = {str(item.get("voice_id") or "").strip(): item for item in voices if str(item.get("voice_id") or "").strip()}

    agent_cache: dict[str, dict | None] = {}
    for character in elevenlabs_chars:
        slug = character["slug"]
        checks = []
        voice_id = str(character.get("elevenlabs_voice_id") or character.get("voice") or "").strip()
        agent_id = _resolve_elevenlabs_agent_id(character)

        checks.append(
            {
                "status": "ok" if api_key else "error",
                "label": "API key",
                "detail": "ELEVEN_LABS_API_KEY настроен." if api_key else "Нужен ELEVEN_LABS_API_KEY в .env.",
            }
        )
        checks.append(
            {
                "status": "ok" if voice_id else "error",
                "label": "Voice ID",
                "detail": voice_id or "У героя не задан ElevenLabs voice_id.",
            }
        )
        if voice_id:
            checks.append(
                {
                    "status": "ok" if voice_id in voices_by_id else "warn",
                    "label": "Voice lookup",
                    "detail": (
                        f"Голос найден: {voices_by_id[voice_id].get('name') or voice_id}."
                        if voice_id in voices_by_id
                        else "Такой voice_id не найден в текущем аккаунте ElevenLabs."
                    ),
                }
            )

        checks.append(
            {
                "status": "ok" if agent_id else "error",
                "label": "Agent ID",
                "detail": agent_id or "Нужен ELEVENLABS_AGENT_ID в .env или у героя.",
            }
        )

        agent_payload = None
        if api_key and agent_id:
            if agent_id not in agent_cache:
                try:
                    agent_cache[agent_id] = get_agent(agent_id=agent_id, api_key=api_key)
                except Exception:
                    agent_cache[agent_id] = None
            agent_payload = agent_cache[agent_id]

        if agent_id:
            checks.append(
                {
                    "status": "ok" if agent_payload else "warn",
                    "label": "Agent lookup",
                    "detail": "Агент доступен через API." if agent_payload else "Не удалось получить агента через API.",
                }
            )
        if agent_payload:
            conversation_config = agent_payload.get("conversation_config") or {}
            checks.append(
                {
                    "status": "ok",
                    "label": "Agent audio",
                    "detail": (
                        f"Input: {(conversation_config.get('asr') or {}).get('user_input_audio_format', 'unknown')}, "
                        f"output: {(conversation_config.get('tts') or {}).get('agent_output_audio_format', 'unknown')}."
                    ),
                }
            )

        summary = "Ready"
        if any(item["status"] == "error" for item in checks):
            summary = "Needs setup"
        elif any(item["status"] == "warn" for item in checks):
            summary = "Check settings"

        diagnostics[slug] = {
            "provider": "elevenlabs",
            "summary": summary,
            "checks": checks,
        }

    return diagnostics


def _run_elevenlabs_smoke_test(character: dict) -> dict[str, object]:
    diagnostics = _build_runtime_diagnostics([character]).get(character["slug"], {})
    if _hero_provider(character) != "elevenlabs":
        return diagnostics

    checks = list(diagnostics.get("checks") or [])
    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()
    agent_id = _resolve_elevenlabs_agent_id(character)
    if api_key and agent_id:
        try:
            signed_url = get_signed_url(agent_id=agent_id, api_key=api_key)
            checks.append(
                {
                    "status": "ok",
                    "label": "Signed URL",
                    "detail": f"Signed URL получен: {signed_url[:72]}...",
                }
            )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                {
                    "status": "error",
                    "label": "Signed URL",
                    "detail": f"Не удалось получить signed URL: {exc}",
                }
            )

    summary = "Ready"
    if any(item["status"] == "error" for item in checks):
        summary = "Smoke test failed"
    elif any(item["status"] == "warn" for item in checks):
        summary = "Smoke test passed with warnings"
    else:
        summary = "Smoke test passed"

    diagnostics["checks"] = checks
    diagnostics["summary"] = summary
    diagnostics["last_tested_at"] = datetime.utcnow().isoformat()
    return diagnostics


def _build_elevenlabs_agent_payload(character: dict) -> dict[str, object]:
    full_instructions = build_runtime_instructions(character, end_call_mode="marker")
    full_instructions += "\n\n{{corporate_call_instructions}}"
    voice_id = str(character.get("elevenlabs_voice_id") or character.get("voice") or "").strip()
    character_name = (character.get("name") or "Персонаж").strip()
    tts_model_id = (current_app.config.get("ELEVENLABS_TTS_MODEL") or "eleven_flash_v2_5").strip() or "eleven_flash_v2_5"
    llm_model = str(normalize_realtime_settings(character.get("realtime_settings")).get("elevenlabs_llm") or ELEVENLABS_DEFAULT_LLM).strip() or ELEVENLABS_DEFAULT_LLM
    turn_eagerness = str(normalize_realtime_settings(character.get("realtime_settings")).get("elevenlabs_turn_eagerness") or "normal").strip().lower() or "normal"
    first_message = str(character.get("elevenlabs_first_message") or "").strip()
    if first_message:
        full_prompt = full_instructions
    else:
        full_prompt = (
            f"{full_instructions}\n\n"
            f"Начни разговор первым — поздоровайся по-русски в роли {character_name}, "
            "как будто это живой телефонный звонок. Каждый раз здоровайся немного по-разному, "
            "но всегда оставайся в образе персонажа."
        )

    if not voice_id:
        raise ValueError("У героя не задан ElevenLabs voice_id.")

    return {
        "conversation_config": {
            "agent": {
                "prompt": {
                    "prompt": full_prompt,
                    "llm": llm_model,
                },
                "first_message": first_message,
                "language": "ru",
                "dynamic_variables": {"dynamic_variable_placeholders": {"corporate_call_instructions": ""}},
            },
            "tts": {
                "model_id": tts_model_id,
                "voice_id": voice_id,
            },
            "turn": {
                "turn_eagerness": turn_eagerness,
            },
        },
        "name": f"Call Me AI - {character.get('name') or character.get('slug') or 'Hero'}",
        "tags": ["call_me_ai", str(character.get("slug") or "").strip()],
    }


def _create_and_store_elevenlabs_agent_for_hero(hero: Hero) -> str:
    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("Нужен ELEVEN_LABS_API_KEY в .env.")

    character = _serialize_character_from_model(hero)
    realtime_settings = normalize_realtime_settings(hero.realtime_settings_json)
    existing_agent_id = str(realtime_settings.get("elevenlabs_agent_id") or "").strip()
    if existing_agent_id:
        return existing_agent_id

    agent_payload = _build_elevenlabs_agent_payload(character)
    created_agent = create_agent(
        conversation_config=agent_payload["conversation_config"],
        name=str(agent_payload["name"]),
        tags=list(agent_payload["tags"]),
        api_key=api_key,
    )
    agent_id = str(created_agent.get("agent_id") or created_agent.get("id") or "").strip()
    if not agent_id:
        raise ValueError("ElevenLabs не вернул agent_id.")

    realtime_settings["elevenlabs_agent_id"] = agent_id
    hero.realtime_settings_json = realtime_settings
    return agent_id


def _sync_elevenlabs_agent_for_character(character: dict, *, agent_id: str) -> None:
    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()
    if not api_key or not agent_id.strip():
        return

    agent_payload = _build_elevenlabs_agent_payload(character)
    update_agent(
        agent_id=agent_id,
        conversation_config=agent_payload["conversation_config"],
        name=str(agent_payload["name"]),
        api_key=api_key,
    )


def _current_admin() -> AdminUser | None:
    admin_id = session.get(ADMIN_SESSION_KEY)
    if not admin_id:
        return None
    try:
        return AdminUser.query.filter_by(id=admin_id, is_active=True).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _find_admin(username: str) -> AdminUser | None:
    try:
        return AdminUser.query.filter_by(username=username).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _admin_required(*, view_mode: str = "json"):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if _current_admin():
                return func(*args, **kwargs)
            if view_mode == "html":
                return redirect(url_for("main.admin_login", next=request.url))
            return jsonify({"ok": False, "error": "Authentication required."}), 401

        return wrapper

    return decorator


def _current_app_user() -> AppUser | None:
    user_id = session.get(APP_USER_SESSION_KEY)
    try:
        if user_id:
            return db.session.get(AppUser, user_id)
        return current_max_miniapp_user()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _current_mobile_auth_token() -> MobileAuthToken | None:
    auth_header = (request.headers.get("Authorization") or "").strip()
    if not auth_header.lower().startswith("bearer "):
        return None

    raw_token = auth_header[7:].strip()
    if not raw_token:
        return None

    token_hash = MobileAuthToken.hash_token(raw_token)
    now = datetime.utcnow()
    try:
        token = (
            MobileAuthToken.query.filter_by(access_token_hash=token_hash, revoked_at=None)
            .order_by(MobileAuthToken.id.desc())
            .first()
        )
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None
    if not token or token.access_expires_at <= now:
        return None
    token.last_used_at = now
    db.session.commit()
    return token


def _current_mobile_user() -> AppUser | None:
    token = _current_mobile_auth_token()
    if not token:
        return None
    return db.session.get(AppUser, token.app_user_id)


def _login_app_user(user: AppUser) -> None:
    if session.get(APP_USER_SESSION_KEY) != user.id:
        session.pop(ACCOUNT_CHANNEL_CSRF_KEY, None)
    session.permanent = True
    session[APP_USER_SESSION_KEY] = user.id


def _logout_app_user() -> None:
    session.pop(APP_USER_SESSION_KEY, None)
    session.pop(ACCOUNT_CHANNEL_CSRF_KEY, None)


def _find_app_user_by_email(email: str) -> AppUser | None:
    try:
        return AppUser.query.filter_by(email=email).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _find_app_user_by_max_user_id(max_user_id: int | None) -> AppUser | None:
    if not max_user_id:
        return None
    try:
        return AppUser.query.filter_by(max_user_id=max_user_id).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _find_app_user_by_telegram_user_id(telegram_user_id: int | None) -> AppUser | None:
    if not telegram_user_id:
        return None
    try:
        return AppUser.query.filter_by(telegram_user_id=telegram_user_id).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _ensure_user_uuid(user: AppUser | None) -> AppUser | None:
    if not user:
        return None
    if user.user_uuid:
        return user
    user.user_uuid = str(uuid.uuid4())
    db.session.commit()
    return user


def _append_start_param(url: str, start_value: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["start"] = start_value
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _normalize_phone(value: str) -> str:
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    if len(digits) == 10:
        digits = "7" + digits
    return digits


def _format_phone_for_display(value: str) -> str:
    digits = _normalize_phone(value)
    if len(digits) != 11:
        return value
    return f"+{digits[0]} ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def _is_valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match((value or "").strip()))


def _looks_like_phone(value: str) -> bool:
    digits = _normalize_phone(value)
    return len(digits) == 11


def _is_resend_wait_error(message: str) -> bool:
    return "Повторно запросить код можно через" in (message or "")


def _mobile_access_token_ttl_seconds() -> int:
    return max(60, int(current_app.config.get("MOBILE_ACCESS_TOKEN_TTL_SECONDS", 3600)))


def _mobile_refresh_token_ttl_days() -> int:
    return max(1, int(current_app.config.get("MOBILE_REFRESH_TOKEN_TTL_DAYS", 30)))


def _mask_email(email: str) -> str:
    normalized = (email or "").strip().lower()
    if "@" not in normalized:
        return normalized
    local, domain = normalized.split("@", 1)
    masked_local = "*" if len(local) <= 1 else local[0] + "***"
    return f"{masked_local}@{domain}"


def _build_mobile_display_name(email: str) -> str:
    local = (email.split("@", 1)[0] if "@" in email else email).strip("._- ")
    if not local:
        return "User"
    return local[:80]


def _serialize_mobile_user(user: AppUser) -> dict:
    access_state = _app_user_access_state(user)
    return {
        "id": user.id,
        "uuid": user.user_uuid,
        "name": user.name,
        "email": user.email,
        "phone": user.phone or "",
        "email_verified": bool(user.email_verified),
        "has_call_access": bool(access_state["has_call_access"]),
        "remaining_trial_minutes": int(access_state["trial_remaining_minutes"]),
    }


def _mobile_asset_url(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("/"):
        return f"{current_app.config['PUBLIC_BASE_URL'].rstrip('/')}{raw}"
    return f"{current_app.config['PUBLIC_BASE_URL'].rstrip('/')}/{raw.lstrip('/')}"


def _default_character_greeting(character: dict) -> str:
    greeting = str(character.get("greeting_prompt") or "").strip()
    if greeting:
        return greeting
    return str(DEFAULT_GREETING_PROMPT or "Привет! Чем помочь?").strip()


def _serialize_chat_message(message: ChatMessage) -> dict:
    return {
        "id": f"msg_{message.id}",
        "role": message.role,
        "text": message.text,
        "created_at": message.created_at.isoformat() + "Z",
    }


def _load_chat_messages(user: AppUser, character_slug: str, *, limit: int | None = None) -> list[ChatMessage]:
    if limit:
        latest_items = (
            ChatMessage.query.filter_by(app_user_id=user.id, character_slug=character_slug)
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(limit)
            .all()
        )
        return list(reversed(latest_items))
    return (
        ChatMessage.query.filter_by(app_user_id=user.id, character_slug=character_slug)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        .all()
    )


def _chat_list_last_message_payload(character: dict, message: ChatMessage | None) -> dict:
    if message:
        return _serialize_chat_message(message)
    return {
        "id": None,
        "role": "assistant",
        "text": _default_character_greeting(character),
        "created_at": None,
    }


def _mobile_chat_list_items(user: AppUser) -> list[dict]:
    characters = _serialize_characters(list_characters())
    access_state = _app_user_access_state(user)
    latest_messages = (
        db.session.query(ChatMessage)
        .filter(ChatMessage.app_user_id == user.id)
        .order_by(ChatMessage.character_slug.asc(), ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .all()
    )
    latest_by_slug: dict[str, ChatMessage] = {}
    for item in latest_messages:
        latest_by_slug.setdefault(item.character_slug, item)

    items = []
    for character in characters:
        last_message = _chat_list_last_message_payload(character, latest_by_slug.get(character["slug"]))
        items.append(
            {
                "chat_id": f"hero:{character['slug']}",
                "character_slug": character["slug"],
                "title": character["name"],
                "subtitle": character["description"],
                "avatar_url": _mobile_asset_url(character.get("avatar_url")),
                "last_message": last_message,
                "unread_count": 0,
                "can_call": bool(access_state["has_call_access"]),
            }
        )
    return items


def _issue_mobile_tokens(user: AppUser, *, device_name: str = "") -> dict:
    now = datetime.utcnow()
    access_token = secrets.token_urlsafe(32)
    refresh_token = secrets.token_urlsafe(48)
    access_ttl = _mobile_access_token_ttl_seconds()
    refresh_ttl_days = _mobile_refresh_token_ttl_days()
    token = MobileAuthToken(
        app_user_id=user.id,
        access_token_hash=MobileAuthToken.hash_token(access_token),
        refresh_token_hash=MobileAuthToken.hash_token(refresh_token),
        device_name=(device_name or "").strip()[:255] or None,
        last_used_at=now,
        access_expires_at=now + timedelta(seconds=access_ttl),
        refresh_expires_at=now + timedelta(days=refresh_ttl_days),
    )
    db.session.add(token)
    db.session.commit()
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_in": access_ttl,
    }


def _rotate_mobile_access_token(token: MobileAuthToken) -> dict:
    now = datetime.utcnow()
    access_token = secrets.token_urlsafe(32)
    access_ttl = _mobile_access_token_ttl_seconds()
    token.access_token_hash = MobileAuthToken.hash_token(access_token)
    token.access_expires_at = now + timedelta(seconds=access_ttl)
    token.last_used_at = now
    db.session.commit()
    return {
        "access_token": access_token,
        "expires_in": access_ttl,
    }


def _mobile_token_from_refresh_token(raw_refresh_token: str) -> MobileAuthToken | None:
    if not raw_refresh_token:
        return None
    token_hash = MobileAuthToken.hash_token(raw_refresh_token)
    now = datetime.utcnow()
    try:
        token = (
            MobileAuthToken.query.filter_by(refresh_token_hash=token_hash, revoked_at=None)
            .order_by(MobileAuthToken.id.desc())
            .first()
        )
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None
    if not token or token.refresh_expires_at <= now:
        return None
    return token


def _mobile_chat_reply(character: dict, history: list[ChatMessage]) -> str:
    normalized_messages = [
        {"role": message.role, "content": message.text[:4000]}
        for message in history[-40:]
        if message.role in {"user", "assistant"} and message.text
    ]
    return _generate_text_chat_reply(
        character=character,
        normalized_messages=normalized_messages,
        chat_surface_label="в текстовом чате мобильного приложения",
    )


def _generate_text_chat_reply(
    *,
    character: dict,
    normalized_messages: list[dict[str, str]],
    chat_surface_label: str,
    model: str | None = None,
) -> str:
    system_prompt = (
        f"{build_runtime_instructions(character, end_call_mode='function')}\n\n"
        f"Сейчас общение происходит {chat_surface_label}. "
        "Отвечай по-русски естественно, тепло и кратко, как в мессенджере. "
        "Не говори о телефонном звонке, микрофоне или голосовой сессии, если пользователь сам не переводит разговор туда."
    )
    return generate_chat_reply(
        api_key=current_app.config["OPENAI_API_KEY"],
        model=model or normalize_realtime_settings(character.get("realtime_settings")).get("text_chat_model")
        or current_app.config["OPENAI_CHAT_MODEL"],
        messages=[
            {"role": "system", "content": system_prompt},
            *normalized_messages,
        ],
        timeout_seconds=float(current_app.config.get("MOBILE_CHAT_REPLY_TIMEOUT_SECONDS", 60)),
    )


def _format_call_duration(total_seconds: int | float | None) -> str:
    seconds = max(0, int(total_seconds or 0))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _trial_calls_limit() -> int:
    return max(0, int(current_app.config.get("TRY_CALLS_NUMBER", 1)))


def _validate_max_init_data(init_data: str) -> dict:
    raw_value = (init_data or "").strip()
    if not raw_value:
        raise ValueError("Не удалось получить данные MAX mini app.")

    pairs = parse_qsl(raw_value, keep_blank_values=True, strict_parsing=True)
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("Некорректные параметры запуска MAX mini app.")

    values = dict(pairs)
    original_hash = values.pop("hash", None)
    if not original_hash:
        raise ValueError("Подпись MAX mini app не найдена.")

    launch_params = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    bot_token = (current_app.config.get("MAX_BOT_TOKEN") or "").strip()
    if not bot_token:
        raise ValueError("MAX_BOT_TOKEN не настроен.")

    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, launch_params.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, original_hash):
        raise ValueError("Подпись MAX mini app не прошла проверку.")

    parsed = dict(values)
    user_payload = parsed.get("user")
    if user_payload:
        parsed["user"] = json.loads(user_payload)
    start_param_payload = parsed.get("start_param")
    if start_param_payload:
        parsed["start_param"] = str(start_param_payload)
    return parsed


def _validate_telegram_init_data(init_data: str) -> dict:
    raw_value = (init_data or "").strip()
    if not raw_value:
        raise ValueError("Не удалось получить данные Telegram mini app.")

    pairs = parse_qsl(raw_value, keep_blank_values=True, strict_parsing=True)
    values = dict(pairs)
    original_hash = values.pop("hash", None)
    if not original_hash:
        raise ValueError("Подпись Telegram mini app не найдена.")

    data_check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    bot_token = (current_app.config.get("TG_BOT_TOKEN") or "").strip()
    if not bot_token:
        raise ValueError("TG_BOT_TOKEN не настроен.")

    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, original_hash):
        raise ValueError("Подпись Telegram mini app не прошла проверку.")

    parsed = dict(values)
    user_payload = parsed.get("user")
    if user_payload:
        parsed["user"] = json.loads(user_payload)
    return parsed


def _send_messenger_notice(channel: str, messenger_id: int, *, linked: bool = False) -> bool:
    text = "Бот успешно привязан к вашему аккаунту." if linked else "Подключите бота к своему аккаунту по электронной почте."
    try:
        if channel == "max":
            from .max_bot import MaxHeaderClient

            token = current_app.config.get("MAX_BOT_TOKEN")
            if not token:
                return False
            attachments = [] if linked else [max_connect_account_button(current_app)]
            MaxHeaderClient(access_token=token, timeout=8).send_message(
                user_id=messenger_id, body={"text": text, "attachments": attachments, "link": None},
            )
        else:
            token = current_app.config.get("TG_BOT_TOKEN")
            if not token:
                return False
            payload = {"chat_id": messenger_id, "text": text}
            if not linked:
                payload["reply_markup"] = {"inline_keyboard": [[{
                    "text": CONNECT_ACCOUNT_LABEL,
                    "web_app": {"url": build_connect_account_url(current_app, channel)},
                }]]}
            req = Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST",
            )
            with urlopen(req, timeout=8):
                pass
    except Exception as exc:
        current_app.logger.warning("Messenger linking notification failed (%s)", type(exc).__name__)
        return False
    return True


def _messenger_connection_required(channel: str, messenger_id: int, *, connect_in_app: bool):
    if not connect_in_app:
        _send_messenger_notice(channel, messenger_id)
    platform = "Telegram" if channel == "telegram" else "MAX"
    return jsonify({
        "ok": False,
        "error": f"Для этого {platform}-аккаунта не найдена привязанная учётная запись.",
        "close_app": not connect_in_app,
        "connect_required": True,
    }), 404


def _app_user_access_state(user: AppUser | None) -> dict:
    return build_user_access_state(user, trial_minutes_limit=_trial_calls_limit())


def _app_user_remaining_trial_minutes(user: AppUser | None) -> int:
    return _app_user_access_state(user)["trial_remaining_minutes"]


def _app_user_has_trial_available(user: AppUser | None) -> bool:
    return bool(user) and _app_user_remaining_trial_minutes(user) > 0


def _app_user_has_call_access(user: AppUser | None) -> bool:
    return bool(user) and _app_user_access_state(user)["has_call_access"]


def _app_user_ready_for_calls(user: AppUser | None) -> bool:
    return bool(user and user.email_verified)


def _cloudpayments_ready() -> bool:
    return cloudpayments_enabled()


def _request_client_ip() -> str:
    forwarded_for = (request.headers.get("X-Forwarded-For") or "").strip()
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return (request.remote_addr or "").strip()


def _legal_pricing_context() -> dict:
    pricing_plans = [_serialize_pricing_plan(plan) for plan in _list_pricing_plans(include_inactive=False)]
    subscription_plans = [plan for plan in pricing_plans if plan["kind"] == "unlimited"]
    return {
        "business": dict(LEGAL_BUSINESS_DETAILS),
        "pricing_plans": pricing_plans,
        "subscription_plans": subscription_plans,
    }


def _pricing_plan_kind_options() -> list[dict[str, str]]:
    return [
        {"value": "call_package", "label": "Пакет минут"},
        {"value": "unlimited", "label": "Безлимит на период"},
    ]


def _serialize_subscription_purchase(purchase: SubscriptionPurchase) -> dict:
    amount = purchase.amount
    if isinstance(amount, Decimal):
        amount_value = float(amount)
    else:
        amount_value = float(amount or 0)
    return {
        "id": purchase.id,
        "invoice_id": purchase.invoice_id,
        "plan_name": purchase.plan_name,
        "amount": amount_value,
        "currency": purchase.currency,
        "status": purchase.status,
        "transaction_id": purchase.transaction_id,
        "cloudpayments_token": purchase.cloudpayments_token,
        "cloudpayments_subscription_id": purchase.cloudpayments_subscription_id,
        "subscription_status": purchase.subscription_status,
        "next_transaction_at": purchase.next_transaction_at.isoformat() if purchase.next_transaction_at else None,
        "canceled_at": purchase.canceled_at.isoformat() if purchase.canceled_at else None,
        "paid_at": purchase.paid_at.isoformat() if purchase.paid_at else None,
        "created_at": purchase.created_at.isoformat() if purchase.created_at else None,
    }


def _get_pricing_plan(code: str) -> PricingPlan | None:
    try:
        return PricingPlan.query.filter_by(code=code).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _list_pricing_plans(*, include_inactive: bool = True) -> list[PricingPlan]:
    try:
        query = PricingPlan.query.order_by(PricingPlan.sort_order.asc(), PricingPlan.id.asc())
        if not include_inactive:
            query = query.filter(PricingPlan.is_active.is_(True))
        return query.all()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return []


def _serialize_pricing_plan(plan: PricingPlan) -> dict:
    return {
        "code": plan.code,
        "name": plan.name,
        "description": plan.description or "",
        "kind": plan.kind,
        "price": float(plan.price or 0),
        "currency": plan.currency or "RUB",
        "minutes_included": plan.calls_included,
        "calls_included": plan.calls_included,
        "period_days": plan.period_days,
        "sort_order": plan.sort_order,
        "is_active": plan.is_active,
    }


def _next_pricing_plan_sort_order() -> int:
    try:
        latest = PricingPlan.query.order_by(PricingPlan.sort_order.desc(), PricingPlan.id.desc()).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        latest = None
    return (latest.sort_order + 1) if latest else len(_list_pricing_plans(include_inactive=True))


def _coerce_plan_price(raw_value) -> Decimal:
    text = str(raw_value or "").strip().replace(",", ".")
    value = Decimal(text)
    if value <= 0:
        raise ValueError("Цена должна быть больше нуля.")
    return value.quantize(Decimal("0.01"))


def _coerce_optional_positive_int(raw_value, field_label: str) -> int | None:
    text = str(raw_value or "").strip()
    if not text:
        return None
    value = int(text)
    if value <= 0:
        raise ValueError(f"{field_label} должно быть больше нуля.")
    return value


def _coerce_non_negative_int(raw_value, field_label: str) -> int:
    text = "" if raw_value is None else str(raw_value).strip()
    if text == "":
        raise ValueError(f"{field_label} обязательно.")
    value = int(text)
    if value < 0:
        raise ValueError(f"{field_label} не может быть отрицательным.")
    return value


def _apply_pricing_plan_payload(plan: PricingPlan, payload: dict) -> None:
    kind = (payload.get("kind") or plan.kind or "call_package").strip()
    if kind not in PRICING_PLAN_KINDS:
        raise ValueError("Неизвестный тип тарифа.")

    price = _coerce_plan_price(payload.get("price"))
    calls_included = _coerce_optional_positive_int(
        payload.get("minutes_included", payload.get("calls_included")),
        "Количество минут",
    )
    period_days = _coerce_optional_positive_int(payload.get("period_days"), "Период")
    sort_order = _coerce_non_negative_int(payload.get("sort_order", plan.sort_order), "Порядок")

    if kind == "call_package":
        if not calls_included:
            raise ValueError("Для минутного тарифа укажите количество минут.")
        period_days = None
    else:
        if not period_days:
            raise ValueError("Для безлимитного тарифа укажите период в днях.")
        calls_included = None

    plan.name = (payload.get("name") or plan.name or "").strip()
    if not plan.name:
        raise ValueError("Название тарифа обязательно.")

    plan.description = (payload.get("description") or "").strip()
    plan.kind = kind
    plan.price = price
    plan.currency = (payload.get("currency") or plan.currency or "RUB").strip().upper() or "RUB"
    plan.calls_included = calls_included
    plan.period_days = period_days
    plan.sort_order = sort_order
    plan.is_active = _coerce_bool(payload.get("is_active", plan.is_active), default=plan.is_active)


def _plan_recurrent_payload(plan: PricingPlan) -> dict | None:
    if plan.kind != "unlimited" or not plan.period_days:
        return None
    start_date = datetime.utcnow() + timedelta(days=int(plan.period_days))
    return {
        "interval": "Day",
        "period": int(plan.period_days),
        "startDateIso": start_date.replace(microsecond=0).isoformat() + "Z",
    }


def _parse_cloudpayments_datetime(raw_value) -> datetime | None:
    text = str(raw_value or "").strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # CloudPayments may return ISO strings without timezone; treat them as Moscow time.
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=3)))
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _cloudpayments_payment_datetime(payload: dict | None) -> datetime | None:
    return (
        _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "DateTime", "TransactionDateTime"))
        or _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "ConfirmDateIso"))
        or _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "AuthDateIso"))
        or _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "CreatedDateIso"))
    )


def _apply_cloudpayments_payment_state(purchase: SubscriptionPurchase, payment: dict) -> None:
    provider_status = str(_cloudpayments_payload_value(payment, "Status") or "").strip()
    transaction_id = _cloudpayments_payload_value(payment, "TransactionId")
    purchase.transaction_id = str(transaction_id) if transaction_id else purchase.transaction_id
    purchase.provider_payload_json = {
        **dict(purchase.provider_payload_json or {}),
        "payment": payment,
        "verified_at": datetime.utcnow().isoformat(),
    }

    normalized_provider_status = provider_status.lower()
    if normalized_provider_status in {"completed", "authorized"}:
        purchase.status = "paid"
        purchase.paid_at = purchase.paid_at or _cloudpayments_payment_datetime(payment) or datetime.utcnow()
        purchase.cloudpayments_token = (
            str(_cloudpayments_payload_value(payment, "Token") or purchase.cloudpayments_token or "").strip()
            or purchase.cloudpayments_token
        )
        purchase.cloudpayments_subscription_id = (
            str(_cloudpayments_payload_value(payment, "SubscriptionId") or purchase.cloudpayments_subscription_id or "").strip()
            or purchase.cloudpayments_subscription_id
        )
        purchase.subscription_status = (
            str(_cloudpayments_payload_value(payment, "SubscriptionStatus", "Status") or purchase.subscription_status or "").strip()
            or purchase.subscription_status
        )
        purchase.next_transaction_at = (
            _parse_cloudpayments_datetime(_cloudpayments_payload_value(payment, "NextTransactionDateIso"))
            or purchase.next_transaction_at
        )
    elif provider_status:
        purchase.status = normalized_provider_status
    else:
        purchase.status = "unknown"


def _sync_pending_subscription_purchases(user: AppUser, *, limit: int = 5) -> None:
    if not _cloudpayments_ready():
        return

    now = datetime.utcnow()
    lookback = now - timedelta(days=30)
    pending_purchases = (
        SubscriptionPurchase.query.filter(
            SubscriptionPurchase.app_user_id == user.id,
            SubscriptionPurchase.status.in_(("created", "pending", "unknown", "authorized")),
            SubscriptionPurchase.created_at >= lookback,
        )
        .order_by(SubscriptionPurchase.created_at.desc(), SubscriptionPurchase.id.desc())
        .limit(max(1, int(limit)))
        .all()
    )

    has_updates = False
    for purchase in pending_purchases:
        try:
            payment = find_payment(purchase.invoice_id)
        except Exception:  # noqa: BLE001
            continue
        previous_status = purchase.status
        _apply_cloudpayments_payment_state(purchase, payment)
        if purchase.status != previous_status:
            has_updates = True
    if has_updates:
        db.session.commit()


def _cloudpayments_json_code(code: int = 0, *, status: int = 200) -> Response:
    return jsonify({"code": code}), status


def _cloudpayments_notification_payload() -> dict:
    if request.is_json:
        payload = request.get_json(silent=True) or {}
    elif request.form:
        payload = request.form.to_dict(flat=True)
    else:
        payload = dict(parse_qsl(request.get_data(as_text=True), keep_blank_values=True))

    data_value = payload.get("Data")
    if isinstance(data_value, str) and data_value.strip():
        try:
            payload["Data"] = json.loads(data_value)
        except json.JSONDecodeError:
            payload["Data"] = {"raw": data_value}
    return payload


def _cloudpayments_notification_user(payload: dict) -> AppUser | None:
    account_id = str(payload.get("AccountId") or "").strip()
    if not account_id:
        return None
    try:
        user_id = int(account_id)
    except ValueError:
        return None
    return AppUser.query.filter_by(id=user_id).first()


def _cloudpayments_payload_candidates(payload: dict | None) -> list[dict]:
    if not isinstance(payload, dict):
        return []

    candidates: list[dict] = []
    queue = [payload]
    visited: set[int] = set()
    nested_keys = ("Model", "model", "Payment", "payment", "Transaction", "transaction", "Data", "data")

    while queue:
        current = queue.pop(0)
        current_id = id(current)
        if current_id in visited:
            continue
        visited.add(current_id)
        candidates.append(current)
        for key in nested_keys:
            nested_value = current.get(key)
            if isinstance(nested_value, dict):
                queue.append(nested_value)

    return candidates


def _cloudpayments_payload_value(payload: dict | None, *keys: str):
    for candidate in _cloudpayments_payload_candidates(payload):
        for key in keys:
            value = candidate.get(key)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return None


def _find_purchase_by_notification(
    payload: dict,
    *,
    user: AppUser | None = None,
) -> SubscriptionPurchase | None:
    transaction_id = str(_cloudpayments_payload_value(payload, "TransactionId") or "").strip()
    invoice_id = str(_cloudpayments_payload_value(payload, "InvoiceId") or "").strip()
    subscription_id = str(_cloudpayments_payload_value(payload, "SubscriptionId", "Id") or "").strip()

    if transaction_id:
        purchase = SubscriptionPurchase.query.filter_by(transaction_id=transaction_id).first()
        if purchase:
            return purchase
    if invoice_id:
        purchase = SubscriptionPurchase.query.filter_by(invoice_id=invoice_id).first()
        if purchase:
            return purchase
    if subscription_id:
        query = SubscriptionPurchase.query.filter_by(cloudpayments_subscription_id=subscription_id)
        if user:
            query = query.filter_by(app_user_id=user.id)
        purchase = query.order_by(SubscriptionPurchase.paid_at.desc(), SubscriptionPurchase.id.desc()).first()
        if purchase:
            return purchase
    return None


def _merge_provider_payload(existing_payload: dict | None, **updates) -> dict:
    payload = dict(existing_payload or {})
    for key, value in updates.items():
        if value is not None:
            payload[key] = value
    return payload


def _append_subscription_action(
    existing_payload: dict | None,
    *,
    action: str,
    actor: str,
    purchase: SubscriptionPurchase,
    details: dict | None = None,
) -> dict:
    payload = dict(existing_payload or {})
    history = list(payload.get("subscription_action_history") or [])
    history.append(
        {
            "action": action,
            "actor": actor,
            "app_user_id": purchase.app_user_id,
            "purchase_id": purchase.id,
            "timestamp": datetime.utcnow().isoformat(),
            "details": dict(details or {}),
        }
    )
    payload["subscription_action_history"] = history[-100:]
    return payload


def _record_cloudpayments_payment(payload: dict, *, mark_paid: bool) -> SubscriptionPurchase | None:
    user = _cloudpayments_notification_user(payload)
    purchase = _find_purchase_by_notification(payload, user=user)
    data = payload.get("Data") if isinstance(payload.get("Data"), dict) else {}
    plan_code = str((data or {}).get("plan_code") or "").strip()
    plan = _get_pricing_plan(plan_code) if plan_code else None

    if not purchase and user is None:
        return None

    if not purchase and user and not plan:
        subscription_id = str(_cloudpayments_payload_value(payload, "SubscriptionId", "Id") or "").strip()
        template_query = SubscriptionPurchase.query.filter_by(app_user_id=user.id)
        if subscription_id:
            template_query = template_query.filter_by(cloudpayments_subscription_id=subscription_id)
        template = template_query.order_by(SubscriptionPurchase.paid_at.desc(), SubscriptionPurchase.id.desc()).first()
        if template:
            plan_code = template.plan_code
            plan = _get_pricing_plan(plan_code)
            purchase = template if str(payload.get("TransactionId") or "").strip() == (template.transaction_id or "") else None

    amount = Decimal(str(_cloudpayments_payload_value(payload, "Amount", "TotalAmount") or "0").replace(",", ".") or "0")
    currency = str(_cloudpayments_payload_value(payload, "Currency") or "RUB").strip().upper() or "RUB"
    invoice_id = str(_cloudpayments_payload_value(payload, "InvoiceId") or "").strip()
    transaction_id = str(_cloudpayments_payload_value(payload, "TransactionId") or "").strip()
    cloudpayments_token = str(_cloudpayments_payload_value(payload, "Token") or "").strip()
    subscription_id = str(_cloudpayments_payload_value(payload, "SubscriptionId", "Id") or "").strip()
    paid_at = (
        _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "DateTime", "TransactionDateTime"))
        or datetime.utcnow()
    )
    next_transaction_at = _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "NextTransactionDateIso"))
    subscription_status = str(_cloudpayments_payload_value(payload, "SubscriptionStatus", "Status") or "").strip() or None

    if not purchase:
        if not user:
            return None
        source_purchase = None
        if subscription_id:
            source_purchase = (
                SubscriptionPurchase.query.filter_by(app_user_id=user.id, cloudpayments_subscription_id=subscription_id)
                .order_by(SubscriptionPurchase.paid_at.desc(), SubscriptionPurchase.id.desc())
                .first()
            )
        if not source_purchase and plan_code:
            source_purchase = (
                SubscriptionPurchase.query.filter_by(app_user_id=user.id, plan_code=plan_code)
                .order_by(SubscriptionPurchase.paid_at.desc(), SubscriptionPurchase.id.desc())
                .first()
            )
        invoice_id = invoice_id or f"cp-rec-{user.id}-{uuid.uuid4().hex[:16]}"
        purchase = SubscriptionPurchase(
            app_user_id=user.id,
            invoice_id=invoice_id,
            plan_code=(plan.code if plan else (source_purchase.plan_code if source_purchase else plan_code or "unknown-plan")),
            plan_name=(
                (plan.name if plan else None)
                or (source_purchase.plan_name if source_purchase else None)
                or str(payload.get("Description") or "Подписка").strip()
                or "Подписка"
            ),
            amount=amount,
            currency=currency,
            status="paid" if mark_paid else "failed",
            transaction_id=transaction_id or None,
            paid_at=paid_at if mark_paid else None,
            cloudpayments_token=cloudpayments_token or (source_purchase.cloudpayments_token if source_purchase else None),
            cloudpayments_subscription_id=subscription_id or (source_purchase.cloudpayments_subscription_id if source_purchase else None),
            subscription_status=subscription_status or (source_purchase.subscription_status if source_purchase else None),
            recurring_interval=(source_purchase.recurring_interval if source_purchase else None),
            recurring_period=(source_purchase.recurring_period if source_purchase else None),
            next_transaction_at=next_transaction_at,
            provider_payload_json={
                "kind": "cloudpayments_webhook",
                "webhook_origin": "cloudpayments",
                "initial_notification": payload,
            },
        )
        db.session.add(purchase)

    purchase.amount = amount or purchase.amount
    purchase.currency = currency or purchase.currency
    purchase.transaction_id = transaction_id or purchase.transaction_id
    purchase.cloudpayments_token = cloudpayments_token or purchase.cloudpayments_token
    purchase.cloudpayments_subscription_id = subscription_id or purchase.cloudpayments_subscription_id
    purchase.subscription_status = subscription_status or purchase.subscription_status
    purchase.next_transaction_at = next_transaction_at or purchase.next_transaction_at
    purchase.provider_payload_json = _merge_provider_payload(
        purchase.provider_payload_json,
        payment=payload if mark_paid else None,
        payment_failure=payload if not mark_paid else None,
        last_webhook_at=datetime.utcnow().isoformat(),
    )
    if mark_paid:
        purchase.status = "paid"
        purchase.paid_at = paid_at or purchase.paid_at or datetime.utcnow()
        if purchase.canceled_at and purchase.subscription_status and purchase.subscription_status.lower() == "active":
            purchase.canceled_at = None
    else:
        purchase.status = "failed"
    return purchase


def _update_cloudpayments_subscription_state(payload: dict) -> SubscriptionPurchase | None:
    user = _cloudpayments_notification_user(payload)
    purchase = _find_purchase_by_notification(payload, user=user)
    if not purchase and user:
        subscription_id = str(_cloudpayments_payload_value(payload, "Id", "SubscriptionId") or "").strip()
        if subscription_id:
            purchase = (
                SubscriptionPurchase.query.filter_by(app_user_id=user.id, cloudpayments_subscription_id=subscription_id)
                .order_by(SubscriptionPurchase.paid_at.desc(), SubscriptionPurchase.id.desc())
                .first()
            )
    if not purchase:
        return None

    subscription_id = str(_cloudpayments_payload_value(payload, "Id", "SubscriptionId") or "").strip()
    status_value = str(_cloudpayments_payload_value(payload, "SubscriptionStatus", "Status") or "").strip() or None
    next_transaction_at = _parse_cloudpayments_datetime(_cloudpayments_payload_value(payload, "NextTransactionDateIso"))
    canceled_at = None
    if status_value and status_value.lower() in {"cancelled", "canceled"}:
        canceled_at = datetime.utcnow()

    matching_purchases = SubscriptionPurchase.query.filter_by(
        app_user_id=purchase.app_user_id,
        cloudpayments_subscription_id=subscription_id or purchase.cloudpayments_subscription_id,
    ).all()
    for item in matching_purchases:
        item.cloudpayments_subscription_id = subscription_id or item.cloudpayments_subscription_id
        item.subscription_status = status_value or item.subscription_status
        item.next_transaction_at = next_transaction_at or item.next_transaction_at
        item.canceled_at = canceled_at or item.canceled_at
        item.provider_payload_json = _merge_provider_payload(
            item.provider_payload_json,
            recurrent=item.provider_payload_json.get("recurrent") if item.provider_payload_json else None,
            recurrent_notification=payload,
            last_webhook_at=datetime.utcnow().isoformat(),
        )
    return purchase


def _verify_cloudpayments_notification() -> bool:
    raw_body = request.get_data(cache=True)
    try:
        return verify_cloudpayments_webhook_signature(raw_body, request.headers)
    except RuntimeError:
        return False


@main_bp.get("/")
def index():
    return _render_index("telegram")


@main_bp.get("/games")
def games():
    return render_template("games.html")


@main_bp.get("/web")
def web_messenger_index():
    return _render_web_messenger()


@main_bp.get("/web/<slug>")
def web_messenger(slug: str):
    return redirect(url_for("main.web_messenger_index"), code=302)


@main_bp.get("/ru")
@main_bp.get("/ru/")
def redirect_ru_to_index():
    return redirect(url_for("main.index"), code=301)


@main_bp.get("/max/miniapp")
def max_index():
    user = _current_app_user()
    next_url = url_for("main.max_index")
    characters = []
    if not user:
        blocked = "login"
        action_url = url_for("main.login_email", next=next_url)
    elif not _app_user_ready_for_calls(user):
        blocked = "verify"
        action_url = url_for("main.verify_email", email=user.email, purpose="verify_email", next=next_url)
    elif not _app_user_has_call_access(user):
        blocked = "minutes"
        action_url = url_for("main.account", plans=1)
    else:
        blocked = action_url = None
        characters = [
            {
                **_serialize_character(character),
                "link": url_for("main.max_miniapp", slug=character["slug"]),
            }
            for character in list_characters()
            if _coerce_bool(character.get("is_active", True), default=True) and _shown_in_max(character)
        ]
    return render_template(
        "messenger_picker.html", platform="max", characters=characters, blocked=blocked, action_url=action_url,
        max_auth_url=url_for("main.max_miniapp_auth"), next_url=next_url,
        max_auth_required=not user or not user.max_user_id,
        max_session_url=url_for("main.max_miniapp_session"),
        connect_account_url=url_for("main.messenger_connect_page", channel="max"),
    ), 200, {"Cache-Control": "no-store"}


def _shown_in_max(character: dict) -> bool:
    return (character.get("realtime_settings") or {}).get("show_in_max") is True


@main_bp.get("/health")
def health():
    return jsonify({"status": "ok"})


@main_bp.get("/offer")
def public_offer():
    return render_template("offer.html", **_legal_pricing_context())


@main_bp.get("/privacy-policy")
def privacy_policy():
    return render_template("privacy_policy.html", **_legal_pricing_context())


@main_bp.get("/user-agreement")
def user_agreement():
    return render_template("user_agreement.html", **_legal_pricing_context())


@main_bp.get("/personal-data-consent")
def personal_data_consent():
    return render_template("personal_data_consent.html", **_legal_pricing_context())


@main_bp.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if _current_admin():
        return redirect(url_for("main.admin_heroes"))

    error = ""
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        admin = _find_admin(username)
        if admin and admin.is_active and admin.check_password(password):
            session[ADMIN_SESSION_KEY] = admin.id
            next_url = request.args.get("next") or url_for("main.admin_heroes")
            return redirect(next_url)
        error = "Неверный логин или пароль."

    return render_template("admin_login.html", error=error)


@main_bp.post("/admin/logout")
def admin_logout():
    session.pop(ADMIN_SESSION_KEY, None)
    return redirect(url_for("main.admin_login"))


@main_bp.get("/admin")
@main_bp.get("/admin/")
def admin_root():
    return redirect(url_for("main.admin_heroes"))


def _render_index(platform: str):
    characters = [
        character
        for character in _serialize_characters(list_characters())
        if _coerce_bool(character.get("is_active", True), default=True)
    ]
    characters = secrets.SystemRandom().sample(characters, min(4, len(characters)))
    items = []
    for character in characters:
        link = (
            url_for("main.max_miniapp", slug=character["slug"])
            if platform == "max"
            else url_for("main.miniapp", slug=character["slug"])
        )
        items.append({**character, "link": link})

    public_base_url = current_app.config["PUBLIC_BASE_URL"].rstrip("/")
    current_user = _ensure_user_uuid(_current_app_user())
    telegram_bot_link = (current_app.config.get("TG_BOT_LINK") or "").strip()
    telegram_bot_name = (current_app.config.get("TG_BOT_NAME") or "").strip().lstrip("@")
    if not telegram_bot_link and telegram_bot_name:
        telegram_bot_link = f"https://t.me/{telegram_bot_name}"

    max_bot_link = (current_app.config.get("MAX_BOT_LINK") or "").strip()
    if not max_bot_link:
        max_bot_link = _absolute_url(public_base_url, current_app.config.get("MAX_BOT_APP_LINK") or "/max/miniapp")

    auth_url = url_for("main.login_email", next=request.url)
    if current_user:
        if telegram_bot_link:
            telegram_bot_link = _append_start_param(telegram_bot_link, build_link_payload(current_user, "telegram"))
        if max_bot_link:
            max_bot_link = _append_start_param(max_bot_link, build_link_payload(current_user, "max"))
    else:
        telegram_bot_link = auth_url
        max_bot_link = auth_url

    return render_template(
        "index.html",
        characters=items,
        platform=platform,
        telegram_bot_link=telegram_bot_link,
        telegram_bot_name=telegram_bot_name,
        max_bot_link=max_bot_link,
        public_base_url=public_base_url,
        current_user=current_user,
    )


def _web_account_summary(state: dict) -> dict:
    trial = max(0, int(state.get("trial_remaining_minutes") or 0))
    trial_seconds = state.get("trial_remaining_seconds", trial * 60)
    trial_minutes, trial_remainder = divmod(trial_seconds, 60)
    trial_label = f"{trial_minutes} мин" if trial_minutes or not trial_remainder else ""
    if trial_remainder:
        trial_label = f"{trial_label} {trial_remainder} сек.".strip()
    package = max(0, int(state.get("package_remaining_minutes") or 0))
    subscription = state.get("current_subscription") or {}
    plan_name = str(subscription.get("plan_name") or "").strip()
    if plan_name and not plan_name.lower().startswith("пакет "):
        plan_name = f"Пакет {plan_name}"
    unlimited = subscription.get("kind") == "unlimited"
    detail = []
    if trial:
        detail.append(f"Пробные: {trial_label}")
    if package:
        detail.append(f"В пакете: {package} мин")
    status = "Нет активной подписки"
    if unlimited:
        status = "Активна"
        if subscription.get("expires_at"):
            status += " до " + subscription["expires_at"].strftime("%d.%m.%Y")
        if not subscription.get("auto_renew_enabled"):
            status += " · без автопродления"
    elif subscription:
        status = "Пакет минут активен"
    balance_label = f"{trial + package} мин" if package else trial_label
    return {
        "remaining_minutes": trial + package,
        "unlimited": unlimited,
        "minutes_label": "Безлимит" if unlimited else balance_label,
        "minutes_detail": "Без ограничения минут" if unlimited else " · ".join(detail) or "Выберите тариф в личном кабинете",
        "subscription_name": plan_name or "Подписка не подключена",
        "subscription_status": status,
        "has_call_access": bool(state.get("has_call_access")),
    }


@main_bp.get("/api/web/account-summary")
def web_account_summary_api():
    user = _current_app_user() or _current_mobile_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    if not _app_user_ready_for_calls(user):
        return jsonify({"ok": False, "error": "Email verification required."}), 403
    response = jsonify({"ok": True, "user_id": user.id, "summary": _web_account_summary(_app_user_access_state(user))})
    response.headers["Cache-Control"] = "no-store"
    return response


def _render_web_messenger():
    app_user = _current_app_user()
    if not app_user:
        return redirect(url_for("main.login_email", next=request.url))
    if not _app_user_ready_for_calls(app_user):
        return redirect(url_for("main.verify_email", email=app_user.email, purpose="verify_email", next=request.url))

    past_calls = _list_user_calls(app_user.id)
    history_slugs = {call.character_slug for call in past_calls}
    history_slugs.update(slug for (slug,) in db.session.query(ChatMessage.character_slug)
                         .filter(ChatMessage.app_user_id == app_user.id).distinct().all())
    characters = [
        character
        for character in _serialize_characters(list_characters(include_inactive=True))
        if character["is_active"] or character["slug"] in history_slugs
    ]
    if not characters:
        abort(404)

    ws_base = (current_app.config.get("PUBLIC_BASE_URL") or request.url_root).rstrip("/")
    if ws_base.startswith("https://"):
        ws_base = "wss://" + ws_base.removeprefix("https://")
    elif ws_base.startswith("http://"):
        ws_base = "ws://" + ws_base.removeprefix("http://")

    characters = [
        {
            **character,
            "realtime_provider": _hero_provider(character),
            "websocket_url": f"{ws_base}/ws/call/{character['slug']}",
        }
        for character in characters
    ]
    selected_character = characters[0]

    access_state = _app_user_access_state(app_user)

    return render_template(
        "web.html",
        characters=characters,
        character=selected_character,
        websocket_url=f"{ws_base}/ws/call/{selected_character['slug']}",
        started_from="web",
        app_user=app_user,
        call_access_available=access_state["has_call_access"],
        realtime_provider=_hero_provider(selected_character),
        account_url=url_for("main.account"),
        account_summary=_web_account_summary(access_state),
    )


@main_bp.get("/miniapp/<slug>")
def miniapp(slug: str):
    return _render_miniapp(slug, request.args.get("source") or "web")


@main_bp.get("/miniapp")
def telegram_picker():
    user = _current_app_user()
    blocked = "minutes" if _app_user_ready_for_calls(user) and not _app_user_has_call_access(user) else None
    characters = [
        character
        for character in _serialize_characters(list_characters())
        if _coerce_bool(character.get("is_active", True), default=True) and shown_in_telegram(character)
    ]
    items = [{**character, "link": url_for("main.miniapp", slug=character["slug"], source="telegram-miniapp")} for character in characters]
    return render_template(
        "messenger_picker.html", platform="telegram", characters=items,
        blocked=blocked, action_url=url_for("main.account", plans=1), telegram_auth_required=user is None,
        telegram_auth_url=url_for("main.telegram_miniapp_auth"),
        connect_account_url=url_for("main.messenger_connect_page", channel="telegram"),
    )


@main_bp.get("/max/miniapp/<slug>")
def max_miniapp(slug: str):
    return _render_miniapp(slug, "max-miniapp")


@main_bp.get("/api/max/miniapp/<slug>/availability")
def max_call_availability(slug: str):
    headers = {"Cache-Control": "no-store"}
    user = _current_app_user()
    if not user:
        return jsonify({"state": "unavailable"}), 401, headers
    character = get_character(slug, include_inactive=False)
    if not character or not _shown_in_max(character):
        return jsonify({"state": "unavailable"}), 404, headers
    if not _app_user_ready_for_calls(user) or not _app_user_has_call_access(user):
        return jsonify({"state": "unavailable"}), 403, headers

    provider = _hero_provider(character)
    if provider == "yandex":
        configured = current_app.config.get("YANDEX_API_KEY") and current_app.config.get("YANDEX_FOLDER_ID")
        limit = current_app.config.get("YANDEX_MAX_CONCURRENT_CALLS", 10)
    elif provider == "elevenlabs":
        configured = current_app.config.get("ELEVEN_LABS_API_KEY") and _resolve_elevenlabs_agent_id(character)
        limit = current_app.config.get("ELEVENLABS_MAX_CONCURRENT_CALLS", 0)
    else:
        configured = current_app.config.get("OPENAI_API_KEY")
        limit = 0
    if not configured:
        return jsonify({"state": "unavailable"}), 200, headers

    now = datetime.utcnow()
    meta = CallSession.meta_json
    calls = CallSession.query.filter(meta["provider"].as_string() == provider)
    active = calls.filter(CallSession.status == "active", CallSession.ended_at.is_(None))
    busy = calls.filter(
        CallSession.ended_at >= now - timedelta(seconds=20),
        meta["ended_by"].as_string().in_((BUSY_CODE, "queue_timeout")),
    )
    if provider == "elevenlabs":
        # A queue can be specific to the agent, even when the workspace has spare capacity.
        busy = busy.filter(CallSession.character_slug == slug)
        queued = active.filter(
            CallSession.character_slug == slug,
            meta["connected_at"].as_string().is_(None),
            meta["queued_at"].as_string() >= (now - timedelta(minutes=3)).isoformat(),
        )
        if queued.with_entities(CallSession.id).first() is not None:
            return jsonify({"state": "busy"}), 200, headers
    if busy.with_entities(CallSession.id).first() is not None:
        return jsonify({"state": "busy"}), 200, headers
    if limit > 0:
        # Ignore abandoned attempts and old rows left open by a browser disconnect.
        active = active.filter(
            CallSession.started_at >= now - timedelta(hours=1),
            or_(
                meta["connected_at"].as_string().is_not(None),
                and_(
                    CallSession.started_at >= now - timedelta(seconds=20),
                    meta["queued_at"].as_string().is_(None),
                ),
            ),
        )
        if active.with_entities(CallSession.id).limit(limit).count() >= limit:
            return jsonify({"state": "busy"}), 200, headers
    return jsonify({"state": "ready"}), 200, headers


def _render_miniapp(slug: str, started_from: str):
    app_user = _current_app_user()
    if not app_user:
        if started_from == "max-miniapp":
            return redirect(url_for("main.max_index"))
        if started_from == "telegram-miniapp":
            return render_template(
                "telegram_auth_bridge.html",
                telegram_auth_url=url_for("main.telegram_miniapp_auth"),
                next_url=request.url,
            )
        return redirect(url_for("main.login_email", next=request.url))
    if not _app_user_ready_for_calls(app_user):
        return redirect(url_for("main.verify_email", email=app_user.email, purpose="verify_email", next=request.url))

    character = get_character(slug, include_inactive=False)
    if (
        not character
        or (started_from == "max-miniapp" and not _shown_in_max(character))
        or (started_from == "telegram-miniapp" and not shown_in_telegram(character))
    ):
        abort(404)

    ws_base = (current_app.config.get("PUBLIC_BASE_URL") or request.url_root).rstrip("/")
    if ws_base.startswith("https://"):
        ws_base = "wss://" + ws_base.removeprefix("https://")
    elif ws_base.startswith("http://"):
        ws_base = "ws://" + ws_base.removeprefix("http://")

    access_state = _app_user_access_state(app_user)
    if started_from == "max-miniapp" and not access_state["has_call_access"]:
        return redirect(url_for("main.max_index"))

    return render_template(
        "miniapp.html",
        character=_serialize_character(character),
        websocket_url=f"{ws_base}/ws/call/{character['slug']}",
        started_from=started_from,
        app_user=app_user,
        call_access_available=access_state["has_call_access"],
        realtime_provider=_hero_provider(character),
        account_url=url_for("main.account"),
        call_availability_url=url_for("main.max_call_availability", slug=slug) if started_from == "max-miniapp" else None,
    )


@main_bp.post("/auth/max-miniapp")
def max_miniapp_auth():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("init_data"), str):
        return jsonify({"ok": False, "error": "Не удалось получить данные мини-приложения MAX."}), 400
    init_data = payload["init_data"].strip()

    try:
        launch_data = _validate_max_init_data(init_data)
        auth_age = time.time() - int(launch_data.get("auth_date", 0))
        if not -60 <= auth_age <= 3600:
            raise ValueError("Сессия MAX устарела. Закройте и заново откройте мини-приложение.")
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    user_payload = launch_data.get("user")
    max_user_id = user_payload.get("id") if isinstance(user_payload, dict) else None
    if type(max_user_id) is not int or not 0 < max_user_id < 2**63:
        return jsonify({"ok": False, "error": "MAX не передал user.id."}), 400

    start_param = (launch_data.get("start_param") or "").strip()
    if start_param:
        link_max_account(payload=start_param, max_user_id=max_user_id)

    user = _find_app_user_by_max_user_id(max_user_id)

    if not user:
        return _messenger_connection_required("max", max_user_id, connect_in_app=payload.get("connect_in_app") is True)

    _login_app_user(user)
    response = jsonify(
        {
            "ok": True,
            "user": {
                "id": user.id,
                "name": user.name,
                "email_verified": bool(user.email_verified),
            },
            "close_app": False,
        }
    )
    set_max_miniapp_session(response, user)
    response.headers["Cache-Control"] = "no-store"
    return response


@main_bp.get("/auth/max-miniapp/session")
def max_miniapp_session():
    active = _current_app_user() is not None
    return jsonify({"ok": active}), 200 if active else 401, {"Cache-Control": "no-store"}


@main_bp.post("/auth/telegram-miniapp")
def telegram_miniapp_auth():
    payload = request.get_json(silent=True) or {}
    init_data = (payload.get("init_data") or "").strip()

    try:
        launch_data = _validate_telegram_init_data(init_data)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    user_payload = launch_data.get("user") or {}
    telegram_user_id = user_payload.get("id")
    if not telegram_user_id:
        return jsonify({"ok": False, "error": "Telegram не передал user.id."}), 400

    start_param = (launch_data.get("start_param") or "").strip()
    if start_param:
        link_telegram_account(
            payload=start_param,
            telegram_user_id=telegram_user_id,
            telegram_username=user_payload.get("username"),
        )

    user = _find_app_user_by_telegram_user_id(telegram_user_id)

    if not user:
        return _messenger_connection_required(
            "telegram", telegram_user_id, connect_in_app=payload.get("connect_in_app") is True,
        )

    _login_app_user(user)
    return jsonify(
        {
            "ok": True,
            "user": {
                "id": user.id,
                "name": user.name,
                "email_verified": bool(user.email_verified),
            },
            "close_app": False,
        }
    )


@main_bp.get("/connect-account/<any(telegram,max):channel>")
def messenger_connect_page(channel: str):
    return render_template(
        "messenger_connect.html",
        channel=channel,
        connect_api_url=url_for("main.messenger_connect_api", channel=channel),
    ), 200, {"Cache-Control": "no-store"}


@main_bp.post("/api/connect-account/<any(telegram,max):channel>")
def messenger_connect_api(channel: str):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Некорректный запрос."}), 400
    validator = _validate_telegram_init_data if channel == "telegram" else _validate_max_init_data
    try:
        launch = validator(str(payload.get("init_data") or ""))
        sender = launch["user"]
        messenger_id = sender["id"]
        auth_age = time.time() - int(launch["auth_date"])
        if type(messenger_id) is not int or not 0 < messenger_id < 2**63 or not -60 <= auth_age <= 3600:
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        return jsonify({"ok": False, "error": "Откройте подключение заново из бота."}), 401

    email = str(payload.get("email") or "").strip().lower()
    action = payload.get("action")
    if len(email) > 255 or not _is_valid_email(email):
        return jsonify({"ok": False, "error": "Введите корректную электронную почту."}), 400
    scope = f"{channel}:{messenger_id}"
    if action == "send":
        user = _find_app_user_by_email(email)
        try:
            if user:
                issue_email_code(user=user, purpose=MESSENGER_LINK_PURPOSE, scope=scope)
            else:
                issue_messenger_registration_code(email=email, scope=scope)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 429 if _is_resend_wait_error(str(exc)) else 400
        except Exception as exc:
            current_app.logger.warning("Messenger linking email failed (%s)", type(exc).__name__)
            return jsonify({"ok": False, "error": "Не удалось отправить письмо. Попробуйте позже."}), 503
        return jsonify({"ok": True, "registration_required": user is None})

    code = str(payload.get("code") or "").strip()
    if action != "verify" or not re.fullmatch(r"[0-9]{5}", code):
        return jsonify({"ok": False, "error": "Введите пятизначный код из письма."}), 400
    try:
        entry = consume_messenger_link_code(email=email, code=code, scope=scope)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    try:
        user = (
            db.session.get(AppUser, entry.app_user_id, with_for_update=True)
            if entry.app_user_id else AppUser.query.filter_by(email=entry.email).with_for_update().first()
        )
        if not user:
            if entry.app_user_id:
                raise ValueError("Пользователь не найден. Запросите новый код.")
            if payload.get("consent_to_personal_data") is not True:
                db.session.rollback()
                return jsonify({
                    "ok": False, "registration_required": True,
                    "error": "Для создания аккаунта подтвердите согласие на обработку персональных данных.",
                }), 400
            name = " ".join(
                value.strip() for value in (sender.get("first_name"), sender.get("last_name"))
                if isinstance(value, str) and value.strip()
            )
            try:
                with db.session.begin_nested():
                    user = AppUser(
                        email=entry.email, name=name[:255] or _build_mobile_display_name(entry.email),
                        phone="", consent_to_personal_data=True, consented_at=datetime.utcnow(),
                    )
                    db.session.add(user)
                    db.session.flush()
            except IntegrityError:
                user = AppUser.query.filter_by(email=entry.email).with_for_update().first()
                if not user:
                    raise
        attach_messenger(user, channel, messenger_id, str(sender.get("username") or ""))
        entry.app_user_id = user.id
        if not user.email_verified:
            user.email_verified = True
            user.email_verified_at = datetime.utcnow()
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 409
    except IntegrityError:
        db.session.rollback()
        return jsonify({"ok": False, "error": "Этот профиль мессенджера уже привязан к другому аккаунту."}), 409

    _login_app_user(user)
    notified = _send_messenger_notice(channel, messenger_id, linked=True)
    response = jsonify({"ok": True, "notified": notified})
    if channel == "max":
        set_max_miniapp_session(response, user)
    return response


@main_bp.route("/register", methods=["GET", "POST"])
def register():
    current_user = _current_app_user()
    next_url = request.values.get("next") or url_for("main.index")
    if current_user:
        if current_user.email_verified:
            return redirect(next_url if next_url else url_for("main.account"))
        return redirect(url_for("main.verify_email", email=current_user.email, purpose="verify_email", next=next_url))

    error = ""
    form_data = {"email": "", "phone": "", "name": ""}
    if request.method == "POST":
        form_data = {
            "email": (request.form.get("email") or "").strip(),
            "phone": _format_phone_for_display(request.form.get("phone") or ""),
            "name": (request.form.get("name") or "").strip(),
        }
        consent = request.form.get("consent_to_personal_data") == "on"
        normalized_phone = _normalize_phone(form_data["phone"])

        if not form_data["name"] or not form_data["phone"] or not form_data["email"]:
            error = "Заполните имя, телефон и электронную почту."
        elif not _is_valid_email(form_data["email"]):
            error = "Укажите корректную электронную почту."
        elif len(normalized_phone) != 11:
            error = "Укажите корректный телефон. Допустимы только цифры."
        elif not consent:
            error = "Нужно согласие на хранение и обработку персональных данных."
        elif _find_app_user_by_email(form_data["email"]):
            error = "Пользователь с такой электронной почтой уже зарегистрирован. Войдите по одноразовому коду."
        else:
            user = AppUser(
                email=form_data["email"].lower(),
                phone=normalized_phone,
                name=form_data["name"],
                consent_to_personal_data=True,
                consented_at=datetime.utcnow(),
            )
            db.session.add(user)
            db.session.commit()
            try:
                issue_email_code(user=user, purpose="verify_email")
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            else:
                _login_app_user(user)
                return redirect(url_for("main.verify_email", email=user.email, purpose="verify_email", next=next_url))

    return render_template("register.html", error=error, form_data=form_data, next_url=next_url, current_user=None,
                           trial_calls_limit=initial_trial_minutes(_trial_calls_limit()))


@main_bp.route("/login", methods=["GET", "POST"])
def login_email():
    current_user = _current_app_user()
    next_url = request.values.get("next") or url_for("main.index")
    if current_user and current_user.email_verified:
        return redirect(next_url)

    error = ""
    info = ""
    code_sent = request.method == "GET" and request.args.get("sent") == "1"
    email = (request.values.get("email") or "").strip().lower()
    if request.method == "POST":
        action = (request.form.get("action") or "send").strip()
        if action == "verify":
            code = (request.form.get("code") or "").strip()
            purpose = (request.form.get("purpose") or "login_email").strip()
            try:
                user = verify_email_code(email=email, code=code, purpose=purpose)
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
                code_sent = True
            else:
                _login_app_user(user)
                return redirect(next_url)
        elif action == "resend":
            user = _find_app_user_by_email(email)
            if not user:
                error = "Пользователь с такой почтой не найден. Сначала зарегистрируйтесь."
            else:
                purpose = "login_email" if user.email_verified else "verify_email"
                try:
                    issue_email_code(user=user, purpose=purpose)
                except Exception as exc:  # noqa: BLE001
                    message = str(exc)
                    if _is_resend_wait_error(message):
                        info = message
                        code_sent = True
                    else:
                        error = message
                else:
                    info = f"Новый код отправлен на почту. {EMAIL_SPAM_HINT}"
                    code_sent = True
        else:
            user = _find_app_user_by_email(email)
            if not user:
                error = "Пользователь с такой почтой не найден. Сначала зарегистрируйтесь."
            else:
                purpose = "login_email" if user.email_verified else "verify_email"
                try:
                    issue_email_code(user=user, purpose=purpose)
                except Exception as exc:  # noqa: BLE001
                    message = str(exc)
                    if _is_resend_wait_error(message):
                        info = message
                        code_sent = True
                    else:
                        error = message
                else:
                    info = f"Код отправлен на почту. Введите его ниже. {EMAIL_SPAM_HINT}"
                    code_sent = True

    purpose = "verify_email"
    user = _find_app_user_by_email(email) if email else None
    if user and user.email_verified:
        purpose = "login_email"

    return render_template(
        "login_email.html",
        error=error,
        info=info,
        email=email,
        next_url=next_url,
        code_sent=code_sent,
        purpose=purpose,
    )


@main_bp.route("/verify-email", methods=["GET", "POST"])
def verify_email():
    email = (request.values.get("email") or "").strip().lower()
    purpose = (request.values.get("purpose") or "verify_email").strip()
    next_url = request.values.get("next") or url_for("main.index")
    error = ""
    info = ""

    if request.method == "POST":
        action = request.form.get("action") or "verify"
        user = _find_app_user_by_email(email)
        if not user:
            error = "Пользователь не найден."
        elif action == "resend":
            try:
                issue_email_code(user=user, purpose=purpose)
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                if _is_resend_wait_error(message):
                    info = message
                else:
                    error = message
            else:
                info = f"Новый код отправлен на почту. {EMAIL_SPAM_HINT}"
        else:
            code = (request.form.get("code") or "").strip()
            try:
                user = verify_email_code(email=email, code=code, purpose=purpose)
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            else:
                _login_app_user(user)
                return redirect(next_url)

    return render_template(
        "verify_email.html",
        email=email,
        purpose=purpose,
        next_url=next_url,
        error=error,
        info=info,
    )


@main_bp.post("/api/mobile/auth/request-code")
def mobile_auth_request_code_api():
    payload = request.get_json(silent=True) or {}
    login = str(payload.get("login") or "").strip().lower()
    if not login:
        return jsonify({"ok": False, "error": "Email or phone is required."}), 400
    if _looks_like_phone(login):
        return jsonify({"ok": False, "error": "SMS login is not enabled yet."}), 400
    if not _is_valid_email(login):
        return jsonify({"ok": False, "error": "Enter a valid email address."}), 400

    user = _find_app_user_by_email(login)
    if not user:
        user = AppUser(
            email=login,
            phone="",
            name=_build_mobile_display_name(login),
            consent_to_personal_data=False,
            email_verified=False,
        )
        db.session.add(user)
        db.session.commit()

    try:
        issue_email_code(user=user, purpose="mobile_login")
    except ValueError as exc:
        status_code = 429 if _is_resend_wait_error(str(exc)) else 400
        return jsonify({"ok": False, "error": str(exc)}), status_code

    ttl_seconds = max(60, int(current_app.config.get("EMAIL_VERIFICATION_CODE_TTL_MINUTES", 10)) * 60)
    resend_seconds = max(1, int(current_app.config.get("EMAIL_VERIFICATION_RESEND_INTERVAL_SECONDS", 60)))
    return jsonify(
        {
            "ok": True,
            "channel": "email",
            "masked_destination": _mask_email(login),
            "expires_in_seconds": ttl_seconds,
            "resend_in_seconds": resend_seconds,
            "purpose": "mobile_login",
        }
    )


@main_bp.post("/api/mobile/auth/verify-code")
def mobile_auth_verify_code_api():
    payload = request.get_json(silent=True) or {}
    login = str(payload.get("login") or "").strip().lower()
    code = str(payload.get("code") or "").strip()
    purpose = str(payload.get("purpose") or "mobile_login").strip() or "mobile_login"
    device_name = str(payload.get("device_name") or "").strip()

    if not login or not code:
        return jsonify({"ok": False, "error": "Login and code are required."}), 400
    if purpose != "mobile_login":
        return jsonify({"ok": False, "error": "Unsupported verification purpose."}), 400
    if _looks_like_phone(login):
        return jsonify({"ok": False, "error": "SMS login is not enabled yet."}), 400
    if not _is_valid_email(login):
        return jsonify({"ok": False, "error": "Enter a valid email address."}), 400

    try:
        user = verify_email_code(email=login, code=code, purpose=purpose)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    user = _ensure_user_uuid(user)
    if not user.email_verified:
        user.email_verified = True
        user.email_verified_at = datetime.utcnow()
        db.session.commit()

    tokens = _issue_mobile_tokens(user, device_name=device_name)
    return jsonify({"ok": True, **tokens, "user": _serialize_mobile_user(user)})


@main_bp.post("/api/mobile/auth/refresh")
def mobile_auth_refresh_api():
    payload = request.get_json(silent=True) or {}
    refresh_token = str(payload.get("refresh_token") or "").strip()
    if not refresh_token:
        return jsonify({"ok": False, "error": "Refresh token is required."}), 400

    token = _mobile_token_from_refresh_token(refresh_token)
    if not token:
        return jsonify({"ok": False, "error": "Refresh token is invalid or expired."}), 401

    rotated = _rotate_mobile_access_token(token)
    return jsonify({"ok": True, **rotated})


@main_bp.post("/api/mobile/auth/logout")
def mobile_auth_logout_api():
    payload = request.get_json(silent=True) or {}
    refresh_token = str(payload.get("refresh_token") or "").strip()
    if not refresh_token:
        return jsonify({"ok": False, "error": "Refresh token is required."}), 400

    token = _mobile_token_from_refresh_token(refresh_token)
    if token:
        token.revoked_at = datetime.utcnow()
        db.session.commit()
    return jsonify({"ok": True})


@main_bp.get("/api/mobile/me")
def mobile_me_api():
    user = _current_mobile_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    user = _ensure_user_uuid(user)
    return jsonify({"ok": True, "user": _serialize_mobile_user(user)})


@main_bp.get("/api/mobile/chats")
def mobile_chats_api():
    user = _current_mobile_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    user = _ensure_user_uuid(user)
    return jsonify({"ok": True, "items": _mobile_chat_list_items(user)})


@main_bp.get("/api/mobile/chats/<slug>/messages")
def mobile_chat_messages_api(slug: str):
    user = _current_mobile_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    user = _ensure_user_uuid(user)

    character = get_character(slug, include_inactive=False)
    if not character:
        return jsonify({"ok": False, "error": "Hero not found."}), 404
    serialized_character = _serialize_character(character)
    messages = _load_chat_messages(user, slug)
    items = [_serialize_chat_message(message) for message in messages]

    return jsonify(
        {
            "ok": True,
            "character": {
                "slug": serialized_character["slug"],
                "name": serialized_character["name"],
                "avatar_url": _mobile_asset_url(serialized_character.get("avatar_url")),
            },
            "items": items,
            "next_cursor": None,
        }
    )


@main_bp.post("/api/mobile/chats/<slug>/messages")
def mobile_chat_send_message_api(slug: str):
    user = _current_mobile_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    return _send_synced_chat_api(user_override=user, slug_override=slug)


def _list_user_calls(user_id: int) -> list[CallSession]:
    return (
        CallSession.query.filter_by(app_user_id=user_id)
        .order_by(CallSession.started_at.asc(), CallSession.id.asc())
        .all()
    )


@main_bp.get("/api/web/calls")
def web_call_history_api():
    user = _current_app_user()
    if not user:
        return jsonify({"ok": False, "error": "Нужно войти в мессенджер."}), 401
    if not user.email_verified:
        return jsonify({"ok": False, "error": "Подтвердите электронную почту."}), 403

    calls = _list_user_calls(user.id)
    items = []
    for call in calls:
        meta = call.meta_json or {}
        duration = (call.ended_at - call.started_at).total_seconds() if call.started_at and call.ended_at else 0
        transcript = [
            {"role": str(line.get("role") or "assistant"), "text": str(line.get("text") or "")}
            for line in (meta.get("conversation_log") or [])
            if isinstance(line, dict) and line.get("text")
        ]
        items.append({
            "id": call.id,
            "character_slug": call.character_slug,
            "character_name": meta.get("character_name") or call.character_slug,
            "started_at": call.started_at.isoformat() + "Z" if call.started_at else None,
            "duration": _format_call_duration(duration),
            "status": call.status,
            "transcript": transcript,
        })
    response = jsonify({"ok": True, "calls": items})
    response.headers["Cache-Control"] = "no-store"
    return response


@main_bp.get("/account")
def account():
    user = _current_app_user()
    if not user:
        return redirect(url_for("main.login_email", next=request.url))
    if not user.email_verified:
        return redirect(url_for("main.verify_email", email=user.email, purpose="verify_email", next=request.url))

    try:
        purchases = (
            SubscriptionPurchase.query.filter_by(app_user_id=user.id)
            .order_by(SubscriptionPurchase.created_at.desc(), SubscriptionPurchase.id.desc())
            .all()
        )
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        purchases = []

    _sync_pending_subscription_purchases(user)
    access_state = _app_user_access_state(user)
    pricing_plans = [_serialize_pricing_plan(plan) for plan in _list_pricing_plans(include_inactive=False)]
    channel_csrf = session.get(ACCOUNT_CHANNEL_CSRF_KEY)
    if not channel_csrf:
        channel_csrf = session[ACCOUNT_CHANNEL_CSRF_KEY] = secrets.token_urlsafe(32)

    return render_template(
        "account.html",
        current_user=user,
        purchases=purchases,
        open_plans=request.args.get("plans") == "1",
        remaining_trial_seconds=access_state["trial_remaining_seconds"],
        package_remaining_minutes=access_state["package_remaining_minutes"],
        cloudpayments_enabled=_cloudpayments_ready(),
        cloudpayments_public_id=current_app.config.get("CLOUDPAYMENTS_PUBLIC_ID", ""),
        current_subscription=access_state["current_subscription"],
        can_cancel_autorenew=bool(
            access_state["current_subscription"]
            and access_state["current_subscription"].get("kind") == "unlimited"
        ),
        can_resume_autorenew=bool(
            access_state["current_subscription"]
            and access_state["current_subscription"].get("kind") == "unlimited"
            and not access_state["current_subscription"].get("auto_renew_enabled")
            and (
                access_state["current_subscription"].get("cloudpayments_token")
                or access_state["current_subscription"].get("subscription_id")
            )
        ),
        pricing_plans=pricing_plans,
        channel_csrf=channel_csrf,
        channel_links={channel: build_bot_start_url(current_app, channel) for channel in ("telegram", "max")},
    ), 200, {"Cache-Control": "no-store"}


@main_bp.post("/account/channels/<any(telegram,max):channel>/<any(link,unlink):action>")
def account_update_channel(channel: str, action: str):
    user = _current_app_user()
    account_url = url_for("main.account")
    if not user:
        return redirect(url_for("main.login_email", next=account_url))
    if not user.email_verified:
        return redirect(url_for("main.verify_email", email=user.email, purpose="verify_email", next=account_url))
    csrf_token = session.get(ACCOUNT_CHANNEL_CSRF_KEY, "")
    if not csrf_token or not hmac.compare_digest(csrf_token.encode(), request.form.get("csrf_token", "").encode()):
        abort(400)
    if action == "link":
        if not build_bot_start_url(current_app, channel):
            abort(503)
        payload = issue_messenger_link(user, channel)
        if payload:
            return redirect(build_bot_start_url(current_app, channel, payload), code=303)
    else:
        unlink_account(user, channel)
    return redirect(url_for("main.account", _anchor="account-connections"), code=303)


@main_bp.post("/account/logout")
def account_logout():
    _logout_app_user()
    response = redirect(url_for("main.index"))
    clear_max_miniapp_session(response)
    return response


@main_bp.post("/api/account/subscription/checkout")
def subscription_checkout():
    user = _current_app_user()
    if not user:
        return jsonify({"ok": False, "error": "Нужно войти в личный кабинет."}), 401
    if not user.email_verified:
        return jsonify({"ok": False, "error": "Сначала подтвердите электронную почту."}), 403
    if not _cloudpayments_ready():
        return jsonify({"ok": False, "error": "Оплата временно недоступна."}), 503

    payload = request.get_json(silent=True) or {}
    plan_code = (payload.get("plan_code") or "").strip()
    plan = _get_pricing_plan(plan_code)
    if not plan or not plan.is_active:
        return jsonify({"ok": False, "error": "Тариф не найден или выключен."}), 404

    recurring_consent_required = plan.kind == "unlimited"
    legal_consent_accepted = bool(payload.get("legal_consent"))
    recurring_terms_accepted = bool(payload.get("recurring_terms_consent") or payload.get("recurring_consent"))
    if recurring_consent_required and not legal_consent_accepted:
        return jsonify({"ok": False, "error": "Для подписки нужно подтвердить согласие с правовыми документами."}), 400
    if recurring_consent_required and not recurring_terms_accepted:
        return jsonify({"ok": False, "error": "Для подписки нужно согласиться на условия автоматических продлений."}), 400

    offer_url = _absolute_url(current_app.config["PUBLIC_BASE_URL"], url_for("main.public_offer"))
    user_agreement_url = _absolute_url(current_app.config["PUBLIC_BASE_URL"], url_for("main.user_agreement"))
    privacy_policy_url = _absolute_url(current_app.config["PUBLIC_BASE_URL"], url_for("main.privacy_policy"))
    personal_data_consent_url = _absolute_url(current_app.config["PUBLIC_BASE_URL"], url_for("main.personal_data_consent"))
    consent_snapshot = {
        "required": recurring_consent_required,
        "accepted": legal_consent_accepted and recurring_terms_accepted,
        "accepted_at": datetime.utcnow().isoformat() if legal_consent_accepted and recurring_terms_accepted else None,
        "ip_address": _request_client_ip(),
        "user_agent": (request.headers.get("User-Agent") or "")[:500],
        "legal_consent": {
            "accepted": legal_consent_accepted,
            "text": "Подтверждаю согласие с Публичной офертой, Пользовательским соглашением, Политикой конфиденциальности и Согласием на обработку персональных данных",
            "offer_url": offer_url,
            "user_agreement_url": user_agreement_url,
            "privacy_policy_url": privacy_policy_url,
            "personal_data_consent_url": personal_data_consent_url,
        },
        "recurring_terms_consent": {
            "accepted": recurring_terms_accepted,
            "text": "Даю согласие на автоматические списания с периодичностью выбранной подписки до ее отмены",
            "offer_url": offer_url,
        },
        "offer_url": offer_url,
        "plan_code": plan.code,
        "plan_name": plan.name,
        "plan_kind": plan.kind,
        "period_days": plan.period_days,
        "amount": float(plan.price or 0),
        "currency": plan.currency,
    }

    recurrent_payload = _plan_recurrent_payload(plan)
    invoice_id = f"sub-{user.id}-{uuid.uuid4().hex[:12]}"
    purchase = SubscriptionPurchase(
        app_user_id=user.id,
        invoice_id=invoice_id,
        plan_code=plan.code,
        plan_name=plan.name,
        amount=plan.price,
        currency=plan.currency,
        status="created",
        recurring_interval="Day" if plan.kind == "unlimited" and plan.period_days else None,
        recurring_period=int(plan.period_days) if plan.kind == "unlimited" and plan.period_days else None,
        provider_payload_json={
            "kind": "cloudpayments_widget",
            "created_at": datetime.utcnow().isoformat(),
            "pricing_plan": _serialize_pricing_plan(plan),
            "recurrent": recurrent_payload,
            "autopay_consent": consent_snapshot,
            "autopay_consent_history": [consent_snapshot] if legal_consent_accepted and recurring_terms_accepted else [],
        },
    )
    db.session.add(purchase)
    db.session.commit()

    checkout_payload = {
        "publicId": current_app.config.get("CLOUDPAYMENTS_PUBLIC_ID", ""),
        "description": plan.name,
        "amount": float(plan.price),
        "currency": plan.currency,
        "accountId": str(user.id),
        "invoiceId": invoice_id,
        "email": user.email,
        "skin": "modern",
        "data": {
            "plan_code": plan.code,
            "app_user_id": user.id,
            "phone": user.phone,
            "name": user.name,
        },
    }
    if recurrent_payload:
        checkout_payload["recurrent"] = recurrent_payload

    return jsonify({"ok": True, "checkout": checkout_payload, "purchase": _serialize_subscription_purchase(purchase)})


@main_bp.post("/api/account/subscription/confirm")
def subscription_confirm():
    user = _current_app_user()
    if not user:
        return jsonify({"ok": False, "error": "Нужно войти в личный кабинет."}), 401

    payload = request.get_json(silent=True) or {}
    invoice_id = (payload.get("invoiceId") or "").strip()
    if not invoice_id:
        return jsonify({"ok": False, "error": "Не передан номер счёта."}), 400

    purchase = SubscriptionPurchase.query.filter_by(app_user_id=user.id, invoice_id=invoice_id).first()
    if not purchase:
        return jsonify({"ok": False, "error": "Платёж не найден."}), 404

    try:
        payment = find_payment(invoice_id)
    except Exception as exc:  # noqa: BLE001
        purchase.status = "verification_error"
        purchase.provider_payload_json = {
            **dict(purchase.provider_payload_json or {}),
            "verification_error": str(exc),
            "verified_at": datetime.utcnow().isoformat(),
        }
        db.session.commit()
        return jsonify({"ok": False, "error": str(exc)}), 502

    _apply_cloudpayments_payment_state(purchase, payment)

    db.session.commit()
    return jsonify({"ok": True, "purchase": _serialize_subscription_purchase(purchase)})


@main_bp.post("/api/account/subscription/cancel")
def subscription_cancel():
    user = _current_app_user()
    if not user:
        return jsonify({"ok": False, "error": "Нужно войти в личный кабинет."}), 401

    access_state = _app_user_access_state(user)
    current_subscription = access_state.get("current_subscription") or {}
    purchase_id = current_subscription.get("purchase_id")
    subscription_id = str(current_subscription.get("subscription_id") or "").strip()
    if not purchase_id:
        return jsonify({"ok": False, "error": "Активная подписка с автопродлением не найдена."}), 404

    if subscription_id:
        try:
            cancel_cloudpayments_subscription(subscription_id)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 502

    canceled_at = datetime.utcnow()
    purchase = SubscriptionPurchase.query.filter_by(id=purchase_id, app_user_id=user.id).first()
    if not purchase:
        return jsonify({"ok": False, "error": "Активная подписка с автопродлением не найдена."}), 404

    purchase.subscription_status = "Canceled"
    purchase.canceled_at = canceled_at
    purchase.next_transaction_at = None
    purchase.provider_payload_json = _merge_provider_payload(
        _append_subscription_action(
            purchase.provider_payload_json,
            action="cancel_auto_renew",
            actor="user",
            purchase=purchase,
            details={"source": "account"},
        ),
        canceled_via="account",
        canceled_at=canceled_at.isoformat(),
    )

    db.session.commit()
    return jsonify(
        {
            "ok": True,
            "message": "Автопродление отключено. Подписка останется активной до конца оплаченного периода.",
        }
    )


@main_bp.post("/api/account/subscription/resume")
def subscription_resume():
    user = _current_app_user()
    if not user:
        return jsonify({"ok": False, "error": "Нужно войти в личный кабинет."}), 401

    access_state = _app_user_access_state(user)
    current_subscription = access_state.get("current_subscription") or {}
    purchase_id = current_subscription.get("purchase_id")
    if not purchase_id:
        return jsonify({"ok": False, "error": "Подходящая подписка для автопродления не найдена."}), 404

    purchase = SubscriptionPurchase.query.filter_by(id=purchase_id, app_user_id=user.id).first()
    if not purchase:
        return jsonify({"ok": False, "error": "Подходящая подписка для автопродления не найдена."}), 404
    if not purchase.cloudpayments_token and not purchase.cloudpayments_subscription_id:
        return jsonify({"ok": False, "error": "Для этой подписки не найден источник автосписания."}), 400

    next_transaction_at = current_subscription.get("expires_at")
    if next_transaction_at is None and purchase.paid_at and purchase.recurring_period:
        next_transaction_at = purchase.paid_at + timedelta(days=int(purchase.recurring_period))

    purchase.subscription_status = "Active"
    purchase.canceled_at = None
    purchase.next_transaction_at = next_transaction_at
    purchase.provider_payload_json = _merge_provider_payload(
        _append_subscription_action(
            purchase.provider_payload_json,
            action="resume_auto_renew",
            actor="user",
            purchase=purchase,
            details={"source": "account"},
        ),
        resumed_via="account",
        resumed_at=datetime.utcnow().isoformat(),
    )
    db.session.commit()
    return jsonify(
        {
            "ok": True,
            "message": "Автопродление снова включено. Следующее списание запланировано на конец текущего периода.",
        }
    )


@main_bp.post("/payments/cloudpayments/pay")
@main_bp.post("/api/cloudpayments/webhooks/pay")
def cloudpayments_pay_webhook():
    if not _verify_cloudpayments_notification():
        return _cloudpayments_json_code(13, status=403)

    payload = _cloudpayments_notification_payload()
    purchase = _record_cloudpayments_payment(payload, mark_paid=True)
    if purchase is None:
        return _cloudpayments_json_code()

    db.session.commit()
    return _cloudpayments_json_code()


@main_bp.post("/payments/cloudpayments/fail")
@main_bp.post("/api/cloudpayments/webhooks/fail")
def cloudpayments_fail_webhook():
    if not _verify_cloudpayments_notification():
        return _cloudpayments_json_code(13, status=403)

    payload = _cloudpayments_notification_payload()
    purchase = _record_cloudpayments_payment(payload, mark_paid=False)
    if purchase is None:
        return _cloudpayments_json_code()

    db.session.commit()
    return _cloudpayments_json_code()


@main_bp.post("/payments/cloudpayments/recurrent")
@main_bp.post("/api/cloudpayments/webhooks/recurrent")
def cloudpayments_recurrent_webhook():
    if not _verify_cloudpayments_notification():
        return _cloudpayments_json_code(13, status=403)

    payload = _cloudpayments_notification_payload()
    _update_cloudpayments_subscription_state(payload)
    db.session.commit()
    return _cloudpayments_json_code()


def _absolute_url(base_url: str, target: str) -> str:
    clean_target = (target or "").strip()
    if clean_target.startswith(("http://", "https://")):
        return clean_target
    return f"{base_url}/{clean_target.lstrip('/')}"


@main_bp.get("/miniapp/heroes")
@_admin_required(view_mode="html")
def heroes_miniapp():
    return redirect(url_for("main.admin_heroes"))


@main_bp.get("/admin/heroes")
@_admin_required(view_mode="html")
def admin_heroes():
    heroes = list_characters(include_inactive=True)
    context = {
        "heroes": _serialize_characters(heroes),
        "voice_options": _voice_options(),
        "realtime_model_options": REALTIME_MODEL_OPTIONS,
        "transcription_model_options": TRANSCRIPTION_MODEL_OPTIONS,
        "noise_reduction_options": NOISE_REDUCTION_OPTIONS,
        "elevenlabs_llm_options": _elevenlabs_llm_options(),
        "elevenlabs_turn_eagerness_options": _elevenlabs_turn_eagerness_options(),
        "realtime_provider": _realtime_provider(),
        "runtime_diagnostics": _build_runtime_diagnostics(heroes),
    }
    return render_template("heroes.html", initial_state=json.dumps(context, ensure_ascii=False), admin_section="heroes")


@main_bp.route("/admin/chat-bots", methods=["GET", "POST"])
@_admin_required(view_mode="html")
def admin_chat_bots():
    bot_settings = {platform: db.session.get(model, 1) for platform, model in BOT_SETTINGS.items()}
    forms = {
        platform: {
            "hero": str(settings.hero_id) if settings and settings.hero_id else "",
            "model": (settings.model or "") if settings else "",
        }
        for platform, settings in bot_settings.items()
    }
    csrf_token = session.get("admin_chat_bots_csrf")
    if not csrf_token:
        csrf_token = session["admin_chat_bots_csrf"] = secrets.token_urlsafe(32)
    errors = {}
    if request.method == "POST":
        if not hmac.compare_digest(csrf_token.encode(), request.form.get("csrf_token", "").encode()):
            abort(400)
        platform = request.form.get("platform", "max")
        if platform not in BOT_SETTINGS:
            abort(400)
        settings_model = BOT_SETTINGS[platform]
        settings = bot_settings[platform]
        selected_hero = request.form.get("hero_id", "").strip()
        selected_model = request.form.get("model", "").strip()
        forms[platform] = {"hero": selected_hero, "model": selected_model}
        hero = None
        if re.fullmatch(r"[1-9][0-9]{0,9}", selected_hero) and int(selected_hero) <= 2147483647:
            hero = db.session.get(Hero, int(selected_hero))
        if selected_hero and (not hero or not hero.is_active):
            errors[platform] = "Выберите активного персонажа."
        elif selected_model and (
            not re.fullmatch(r"[a-zA-Z0-9._:-]{1,200}", selected_model) or not supports_text_chat(selected_model)
        ):
            errors[platform] = "Выберите модель OpenAI для текстового чата."
        if not errors:
            hero_id = hero.id if hero else None
            model = selected_model or None
            if settings:
                settings.hero_id, settings.model = hero_id, model
            else:
                db.session.add(settings_model(id=1, hero_id=hero_id, model=model))
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                settings = db.session.get(settings_model, 1)
                if settings is None:
                    raise
                settings.hero_id, settings.model = hero_id, model
                db.session.commit()
            return redirect(url_for("main.admin_chat_bots", saved=platform))
    return render_template(
        "admin_chat_bots.html", admin_section="chat_bots",
        heroes=Hero.query.filter_by(is_active=True).order_by(Hero.sort_order, Hero.id).all(),
        forms=forms, bot_labels=BOT_LABELS, csrf_token=csrf_token,
        saved=request.args.get("saved"), errors=errors,
    ), 400 if errors else 200


@main_bp.route("/admin/pricing-plans", methods=["GET", "POST"])
@_admin_required(view_mode="html")
def admin_pricing_plans():
    csrf_token = session.get("admin_trial_settings_csrf")
    if not csrf_token:
        csrf_token = session["admin_trial_settings_csrf"] = secrets.token_urlsafe(32)
    trial_minutes = initial_trial_minutes(_trial_calls_limit())
    error = None
    if request.method == "POST":
        if not hmac.compare_digest(csrf_token.encode(), request.form.get("csrf_token", "").encode()):
            abort(400)
        raw_minutes = request.form.get("trial_minutes", "").strip()
        if not re.fullmatch(r"[0-9]{1,5}", raw_minutes) or int(raw_minutes) > MAX_TRIAL_MINUTES:
            error = f"Укажите целое число от 0 до {MAX_TRIAL_MINUTES}."
        else:
            new_minutes = int(raw_minutes)
            if new_minutes != trial_minutes:
                db.session.add(TrialMinuteDefault(minutes=new_minutes))
                db.session.commit()
            return redirect(url_for("main.admin_pricing_plans", trial_saved=1))
    context = {
        "pricing_plans": [_serialize_pricing_plan(plan) for plan in _list_pricing_plans(include_inactive=True)],
        "pricing_plan_kind_options": _pricing_plan_kind_options(),
        "heroes": [],
        "voice_options": [],
        "realtime_model_options": [],
        "transcription_model_options": [],
        "noise_reduction_options": [],
        "elevenlabs_turn_eagerness_options": [],
    }
    return render_template(
        "pricing_plans.html", initial_state=json.dumps(context, ensure_ascii=False), admin_section="pricing_plans",
        trial_minutes=trial_minutes, max_trial_minutes=MAX_TRIAL_MINUTES, trial_csrf_token=csrf_token,
        trial_error=error, trial_saved=request.args.get("trial_saved") == "1",
    ), 400 if error else 200


@main_bp.get("/admin/users")
@_admin_required(view_mode="html")
def admin_users():
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1

    try:
        per_page = int(request.args.get("per_page", 50))
    except (TypeError, ValueError):
        per_page = 50
    per_page = min(max(per_page, 1), 200)

    columns = [
        ("id", "ID"), ("name", "Имя"), ("email", "Email"), ("phone", "Телефон"),
        ("email_verified", "Подтв. почта"), ("telegram", "Telegram"), ("max", "MAX"),
        ("trial_calls_tried", "Пробовали тестовые созвоны"), ("has_paid", "Оплачивали подписку"),
        ("subscription_status", "Текущий статус подписки"), ("created_at", "Создан"),
    ]
    sort = request.args.get("sort", "created_at")
    if sort not in dict(columns):
        sort = "created_at"
    direction = request.args.get("direction", "desc")
    if direction not in {"asc", "desc"}:
        direction = "desc"
    users = AppUser.query.all()
    summaries = build_admin_user_summaries(users, trial_minutes_limit=_trial_calls_limit())

    def sort_value(user):
        if sort in {"trial_calls_tried", "has_paid", "subscription_status"}:
            return summaries[user.id][sort]
        if sort == "telegram":
            return (user.telegram_user_id or 0, (user.telegram_username or "").casefold())
        if sort == "max":
            return user.max_user_id or 0
        value = getattr(user, sort)
        return value.casefold() if isinstance(value, str) else value

    users.sort(key=lambda user: (sort_value(user), user.id), reverse=direction == "desc")
    total_users = len(users)
    total_pages = (total_users + per_page - 1) // per_page if total_users else 1
    if page > total_pages:
        page = total_pages

    users = users[(page - 1) * per_page:page * per_page]
    return render_template(
        "admin_users.html",
        users=users,
        summaries=summaries,
        columns=columns,
        sort=sort,
        direction=direction,
        admin_section="users",
        page=page,
        per_page=per_page,
        total_users=total_users,
        total_pages=total_pages,
    )


@main_bp.get("/max/miniapp/heroes")
def max_heroes_miniapp():
    return heroes_miniapp()


@main_bp.get("/miniapp/voices")
def voices_miniapp():
    library = build_voice_library_payload()
    return render_template("voices.html", library=library)


@main_bp.get("/max/miniapp/voices")
def max_voices_miniapp():
    return voices_miniapp()


@main_bp.get("/api/heroes")
@_admin_required()
def heroes_api():
    heroes = list_characters(include_inactive=True)
    return jsonify(
        {
            "items": _serialize_characters(heroes),
            "pricing_plans": [_serialize_pricing_plan(plan) for plan in _list_pricing_plans(include_inactive=True)],
            "pricing_plan_kind_options": _pricing_plan_kind_options(),
            "voice_options": _voice_options(),
            "realtime_model_options": REALTIME_MODEL_OPTIONS,
            "transcription_model_options": TRANSCRIPTION_MODEL_OPTIONS,
            "noise_reduction_options": NOISE_REDUCTION_OPTIONS,
            "elevenlabs_llm_options": _elevenlabs_llm_options(),
            "elevenlabs_turn_eagerness_options": _elevenlabs_turn_eagerness_options(),
            "realtime_provider": _realtime_provider(),
            "runtime_diagnostics": _build_runtime_diagnostics(heroes),
        }
    )


@main_bp.get("/api/openai/models")
@_admin_required()
def openai_models_api():
    api_key = current_app.config.get("OPENAI_API_KEY") or ""
    if not api_key:
        return jsonify({"ok": False, "error": "Ключ OpenAI не настроен."}), 503
    try:
        items = list_openai_models(api_key=api_key)
    except Exception as exc:  # noqa: BLE001
        current_app.logger.warning("OpenAI model list failed: %s", type(exc).__name__)
        return jsonify({"ok": False, "error": "Не удалось загрузить модели OpenAI. Попробуйте ещё раз."}), 502
    return jsonify({"ok": True, "items": items, "default_model": current_app.config["OPENAI_CHAT_MODEL"]})


@main_bp.post("/api/heroes")
@_admin_required()
def create_hero_api():
    payload = request.get_json(silent=True) or {}
    model = str(payload.get("text_chat_model") or "").strip()
    if model and (len(model) > 200 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", model) or not supports_text_chat(model)):
        return jsonify({"ok": False, "error": "Выберите текстовую модель OpenAI."}), 400
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Hero name is required."}), 400

    settings = normalize_realtime_settings({
        key: payload.get(key) for key in ("provider", "text_chat_model", "yandex_voice", "show_in_max", "show_in_telegram")
    })
    provider = settings.get("provider") or _realtime_provider()
    elevenlabs_voice_id = str(payload.get("elevenlabs_voice_id") or "").strip()
    if provider == "elevenlabs" and (
        not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", elevenlabs_voice_id)
        or any(option["value"] == elevenlabs_voice_id for option in OPENAI_VOICE_OPTIONS)
    ):
        return jsonify({"ok": False, "error": "Выберите голос ElevenLabs перед созданием персонажа."}), 400

    slug = _build_unique_slug((payload.get("slug") or name).strip())
    hero = Hero(
        slug=slug,
        name=name,
        description=(payload.get("description") or "").strip(),
        emoji=(payload.get("emoji") or "AI").strip()[:16] or "AI",
        voice=(payload.get("voice") or "alloy").strip() or "alloy",
        elevenlabs_voice_id=elevenlabs_voice_id or None,
        greeting_prompt=DEFAULT_GREETING_PROMPT,
        sort_order=_next_hero_sort_order(),
        is_active=_coerce_bool(payload.get("is_active", True), default=True),
        realtime_settings_json=settings,
    )
    db.session.add(hero)
    try:
        db.session.flush()
        agent_created = False
        agent_id = ""
        if _hero_provider(_serialize_character_from_model(hero)) == "elevenlabs":
            agent_id = _create_and_store_elevenlabs_agent_for_hero(hero)
            agent_created = bool(agent_id)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        return jsonify({"ok": False, "error": f"Не удалось создать ElevenLabs агента: {exc}"}), 502

    return jsonify(
        {
            "ok": True,
            "hero": _serialize_character_from_model(hero),
            "agent_created": agent_created,
            "agent_id": agent_id or None,
        }
    )


@main_bp.post("/api/pricing-plans")
@_admin_required()
def create_pricing_plan_api():
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Название тарифа обязательно."}), 400

    code = _build_unique_pricing_plan_code((payload.get("code") or name).strip())
    plan = PricingPlan(
        code=code,
        name=name,
        description="",
        kind="call_package",
        price=Decimal("1.00"),
        currency="RUB",
        sort_order=_next_pricing_plan_sort_order(),
        is_active=_coerce_bool(payload.get("is_active", True), default=True),
    )

    try:
        _apply_pricing_plan_payload(
            plan,
            {
                "name": name,
                "description": payload.get("description"),
                "kind": payload.get("kind") or "call_package",
                "price": payload.get("price") or "99",
                "currency": payload.get("currency") or "RUB",
                "minutes_included": payload.get("minutes_included") or "15",
                "period_days": payload.get("period_days") or "30",
                "is_active": payload.get("is_active", True),
            },
        )
    except (ValueError, ArithmeticError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    db.session.add(plan)
    db.session.commit()
    return jsonify({"ok": True, "pricing_plan": _serialize_pricing_plan(plan)})


@main_bp.patch("/api/heroes/<slug>")
@_admin_required()
def update_hero_api(slug: str):
    hero = _get_hero_model(slug)
    if not hero:
        return jsonify({"ok": False, "error": "Hero not found."}), 404

    original_slug = hero.slug
    payload = request.get_json(silent=True) or {}
    model = str(payload.get("text_chat_model") or "").strip()
    if model and (len(model) > 200 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", model) or not supports_text_chat(model)):
        return jsonify({"ok": False, "error": "Выберите текстовую модель OpenAI."}), 400
    if "slug" in payload:
        requested_slug = _normalize_slug_value(payload.get("slug"))
        if not requested_slug:
            return jsonify({"ok": False, "error": "Slug can contain only latin letters, numbers and hyphen."}), 400
        if requested_slug != hero.slug and _get_hero_model(requested_slug):
            return jsonify({"ok": False, "error": "Slug is already in use."}), 400
        hero.slug = requested_slug
    if "name" in payload:
        hero.name = (payload.get("name") or hero.name or "").strip() or hero.name
    if "emoji" in payload:
        hero.emoji = (payload.get("emoji") or hero.emoji or "AI").strip()[:16] or hero.emoji or "AI"
    if "description" in payload:
        hero.description = (payload.get("description") or "").strip()
    if "voice" in payload:
        hero.voice = (payload.get("voice") or hero.voice or "alloy").strip() or hero.voice or "alloy"
    if "elevenlabs_voice_id" in payload:
        hero.elevenlabs_voice_id = (payload.get("elevenlabs_voice_id") or "").strip() or None
    if "elevenlabs_first_message" in payload:
        hero.elevenlabs_first_message = (payload.get("elevenlabs_first_message") or "").strip() or None
    if "system_prompt" in payload:
        hero.system_prompt = (payload.get("system_prompt") or "").strip() or None
    if "greeting_prompt" in payload:
        hero.greeting_prompt = (payload.get("greeting_prompt") or "").strip() or None
    if "is_active" in payload:
        hero.is_active = _coerce_bool(payload.get("is_active"), default=hero.is_active)

    realtime_settings = normalize_realtime_settings(hero.realtime_settings_json)
    realtime_field_map = {
        "show_in_max": "show_in_max",
        "show_in_telegram": "show_in_telegram",
        "text_chat_model": "text_chat_model",
        "provider": "provider",
        "realtime_model": "model",
        "input_transcription_model": "input_transcription_model",
        "input_transcription_language": "input_transcription_language",
        "input_transcription_prompt": "input_transcription_prompt",
        "noise_reduction_type": "noise_reduction_type",
        "max_output_tokens": "max_output_tokens",
        "output_audio_format": "output_audio_format",
        "output_audio_speed": "output_audio_speed",
        "mobile_output_gain": "mobile_output_gain",
        "desktop_output_gain": "desktop_output_gain",
        "instructions_override": "instructions_override",
        "yandex_voice": "yandex_voice",
        "yandex_role": "yandex_role",
        "elevenlabs_agent_id": "elevenlabs_agent_id",
        "elevenlabs_llm": "elevenlabs_llm",
        "elevenlabs_turn_eagerness": "elevenlabs_turn_eagerness",
    }
    for payload_key, settings_key in realtime_field_map.items():
        if payload_key not in payload:
            continue
        normalized_fragment = normalize_realtime_settings({settings_key: payload.get(payload_key)})
        if settings_key in normalized_fragment:
            realtime_settings[settings_key] = normalized_fragment[settings_key]
        else:
            realtime_settings.pop(settings_key, None)

    hero.realtime_settings_json = realtime_settings or None
    if hero.slug != original_slug:
        try:
            _rename_hero_uploads(original_slug, hero.slug)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        hero.avatar_path = _replace_hero_upload_slug(hero.avatar_path, old_slug=original_slug, new_slug=hero.slug)
        hero.knowledge_file_path = _replace_hero_upload_slug(
            hero.knowledge_file_path, old_slug=original_slug, new_slug=hero.slug
        )

    db.session.commit()
    return jsonify({"ok": True, "hero": _serialize_character_from_model(hero)})


@main_bp.post("/api/heroes/<slug>/test-agent")
@_admin_required()
def test_hero_agent_api(slug: str):
    character = get_character(slug, include_inactive=True)
    if not character:
        return jsonify({"ok": False, "error": "Hero not found."}), 404
    if _hero_provider(character) != "elevenlabs":
        return jsonify({"ok": False, "error": "Test agent is only available for ElevenLabs provider."}), 400

    diagnostics = _run_elevenlabs_smoke_test(character)
    return jsonify({"ok": True, "diagnostics": diagnostics})


@main_bp.post("/api/heroes/<slug>/create-agent")
@_admin_required()
def create_hero_agent_api(slug: str):
    hero = _get_hero_model(slug)
    if not hero:
        return jsonify({"ok": False, "error": "Hero not found."}), 404
    if _hero_provider(_serialize_character_from_model(hero)) != "elevenlabs":
        return jsonify({"ok": False, "error": "Create agent is only available for ElevenLabs provider."}), 400

    character = _serialize_character_from_model(hero)
    realtime_settings = normalize_realtime_settings(hero.realtime_settings_json)
    existing_agent_id = str(realtime_settings.get("elevenlabs_agent_id") or "").strip()
    api_key = (current_app.config.get("ELEVEN_LABS_API_KEY") or "").strip()

    if existing_agent_id:
        try:
            agent_payload = _build_elevenlabs_agent_payload(character)
            update_agent(
                agent_id=existing_agent_id,
                conversation_config=agent_payload["conversation_config"],
                name=str(agent_payload["name"]),
                api_key=api_key,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"Не удалось обновить агента ElevenLabs: {exc}"}), 502

        updated_character = _serialize_character_from_model(hero)
        diagnostics = _run_elevenlabs_smoke_test(updated_character)
        return jsonify(
            {
                "ok": True,
                "created": False,
                "updated": True,
                "agent_id": existing_agent_id,
                "hero": updated_character,
                "diagnostics": diagnostics,
            }
        )

    try:
        agent_id = _create_and_store_elevenlabs_agent_for_hero(hero)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Не удалось создать агента ElevenLabs: {exc}"}), 502

    db.session.commit()

    updated_character = _serialize_character_from_model(hero)
    diagnostics = _run_elevenlabs_smoke_test(updated_character)
    return jsonify(
        {
            "ok": True,
            "created": True,
            "updated": False,
            "agent_id": agent_id,
            "hero": updated_character,
            "diagnostics": diagnostics,
        }
    )


@main_bp.patch("/api/pricing-plans/<code>")
@_admin_required()
def update_pricing_plan_api(code: str):
    plan = _get_pricing_plan(code)
    if not plan:
        return jsonify({"ok": False, "error": "Тариф не найден."}), 404

    payload = request.get_json(silent=True) or {}
    try:
        _apply_pricing_plan_payload(plan, payload)
    except (ValueError, ArithmeticError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    db.session.commit()
    return jsonify({"ok": True, "pricing_plan": _serialize_pricing_plan(plan)})


@main_bp.delete("/api/heroes/<slug>")
@_admin_required()
def delete_hero_api(slug: str):
    hero = _get_hero_model(slug)
    if not hero:
        return jsonify({"ok": False, "error": "Hero not found."}), 404

    _delete_hero_uploads(slug)
    db.session.delete(hero)
    db.session.commit()
    return jsonify({"ok": True, "deleted_slug": slug})


@main_bp.delete("/api/pricing-plans/<code>")
@_admin_required()
def delete_pricing_plan_api(code: str):
    plan = _get_pricing_plan(code)
    if not plan:
        return jsonify({"ok": False, "error": "Тариф не найден."}), 404

    db.session.delete(plan)
    db.session.commit()
    return jsonify({"ok": True, "deleted_code": code})


@main_bp.post("/api/heroes/<slug>/knowledge")
@_admin_required()
def upload_hero_knowledge_api(slug: str):
    hero = _get_hero_model(slug)
    if not hero:
        return jsonify({"ok": False, "error": "Hero not found."}), 404

    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"ok": False, "error": "Knowledge file is required."}), 400

    original_filename = uploaded.filename
    suffix = Path(original_filename).suffix.lower()
    if suffix not in TEXT_FILE_EXTENSIONS:
        return jsonify({"ok": False, "error": "Use a text file: txt, md, json, csv, yaml."}), 400

    filename = _safe_uploaded_name(original_filename, suffix)

    raw_bytes = uploaded.read()
    if not raw_bytes:
        return jsonify({"ok": False, "error": "The uploaded file is empty."}), 400

    knowledge_text = raw_bytes.decode("utf-8", errors="ignore").strip()
    if not knowledge_text:
        return jsonify({"ok": False, "error": "The uploaded file does not contain readable text."}), 400

    relative_path = _save_uploaded_file(slug, "knowledge", filename, raw_bytes)
    hero.knowledge_file_name = filename
    hero.knowledge_file_path = relative_path
    hero.knowledge_text = knowledge_text
    db.session.commit()

    return jsonify({"ok": True, "hero": _serialize_character_from_model(hero)})


@main_bp.post("/api/heroes/<slug>/avatar")
@_admin_required()
def upload_hero_avatar_api(slug: str):
    hero = _get_hero_model(slug)
    if not hero:
        return jsonify({"ok": False, "error": "Hero not found."}), 404

    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"ok": False, "error": "Avatar image is required."}), 400

    original_filename = uploaded.filename
    suffix = Path(original_filename).suffix.lower()
    if suffix not in IMAGE_FILE_EXTENSIONS:
        return jsonify({"ok": False, "error": "Use an image: jpg, jpeg, png, webp, gif."}), 400

    filename = _safe_uploaded_name(original_filename, suffix)

    raw_bytes = uploaded.read()
    if not raw_bytes:
        return jsonify({"ok": False, "error": "The uploaded image is empty."}), 400

    relative_path = _save_avatar_image(slug, filename, raw_bytes)
    hero.avatar_path = relative_path
    db.session.commit()

    return jsonify({"ok": True, "hero": _serialize_character_from_model(hero)})


@main_bp.get("/api/voices")
def voices_api():
    return jsonify(build_voice_library_payload())


@main_bp.post("/api/voices/create-consent")
def create_voice_consent_api():
    payload = request.get_json(silent=True) or {}
    voice_name = (payload.get("name") or "").strip()
    if not voice_name:
        return jsonify({"ok": False, "error": "Voice folder name is required."}), 400

    directory = _find_voice_directory(voice_name)
    if not directory:
        return jsonify({"ok": False, "error": "Voice folder not found."}), 404

    sample = pick_voice_sample(directory)
    if not sample:
        return jsonify({"ok": False, "error": "No supported audio sample found in this folder."}), 400

    try:
        consent = create_voice_consent(
            name=directory.name,
            language=current_app.config["OPENAI_VOICE_CONSENT_LANGUAGE"],
            recording_path=sample,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify({"ok": True, "consent": consent})


@main_bp.post("/api/voices/convert-wav")
def convert_voice_to_wav_api():
    payload = request.get_json(silent=True) or {}
    voice_name = (payload.get("name") or "").strip()
    if not voice_name:
        return jsonify({"ok": False, "error": "Voice folder name is required."}), 400

    directory = _find_voice_directory(voice_name)
    if not directory:
        return jsonify({"ok": False, "error": "Voice folder not found."}), 404

    try:
        result = convert_voice_sample_to_wav(directory)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify({"ok": True, "result": result})


@main_bp.post("/api/voices/create-voice")
def create_custom_voice_api():
    payload = request.get_json(silent=True) or {}
    voice_name = (payload.get("name") or "").strip()
    if not voice_name:
        return jsonify({"ok": False, "error": "Voice folder name is required."}), 400

    directory = _find_voice_directory(voice_name)
    if not directory:
        return jsonify({"ok": False, "error": "Voice folder not found."}), 404

    sample = pick_voice_sample(directory)
    if not sample:
        return jsonify({"ok": False, "error": "No supported audio sample found in this folder."}), 400

    library = build_voice_library_payload()
    entry = next((item for item in library["items"] if item["name"] == directory.name), None)
    consent = entry.get("consent") if entry else None
    if not consent:
        return jsonify({"ok": False, "error": "Matching consent not found. Create consent first."}), 400

    try:
        voice = create_custom_voice(
            name=directory.name,
            consent_id=consent["id"],
            audio_sample_path=sample,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify({"ok": True, "voice": voice, "consent": consent})


@main_bp.post("/api/voices/preview")
@_admin_required()
def preview_voice_api() -> Response:
    payload = request.get_json(silent=True) or {}
    voice = (payload.get("voice") or "").strip()
    text = (payload.get("text") or "").strip()
    provider = str(payload.get("provider") or _realtime_provider()).strip().lower() or "openai"
    if not voice:
        return jsonify({"ok": False, "error": "Voice is required."}), 400

    if not text:
        text = "Привет. Я буду говорить именно этим голосом. Если тебе нравится, давай оставим его для персонажа."

    try:
        if provider == "elevenlabs":
            speed = None
            hero = Hero.query.filter_by(elevenlabs_voice_id=voice).first()
            if hero and isinstance(hero.realtime_settings_json, dict):
                speed = hero.realtime_settings_json.get("output_audio_speed")
            audio_bytes = generate_elevenlabs_speech_preview(text=text, voice=voice, speed=speed)
        else:
            audio_bytes = generate_speech_preview(text=text, voice=voice)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400

    return Response(audio_bytes, mimetype="audio/mpeg")


@main_bp.post("/api/call-sessions/start")
def start_call_session_api():
    browser_user = _current_app_user()
    app_user = browser_user or _current_mobile_user()
    if not app_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    payload = request.get_json(silent=True) or {}
    slug = str(payload.get("character_slug") or "").strip()
    started_from = str(payload.get("started_from") or "web").strip() or "web"
    character = get_character(slug, include_inactive=False)
    if not character:
        return jsonify({"ok": False, "error": "Hero not found."}), 404

    corporate_page_id = payload.get("corporate_page_id")
    if started_from == "max-miniapp" and (
        not browser_user or corporate_page_id is not None or not _shown_in_max(character)
    ):
        return jsonify({"ok": False, "error": "Звонок этому персонажу недоступен в MAX."}), 403
    if started_from == "telegram-miniapp" and not shown_in_telegram(character):
        return jsonify({"ok": False, "error": "Звонок этому персонажу недоступен в Telegram."}), 403
    if corporate_page_id is not None:
        from .corporate import corporate_access
        if type(corporate_page_id) is not int or not corporate_access(app_user, corporate_page_id, slug):
            return jsonify({"ok": False, "error": "Нет доступа к корпоративной странице."}), 403
    elif not _app_user_ready_for_calls(app_user):
        return jsonify({"ok": False, "error": "Email verification required."}), 403
    call_budget_seconds = None
    if corporate_page_id is None:
        access_state = _app_user_access_state(app_user)
        if not access_state["has_call_access"]:
            return jsonify({"ok": False, "code": "minutes_exhausted",
                            "error": "Доступные минуты исчерпаны. Выберите тариф, чтобы продолжить звонить."}), 403
        call_budget_seconds = access_state["call_budget_seconds"]

    corporate_instructions = ""
    if corporate_page_id is not None:
        corporate_instructions = db.session.get(CorporatePage, corporate_page_id).call_instructions or ""
    provider = _hero_provider(character)
    if provider == "yandex":
        if not browser_user or payload.get("yandex_streaming") is not True:
            return jsonify({"ok": False, "error": "Звонки через Яндекс доступны в веб-версии."}), 400
        if not current_app.config.get("YANDEX_API_KEY") or not current_app.config.get("YANDEX_FOLDER_ID"):
            return jsonify({"ok": False, "error": "Голосовой сервис Яндекса пока не настроен."}), 503
    call_session = CallSession(
        corporate_page_id=corporate_page_id,
        app_user_id=app_user.id,
        telegram_user_id=payload.get("telegram_user_id"),
        telegram_username=payload.get("telegram_username"),
        character_slug=character["slug"],
        status="active",
        meta_json={
            "corporate_page_id": corporate_page_id,
            "corporate_call_instructions": corporate_instructions,
            "platform": started_from,
            "started_from": started_from,
            "app_user_name": app_user.name,
            "character_name": character["name"],
            "provider": provider,
            "created_at": datetime.utcnow().isoformat(),
            "queue_aware": provider == "yandex" or (provider == "elevenlabs" and payload.get("queue_aware") is True),
            "call_budget_seconds": call_budget_seconds,
            "conversation_log": [],
            "technical_log": [],
        },
    )
    db.session.add(call_session)
    db.session.commit()

    response_payload = {
        "ok": True,
        "provider": provider,
        "call_session_id": call_session.id,
        "call_budget_seconds": call_budget_seconds,
    }

    if provider == "yandex":
        response_payload["socket_path"] = urlsplit(url_for("yandex_call", call_id=call_session.id)).path
        return jsonify(response_payload)

    if provider == "elevenlabs":
        agent_id = _resolve_elevenlabs_agent_id(character)
        if not agent_id:
            call_session.status = "failed"
            call_session.ended_at = datetime.utcnow()
            db.session.commit()
            return jsonify({"ok": False, "error": "ELEVENLABS_AGENT_ID is not configured for this hero."}), 400

        try:
            _sync_elevenlabs_agent_for_character(character, agent_id=agent_id)
        except Exception as error:
            if corporate_instructions:
                busy = is_quota_error(error)
                mark_unconnected_failed(call_session, BUSY_CODE if busy else "setup_failed")
                db.session.commit()
                if busy:
                    return jsonify({"ok": False, "code": BUSY_CODE, "error": BUSY_MESSAGE}), 429
                current_app.logger.warning("Corporate call agent setup failed (%s)", type(error).__name__)
                return jsonify({"ok": False, "error": "Не удалось подготовить корпоративный сценарий звонка. Попробуйте позже."}), 502

        try:
            response_payload["signed_url"] = get_signed_url(
                agent_id=agent_id,
                api_key=current_app.config["ELEVEN_LABS_API_KEY"],
            )
        except Exception as error:
            busy = is_quota_error(error)
            mark_unconnected_failed(call_session, BUSY_CODE if busy else "setup_failed")
            db.session.commit()
            if busy:
                return jsonify({"ok": False, "code": BUSY_CODE, "error": BUSY_MESSAGE}), 429
            current_app.logger.warning("ElevenLabs call setup failed (%s)", type(error).__name__)
            return jsonify({"ok": False, "error": "Не удалось подключить звонок. Попробуйте чуть позже."}), 502
        if browser_user and payload.get("relay_fallback") is True:
            call_session.meta_json = {**call_session.meta_json, "relay_allowed": True}
            db.session.commit()
            response_payload["relay_path"] = urlsplit(url_for("elevenlabs_relay", call_id=call_session.id)).path
        response_payload["conversation_initiation_client_data"] = {
            "type": "conversation_initiation_client_data",
            "conversation_config_override": {},
            "dynamic_variables": {
                "character_name": character.get("name") or "",
                "character_description": character.get("description") or "",
                "user_name": app_user.name,
                "corporate_call_instructions": build_corporate_call_instructions(corporate_instructions),
            },
            "user_id": app_user.user_uuid,
        }
        return jsonify(response_payload)

    ws_base = (current_app.config.get("PUBLIC_BASE_URL") or request.url_root).rstrip("/")
    if ws_base.startswith("https://"):
        ws_base = "wss://" + ws_base.removeprefix("https://")
    elif ws_base.startswith("http://"):
        ws_base = "ws://" + ws_base.removeprefix("http://")
    response_payload["websocket_url"] = f"{ws_base}/ws/call/{character['slug']}"
    if corporate_page_id is not None:
        response_payload["websocket_url"] += f"?corporate_call={call_session.id}"
    return jsonify(response_payload)


@main_bp.post("/api/call-sessions/<int:call_session_id>/queued", defaults={"event": "queued"})
@main_bp.post("/api/call-sessions/<int:call_session_id>/connected", defaults={"event": "connected"})
def call_session_connected_api(call_session_id: int, event: str):
    app_user = _current_app_user() or _current_mobile_user()
    if not app_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    call_session = CallSession.query.filter_by(id=call_session_id, app_user_id=app_user.id).with_for_update().first()
    if not call_session:
        return jsonify({"ok": False, "error": "Call session not found."}), 404
    meta = dict(call_session.meta_json or {})
    timestamp = f"{event}_at"
    if (
        meta.get("queue_aware") and not call_session.ended_at
        and not meta.get("connected_at") and not meta.get(timestamp)
        and (event == "connected" or meta.get("provider") == "elevenlabs")
    ):
        meta[timestamp] = datetime.utcnow().isoformat()
        call_session.meta_json = meta
        db.session.commit()
    return jsonify({"ok": True})


@main_bp.post("/api/call-sessions/<int:call_session_id>/finish")
def finish_call_session_api(call_session_id: int):
    app_user = _current_app_user() or _current_mobile_user()
    if not app_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401

    call_session = db.session.get(CallSession, call_session_id)
    if not call_session or call_session.app_user_id != app_user.id:
        return jsonify({"ok": False, "error": "Call session not found."}), 404
    if call_session.ended_at:
        return jsonify({"ok": True})

    ended_at = datetime.utcnow()
    payload = request.get_json(silent=True) or {}
    provider = str((call_session.meta_json or {}).get("provider") or payload.get("provider") or _realtime_provider()).strip().lower()
    conversation_id = str(payload.get("conversation_id") or "").strip()
    local_conversation_log = payload.get("local_conversation_log") if isinstance(payload.get("local_conversation_log"), list) else []
    meta = dict(call_session.meta_json or {})
    meta["ended_by"] = str(payload.get("reason") or "client").strip() or "client"
    if conversation_id:
        meta["provider_conversation_id"] = conversation_id

    provider_duration = None
    if provider == "elevenlabs" and conversation_id:
        try:
            details = {}
            transcript_items = []
            for attempt in range(3):
                details = get_conversation_details(
                    conversation_id=conversation_id,
                    api_key=current_app.config["ELEVEN_LABS_API_KEY"],
                )
                transcript_items = []
                for item in details.get("transcript") or []:
                    if not isinstance(item, dict):
                        continue
                    message = str(item.get("message") or "").strip()
                    role = str(item.get("role") or "").strip()
                    if not message or not role:
                        continue
                    transcript_items.append({"role": role, "text": message})
                if transcript_items:
                    break
                if attempt < 2:
                    time.sleep(0.6)
            if transcript_items:
                meta["conversation_log"] = transcript_items[-200:]
            duration = (details.get("metadata") or {}).get("call_duration_secs")
            if isinstance(duration, (int, float)) and 0 <= duration <= 86400:
                provider_duration = duration
            meta["provider_conversation_details"] = {
                "conversation_id": details.get("conversation_id"),
                "status": details.get("status"),
                "has_audio": details.get("has_audio"),
                "has_user_audio": details.get("has_user_audio"),
                "has_response_audio": details.get("has_response_audio"),
            }
        except Exception as exc:  # noqa: BLE001
            technical_log = list(meta.get("technical_log") or [])
            technical_log.append(
                {
                    "timestamp": datetime.utcnow().isoformat(),
                    "source": "server",
                    "message": f"Failed to fetch ElevenLabs transcript: {exc}",
                }
            )
            meta["technical_log"] = technical_log[-200:]

    if provider in {"elevenlabs", "yandex"} and not meta.get("conversation_log") and local_conversation_log:
        normalized_items = []
        for item in local_conversation_log:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").strip()
            text = str(item.get("text") or "").strip()
            if not role or not text:
                continue
            normalized_items.append({"role": role, "text": text})
        if normalized_items:
            meta["conversation_log"] = normalized_items[-200:]

    balance_user = lock_call_account(call_session)
    db.session.refresh(call_session, with_for_update=True)
    if call_session.ended_at:
        return jsonify({"ok": True})
    before = call_balance(balance_user) if balance_user else None
    call_session.meta_json = {**(call_session.meta_json or {}), **meta}
    meta = call_session.meta_json
    call_session.status = "finished"
    call_session.ended_at = ended_at
    if meta.get("queue_aware"):
        if "call_budget_seconds" in meta and meta.get("connected_at"):
            call_session.started_at = min(datetime.fromisoformat(meta["connected_at"]), ended_at)
        elif provider_duration is not None and not ("call_budget_seconds" in meta and meta.get("queued_at")):
            call_session.started_at = call_session.ended_at - timedelta(seconds=provider_duration)
        elif meta.get("connected_at"):
            call_session.started_at = min(datetime.fromisoformat(meta["connected_at"]), call_session.ended_at)
        else:
            call_session.started_at = call_session.ended_at
            call_session.status = "failed"
    budget = meta.get("call_budget_seconds")
    if budget and meta["ended_by"] == "balance_limit" and call_session.status == "finished":
        elapsed = (ended_at - call_session.started_at).total_seconds()
        if budget - 1 <= elapsed < budget:
            call_session.started_at = ended_at - timedelta(seconds=budget)
    has_call_access = record_exhausted_balance(call_session, balance_user, before)
    db.session.commit()
    return jsonify({"ok": True, "has_call_access": has_call_access})


def _chat_sync_user():
    return _current_app_user() or _current_mobile_user()


@main_bp.get("/api/web-chat/history")
def web_chat_history_api():
    user = _chat_sync_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    if not _app_user_ready_for_calls(user):
        return jsonify({"ok": False, "error": "Email verification required."}), 403
    try:
        after_id = max(0, int(request.args.get("after_id", 0)))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid cursor."}), 400
    rows = (ChatMessage.query.filter(ChatMessage.app_user_id == user.id, ChatMessage.id > after_id)
            .order_by(ChatMessage.id).limit(1000).all())
    items = [{**_serialize_chat_message(m), "character_slug": m.character_slug, "sequence": m.id} for m in rows]
    pending = ChatOperation.query.filter(ChatOperation.app_user_id == user.id,
        ChatOperation.status == "pending", ChatOperation.kind == "send",
        ChatOperation.updated_at >= datetime.utcnow() - timedelta(minutes=10)).all()
    operations = (ChatOperation.query.filter_by(app_user_id=user.id, kind="send")
                  .order_by(ChatOperation.id.desc()).limit(100).all())
    response = jsonify({"ok": True, "user_id": user.id, "items": items,
        "cursor": rows[-1].id if rows else after_id, "has_more": len(rows) == 1000,
        "pending_slugs": [operation.character_slug for operation in pending],
        "requests": [{"request_id": o.request_key, "status": o.status, "user_message_id": o.user_message_id}
                     for o in operations]})
    response.headers["Cache-Control"] = "no-store"
    return response


@main_bp.post("/api/web-chat/import")
def web_chat_import_api():
    user = _chat_sync_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    if not _app_user_ready_for_calls(user):
        return jsonify({"ok": False, "error": "Email verification required."}), 403
    if request.content_length and request.content_length > 2_000_000:
        return jsonify({"ok": False, "error": "История слишком велика для одного переноса."}), 413
    payload = request.get_json(silent=True) or {}
    slug = str(payload.get("character_slug") or "").strip()
    if not get_character(slug, include_inactive=True):
        return jsonify({"ok": False, "error": "Hero not found."}), 404
    incoming = payload.get("messages")
    if not isinstance(incoming, list) or len(incoming) > 500:
        return jsonify({"ok": False, "error": "Invalid message history."}), 400
    messages = []
    for item in incoming:
        if not isinstance(item, dict):
            return jsonify({"ok": False, "error": "Invalid message."}), 400
        role, text = str(item.get("role") or ""), str(item.get("text") or "").strip()
        if role not in {"user", "assistant"} or not text or len(text) > 100000:
            return jsonify({"ok": False, "error": "Invalid message."}), 400
        messages.append({"role": role, "text": text})
    digest = hashlib.sha256(json.dumps([slug, messages], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    try:
        operation, created = begin_operation(user.id, slug, "import:" + digest, "import")
        if not created:
            if operation.status == "done":
                return jsonify({"ok": True, "imported": 0})
            if operation.status == "pending" or not retry_operation(operation):
                return jsonify({"ok": False, "error": "Перенос уже выполняется."}), 409
        inserted = merge_legacy_messages(user.id, slug, messages)
        operation.status = "done"
        db.session.commit()
    except ChatBusyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception:
        db.session.rollback()
        if "operation" in locals():
            operation.status = "failed"
            db.session.commit()
        raise
    return jsonify({"ok": True, "imported": inserted})


@main_bp.post("/api/web-chat")
def web_chat_api():
    return _send_synced_chat_api()


def _send_synced_chat_api(*, user_override=None, slug_override=None):
    app_user = user_override or _chat_sync_user()
    if not app_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    if not _app_user_ready_for_calls(app_user):
        return jsonify({"ok": False, "error": "Email verification required."}), 403
    if not current_app.config.get("OPENAI_API_KEY"):
        return jsonify({"ok": False, "error": "OPENAI_API_KEY is not configured."}), 503
    payload = request.get_json(silent=True) or {}
    slug = slug_override or str(payload.get("character_slug") or "").strip()
    character = get_character(slug, include_inactive=False)
    if not character:
        return jsonify({"ok": False, "error": "Hero not found."}), 404
    text = str(payload.get("text") or "").strip()
    if not text:
        # Older browser/native clients still send a message list. Its context is
        # untrusted: only the last user message is accepted into server history.
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
            return jsonify({"ok": False, "error": "Message text is required."}), 400
        last = messages[-1]
        if last.get("role") != "user":
            return jsonify({"ok": False, "error": "Last message must be from the user."}), 400
        text = str(last.get("text") or last.get("content") or "").strip()
    if not text or len(text) > 4000:
        return jsonify({"ok": False, "error": "Сообщение должно содержать от 1 до 4000 символов."}), 400
    key = str(payload.get("request_id") or uuid.uuid4()).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", key):
        return jsonify({"ok": False, "error": "Invalid request identifier."}), 400
    try:
        operation, created = begin_operation(app_user.id, slug, key)
        if not created:
            original = db.session.get(ChatMessage, operation.user_message_id) if operation.user_message_id else None
            if original and original.text != text:
                return jsonify({"ok": False, "error": "Этот запрос уже использован для другого сообщения."}), 409
            if operation.status == "pending":
                return jsonify({"ok": False, "error": "Ответ ещё готовится.", "pending": True}), 409
            if operation.status == "failed" and not retry_operation(operation):
                return jsonify({"ok": False, "error": "Ответ ещё готовится.", "pending": True}), 409
        if operation.status != "done":
            if not operation.user_message_id:
                user_message = ChatMessage(app_user_id=app_user.id, character_slug=slug, role="user", text=text,
                    source="mobile" if _current_mobile_user() else "web")
                db.session.add(user_message)
                db.session.flush()
                operation.user_message_id = user_message.id
                db.session.commit()
            history = _load_chat_messages(app_user, slug, limit=24)
            normalized = [{"role": m.role, "content": m.text[:4000]} for m in history]
            if not history or history[-1].id != operation.user_message_id:
                normalized.append({"role": "user", "content": text})
            try:
                reply = _generate_text_chat_reply(character=character, normalized_messages=normalized,
                    chat_surface_label="в текстовом чате")
            except Exception:
                current_app.logger.exception("Chat reply failed")
                operation.status = "failed"
                db.session.commit()
                return jsonify({"ok": False, "error": "Не удалось получить ответ. Нажмите «Повторить отправку»."}), 502
            assistant = ChatMessage(app_user_id=app_user.id, character_slug=slug, role="assistant", text=reply,
                                    source="mobile" if _current_mobile_user() else "web")
            db.session.add(assistant)
            db.session.flush()
            operation.assistant_message_id = assistant.id
            operation.status = "done"
            db.session.commit()
    except ChatBusyError as exc:
        return jsonify({"ok": False, "error": str(exc), "busy": True}), 409
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    user_message = db.session.get(ChatMessage, operation.user_message_id)
    assistant = db.session.get(ChatMessage, operation.assistant_message_id)
    return jsonify({"ok": True, "character": {"slug": character["slug"], "name": character["name"]},
        "message": _serialize_chat_message(assistant), "user_message": _serialize_chat_message(user_message),
        "assistant_message": _serialize_chat_message(assistant)})


def _find_voice_directory(name: str):
    target = normalize_voice_name(name)
    for directory in iter_voice_directories():
        if normalize_voice_name(directory.name) == target:
            return directory
    return None


def _get_hero_model(slug: str) -> Hero | None:
    try:
        return Hero.query.filter_by(slug=slug).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        return None


def _build_unique_pricing_plan_code(raw_value: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", secure_filename(raw_value).lower()).strip("-")
    if not base:
        base = "plan"

    code = base
    suffix = 2
    while _get_pricing_plan(code):
        code = f"{base}-{suffix}"
        suffix += 1
    return code


def _build_unique_slug(raw_value: str) -> str:
    base = _normalize_slug_value(raw_value)
    if not base:
        base = "hero"

    slug = base
    suffix = 2
    while _get_hero_model(slug):
        slug = f"{base}-{suffix}"
        suffix += 1
    return slug


def _next_hero_sort_order() -> int:
    try:
        latest = Hero.query.order_by(Hero.sort_order.desc(), Hero.id.desc()).first()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        latest = None
    return (latest.sort_order + 1) if latest else len(list_characters(include_inactive=True))


def _serialize_characters(characters: list[dict]) -> list[dict]:
    return [_serialize_character(character) for character in characters]


def _serialize_character(character: dict) -> dict:
    payload = dict(character)
    payload["is_active"] = _coerce_bool(payload.get("is_active", True), default=True)
    avatar_path = payload.get("avatar_path")
    avatar_path = _preferred_static_asset(avatar_path)
    payload["avatar_url"] = url_for("static", filename=avatar_path) if avatar_path else None
    payload["has_knowledge_file"] = bool(payload.get("knowledge_file_name"))
    payload["knowledge_summary"] = _knowledge_summary(payload.get("knowledge_text") or "")
    realtime_settings = normalize_realtime_settings(payload.get("realtime_settings"))
    payload["realtime_settings"] = realtime_settings
    payload["show_in_max"] = _shown_in_max(payload)
    payload["show_in_telegram"] = shown_in_telegram(payload)
    payload["realtime_model"] = realtime_settings.get("model", "")
    payload["text_chat_model"] = realtime_settings.get("text_chat_model", "")
    payload["input_transcription_model"] = realtime_settings.get("input_transcription_model", "")
    payload["input_transcription_language"] = realtime_settings.get("input_transcription_language", "")
    payload["input_transcription_prompt"] = realtime_settings.get("input_transcription_prompt", "")
    payload["noise_reduction_type"] = realtime_settings.get("noise_reduction_type", "none")
    payload["max_output_tokens"] = realtime_settings.get("max_output_tokens", "inf")
    payload["output_audio_format"] = realtime_settings.get("output_audio_format", "pcm16")
    payload["output_audio_speed"] = realtime_settings.get("output_audio_speed", 1.0)
    payload["mobile_output_gain"] = realtime_settings.get("mobile_output_gain", 3.8)
    payload["desktop_output_gain"] = realtime_settings.get("desktop_output_gain", 1.0)
    payload["instructions_override"] = realtime_settings.get("instructions_override", "")
    payload["elevenlabs_agent_id"] = realtime_settings.get("elevenlabs_agent_id", "")
    payload["elevenlabs_llm"] = realtime_settings.get("elevenlabs_llm", ELEVENLABS_DEFAULT_LLM)
    payload["elevenlabs_turn_eagerness"] = realtime_settings.get("elevenlabs_turn_eagerness", "normal")
    payload["yandex_voice"] = realtime_settings.get("yandex_voice", "denis")
    payload["yandex_role"] = realtime_settings.get("yandex_role", "")
    payload["provider"] = _hero_provider(payload)
    return payload


def _serialize_character_from_model(hero: Hero) -> dict:
    payload = {
        "slug": hero.slug,
        "name": hero.name,
        "description": hero.description or "",
        "emoji": hero.emoji or "AI",
        "voice": hero.voice or "alloy",
        "elevenlabs_voice_id": hero.elevenlabs_voice_id or "",
        "elevenlabs_first_message": hero.elevenlabs_first_message or "",
        "avatar_path": hero.avatar_path,
        "knowledge_file_name": hero.knowledge_file_name,
        "knowledge_text": hero.knowledge_text or "",
        "system_prompt": hero.system_prompt or "",
        "greeting_prompt": hero.greeting_prompt or "",
        "realtime_settings": hero.realtime_settings_json or {},
        "sort_order": hero.sort_order,
        "is_active": hero.is_active,
    }
    return _serialize_character(payload)


def _save_uploaded_file(slug: str, kind: str, filename: str, raw_bytes: bytes) -> str:
    target_dir = Path(current_app.static_folder) / "uploads" / "heroes" / slug
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"{kind}{Path(filename).suffix.lower()}"
    target_path.write_bytes(raw_bytes)
    return target_path.relative_to(current_app.static_folder).as_posix()


def _save_avatar_image(slug: str, filename: str, raw_bytes: bytes) -> str:
    target_dir = Path(current_app.static_folder) / "uploads" / "heroes" / slug
    target_dir.mkdir(parents=True, exist_ok=True)
    _delete_avatar_files_in_dir(target_dir)

    original_suffix = Path(filename).suffix.lower() or ".png"
    source_path = target_dir / f"avatar-upload{original_suffix}"
    source_path.write_bytes(raw_bytes)

    cwebp_binary = shutil.which("cwebp")
    if cwebp_binary:
        target_path = target_dir / "avatar.webp"
        result = subprocess.run(
            [cwebp_binary, "-quiet", "-q", "82", str(source_path), "-o", str(target_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            source_path.unlink(missing_ok=True)
            return target_path.relative_to(current_app.static_folder).as_posix()

    fallback_path = target_dir / f"avatar{original_suffix}"
    source_path.replace(fallback_path)
    return fallback_path.relative_to(current_app.static_folder).as_posix()


def _safe_uploaded_name(original_filename: str, suffix: str) -> str:
    safe_name = secure_filename(original_filename or "")
    if safe_name and Path(safe_name).suffix.lower() == suffix:
        return safe_name
    return f"upload-{uuid.uuid4().hex}{suffix}"


def _normalize_slug_value(raw_value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "-", secure_filename(str(raw_value or "")).lower()).strip("-")


def _replace_hero_upload_slug(relative_path: str | None, *, old_slug: str, new_slug: str) -> str | None:
    if not relative_path:
        return relative_path
    old_prefix = f"uploads/heroes/{old_slug}/"
    if not relative_path.startswith(old_prefix):
        return relative_path
    return f"uploads/heroes/{new_slug}/{relative_path[len(old_prefix):]}"


def _rename_hero_uploads(old_slug: str, new_slug: str) -> None:
    if old_slug == new_slug:
        return

    uploads_root = Path(current_app.static_folder) / "uploads" / "heroes"
    old_dir = uploads_root / old_slug
    if not old_dir.exists():
        return

    new_dir = uploads_root / new_slug
    if new_dir.exists():
        if any(new_dir.iterdir()):
            raise ValueError("Cannot rename slug because destination upload folder already exists.")
        new_dir.rmdir()

    uploads_root.mkdir(parents=True, exist_ok=True)
    old_dir.rename(new_dir)


def _delete_avatar_files_in_dir(target_dir: Path) -> None:
    for item in target_dir.glob("avatar*"):
        if item.is_file():
            item.unlink()


def _preferred_static_asset(relative_path: str | None) -> str | None:
    if not relative_path:
        return None

    candidate = Path(current_app.static_folder) / relative_path
    if candidate.suffix.lower() != ".webp":
        webp_candidate = candidate.with_suffix(".webp")
        if webp_candidate.exists():
            return webp_candidate.relative_to(current_app.static_folder).as_posix()
    return relative_path


def _delete_hero_uploads(slug: str) -> None:
    target_dir = Path(current_app.static_folder) / "uploads" / "heroes" / slug
    if not target_dir.exists():
        return
    for item in target_dir.iterdir():
        if item.is_file():
            item.unlink()
    target_dir.rmdir()


def _knowledge_summary(text: str) -> str:
    compact = " ".join(text.split())
    if not compact:
        return "Файл базы знаний ещё не загружен."
    if len(compact) <= 140:
        return compact
    return compact[:137].rstrip() + "..."

# Register branded pages after the shared authentication helpers and routes.
from . import corporate  # noqa: E402, F401
