from __future__ import annotations

from datetime import datetime, timedelta
from threading import Lock

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ..characters import get_character
from ..extensions import db
from ..models import Hero, MaxBotSettings, MaxBotTurn
from .max_bot_media import prepare_user_message

CONTEXT_TURNS = 20
MAX_REPLY_LENGTH = 4000
dialog_locks = tuple(Lock() for _ in range(32))


def _claim_turn(message_id: str, dialog_key: str, character_slug: str) -> MaxBotTurn | None:
    now = datetime.utcnow()
    existing = MaxBotTurn.query.filter_by(message_id=message_id).with_for_update().first()
    if existing:
        if (
            existing.dialog_key != dialog_key or existing.character_slug != character_slug
            or existing.sent_at or existing.claimed_at > now - timedelta(minutes=5)
        ):
            return None
        existing.claimed_at = now
        return existing
    turn = MaxBotTurn(message_id=message_id, dialog_key=dialog_key, character_slug=character_slug, claimed_at=now)
    db.session.add(turn)
    return turn


def _reply(dialog_key: str, message_id: str, mid: str, chat_id: int | None, user_id: int,
           text: str, attachments: list[dict], api) -> None:
    from ..routes import _generate_text_chat_reply

    settings = db.session.get(MaxBotSettings, 1)
    hero = db.session.get(Hero, settings.hero_id) if settings and settings.hero_id else None
    if not hero or not hero.is_active:
        return
    character = get_character(hero.slug, include_inactive=False)
    if not character:
        return
    model = settings.model
    try:
        turn = _claim_turn(message_id, dialog_key, character["slug"])
        if not turn:
            return
        db.session.flush()
        turn_id, reply_text = turn.id, turn.reply_text
        history_query = MaxBotTurn.query.filter_by(dialog_key=dialog_key, character_slug=character["slug"])
        context = (
            history_query.filter(MaxBotTurn.id < turn_id, MaxBotTurn.sent_at.is_not(None), MaxBotTurn.user_text.is_not(None))
            .with_entities(MaxBotTurn.user_text, MaxBotTurn.reply_text)
            .order_by(MaxBotTurn.id.desc()).limit(CONTEXT_TURNS).all()
        ) if not reply_text else []
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return

    prepared = None
    if not reply_text:
        try:
            prepared = prepare_user_message(text, attachments, api)[:10000].strip()
            if not prepared:
                prepared = "Пользователь прислал сообщение без текста и читаемых вложений."
            messages = [
                message for user_text, old_reply in reversed(context)
                for message in (
                    {"role": "user", "content": user_text[:4000]},
                    {"role": "assistant", "content": old_reply},
                )
            ]
            messages.append({"role": "user", "content": prepared})
            reply_text = _generate_text_chat_reply(
                character=character, normalized_messages=messages, chat_surface_label="в личном чате бота MAX",
                model=model,
            )[:MAX_REPLY_LENGTH].strip()
            if not reply_text:
                raise ValueError("Empty bot reply")
        except Exception as exc:
            current_app.logger.warning("MAX bot could not generate a reply (%s)", type(exc).__name__)
            prepared = None
            reply_text = "Сейчас у меня не получилось ответить. Попробуй прислать сообщение ещё раз."
        turn = db.session.get(MaxBotTurn, turn_id)
        turn.user_text, turn.reply_text = prepared, reply_text
        db.session.commit()

    try:
        payload = {
            "text": reply_text,
            "format": "markdown",
            "attachments": [],
            "link": {"type": "reply", "mid": mid} if mid else None,
        }
        if chat_id is not None:
            api.send_message(chat_id=chat_id, body=payload)
        else:
            api.send_message(user_id=user_id, body=payload)
    except Exception as exc:
        turn = db.session.get(MaxBotTurn, turn_id)
        turn.claimed_at = datetime(1970, 1, 1)
        db.session.commit()
        current_app.logger.warning("MAX bot could not send a reply (%s)", type(exc).__name__)
        return

    turn = db.session.get(MaxBotTurn, turn_id)
    turn.sent_at = datetime.utcnow()
    oldest_kept = (
        history_query.filter(MaxBotTurn.sent_at.is_not(None), MaxBotTurn.user_text.is_not(None))
        .with_entities(MaxBotTurn.id).order_by(MaxBotTurn.id.desc()).offset(CONTEXT_TURNS - 1).first()
    )
    if oldest_kept:
        history_query.filter(
            MaxBotTurn.id < oldest_kept.id, MaxBotTurn.sent_at.is_not(None), MaxBotTurn.reply_text.is_not(None),
        ).update(
            {MaxBotTurn.user_text: None, MaxBotTurn.reply_text: None}, synchronize_session=False,
        )
    if not turn.user_text:
        turn.reply_text = None
    db.session.commit()


def handle_message(update, api) -> None:
    message = update.get("message") or {}
    sender = message.get("sender") or {}
    recipient = message.get("recipient") or {}
    if sender.get("is_bot") or recipient.get("chat_type") not in (None, "dialog"):
        return
    user_id = sender.get("user_id")
    if type(user_id) is not int:
        return
    chat_id = recipient.get("chat_id")
    if type(chat_id) is not int:
        chat_id = None
    # A direct dialog belongs to the sender, even if MAX omits chat_id.
    dialog_key = f"user:{user_id}"
    body = message.get("body") or {}
    text = str(body.get("text") or "").strip()[:4000]
    if text.startswith("/"):
        return
    attachments = [item for item in (body.get("attachments") or []) if isinstance(item, dict)]
    link = message.get("link")
    linked = {}
    if isinstance(link, dict):
        linked = link.get("message") or {}
        linked_text = str(linked.get("text") or "").strip()[:2000]
        if linked_text:
            label = "Пересланное сообщение" if link.get("type") == "forward" else "Сообщение, на которое ответили"
            text = f"{text}\n\n{label}: {linked_text}".strip()
        if link.get("type") == "forward":
            attachments.extend(item for item in (linked.get("attachments") or []) if isinstance(item, dict))
    if not text and not attachments:
        return
    mid = str(body.get("mid") or "")[:255]
    timestamp = message.get("timestamp")
    if not mid and type(timestamp) is not int:
        return
    message_id = mid or f"{dialog_key}:{timestamp}:{linked.get('mid') or ''}"
    with dialog_locks[hash(dialog_key) % len(dialog_locks)]:
        _reply(dialog_key, message_id[:255], mid, chat_id, user_id, text, attachments, api)
