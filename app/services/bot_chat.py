from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ..characters import get_character
from ..extensions import db
from ..models import Hero, MaxBotSettings, MaxBotTurn, TelegramBotSettings, TelegramBotTurn

CONTEXT_TURNS = 20
MAX_REPLY_LENGTH = 4000
BOT_SETTINGS = {"max": MaxBotSettings, "telegram": TelegramBotSettings}
BOT_TURNS = {"max": MaxBotTurn, "telegram": TelegramBotTurn}
BOT_LABELS = {"max": "MAX", "telegram": "Telegram"}


def _claim_turn(turn_model, message_id: str, dialog_key: str, character_slug: str):
    now = datetime.utcnow()
    existing = turn_model.query.filter_by(message_id=message_id).with_for_update().first()
    if existing:
        if (
            existing.dialog_key != dialog_key or existing.character_slug != character_slug
            or existing.sent_at or existing.claimed_at > now - timedelta(minutes=5)
        ):
            return None
        existing.claimed_at = now
        return existing
    turn = turn_model(message_id=message_id, dialog_key=dialog_key, character_slug=character_slug, claimed_at=now)
    db.session.add(turn)
    return turn


def prepare_bot_reply(
    platform: str, dialog_key: str, message_id: str, prepare_message: Callable[[], str],
) -> tuple[int, str] | None:
    from ..routes import _generate_text_chat_reply

    settings = db.session.get(BOT_SETTINGS[platform], 1)
    turn_model = BOT_TURNS[platform]
    hero = db.session.get(Hero, settings.hero_id) if settings and settings.hero_id else None
    if not hero or not hero.is_active:
        return
    character = get_character(hero.slug, include_inactive=False)
    if not character:
        return
    model = settings.model
    try:
        turn = _claim_turn(turn_model, message_id, dialog_key, character["slug"])
        if not turn:
            return
        db.session.flush()
        turn_id, reply_text = turn.id, turn.reply_text
        history_query = turn_model.query.filter_by(dialog_key=dialog_key, character_slug=character["slug"])
        context = (
            history_query.filter(turn_model.id < turn_id, turn_model.sent_at.is_not(None), turn_model.user_text.is_not(None))
            .with_entities(turn_model.user_text, turn_model.reply_text)
            .order_by(turn_model.id.desc()).limit(CONTEXT_TURNS).all()
        ) if not reply_text else []
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return

    prepared = None
    if not reply_text:
        try:
            prepared = prepare_message()[:10000].strip()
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
                character=character, normalized_messages=messages, chat_surface_label=f"в личном чате бота {BOT_LABELS[platform]}",
                model=model,
            )[:MAX_REPLY_LENGTH].strip()
            if not reply_text:
                raise ValueError("Empty bot reply")
        except Exception as exc:
            current_app.logger.warning("%s bot could not generate a reply (%s)", platform, type(exc).__name__)
            prepared = None
            reply_text = "Сейчас у меня не получилось ответить. Попробуй прислать сообщение ещё раз."
        turn = db.session.get(turn_model, turn_id)
        turn.user_text, turn.reply_text = prepared, reply_text
        db.session.commit()

    return turn_id, reply_text


def complete_bot_reply(platform: str, turn_id: int, *, delivered: bool) -> None:
    turn_model = BOT_TURNS[platform]
    turn = db.session.get(turn_model, turn_id)
    if not delivered:
        turn.claimed_at = datetime(1970, 1, 1)
        db.session.commit()
        return

    history_query = turn_model.query.filter_by(dialog_key=turn.dialog_key, character_slug=turn.character_slug)
    turn.sent_at = datetime.utcnow()
    oldest_kept = (
        history_query.filter(turn_model.sent_at.is_not(None), turn_model.user_text.is_not(None))
        .with_entities(turn_model.id).order_by(turn_model.id.desc()).offset(CONTEXT_TURNS - 1).first()
    )
    if oldest_kept:
        history_query.filter(
            turn_model.id < oldest_kept.id, turn_model.sent_at.is_not(None), turn_model.reply_text.is_not(None),
        ).update(
            {turn_model.user_text: None, turn_model.reply_text: None}, synchronize_session=False,
        )
    if not turn.user_text:
        turn.reply_text = None
    db.session.commit()
