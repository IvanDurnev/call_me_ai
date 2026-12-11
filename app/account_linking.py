from __future__ import annotations

import uuid

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from .extensions import db
from .models import AppUser


DEEPLINK_PREFIX = "user_id_"
LINK_FIELDS = {"telegram": AppUser.telegram_link_uuid, "max": AppUser.max_link_uuid}


def extract_user_uuid_from_payload(payload: str | None) -> str | None:
    value = (payload or "").strip()
    if not value.startswith(DEEPLINK_PREFIX):
        return None
    user_uuid = value.removeprefix(DEEPLINK_PREFIX).strip()
    return user_uuid or None


def build_link_payload(user: AppUser, channel: str) -> str:
    return DEEPLINK_PREFIX + (getattr(user, LINK_FIELDS[channel].key) or user.user_uuid)


def issue_messenger_link(user: AppUser, channel: str) -> str:
    user = AppUser.query.filter_by(id=user.id).populate_existing().with_for_update().one()
    if getattr(user, f"{channel}_user_id"):
        return ""
    setattr(user, LINK_FIELDS[channel].key, str(uuid.uuid4()))
    db.session.commit()
    return build_link_payload(user, channel)


def is_linked_messenger(channel: str, messenger_id: int) -> bool:
    return AppUser.query.filter_by(**{f"{channel}_user_id": messenger_id}).first() is not None


def attach_messenger(user: AppUser, channel: str, messenger_id: int, username: str | None = None) -> None:
    field = f"{channel}_user_id"
    current_id = getattr(user, field)
    if current_id and current_id != messenger_id:
        raise ValueError("Этот канал уже подключён к другому профилю мессенджера. Сначала отвяжите его в личном кабинете.")
    if not current_id:
        setattr(user, field, messenger_id)
        setattr(user, LINK_FIELDS[channel].key, str(uuid.uuid4()))
    if channel == "telegram":
        user.telegram_username = (username or "").strip()[:255] or None


def _find_link_owner(token: str, channel: str) -> AppUser | None:
    link_uuid = LINK_FIELDS[channel]
    return AppUser.query.filter(or_(
        link_uuid == token,
        and_(link_uuid.is_(None), AppUser.user_uuid == token),
    )).with_for_update().first()


def unlink_account(user: AppUser, channel: str) -> None:
    user = AppUser.query.filter_by(id=user.id).populate_existing().with_for_update().one()
    if channel == "telegram":
        if not user.telegram_user_id:
            return
        user.telegram_user_id = None
        user.telegram_username = None
    elif channel == "max":
        if not user.max_user_id:
            return
        user.max_user_id = None
    setattr(user, LINK_FIELDS[channel].key, str(uuid.uuid4()))
    db.session.commit()


def _serialize_linked_user(user: AppUser) -> dict[str, str | int | None]:
    return {
        "id": user.id,
        "name": user.name,
        "user_uuid": user.user_uuid,
        "telegram_username": user.telegram_username,
    }


def link_telegram_account(*, payload: str | None, telegram_user_id: int | None, telegram_username: str | None) -> dict[str, str | int | None] | None:
    user_uuid = extract_user_uuid_from_payload(payload)
    if not user_uuid or not telegram_user_id:
        return None

    try:
        user = _find_link_owner(user_uuid, "telegram")
        if not user:
            db.session.rollback()
            return None

        attach_messenger(user, "telegram", telegram_user_id, telegram_username)
        db.session.commit()
        return _serialize_linked_user(user)
    except (IntegrityError, OperationalError, ProgrammingError, ValueError):
        db.session.rollback()
        return None


def link_max_account(*, payload: str | None, max_user_id: int | None) -> dict[str, str | int | None] | None:
    user_uuid = extract_user_uuid_from_payload(payload)
    if not user_uuid or not max_user_id:
        return None

    try:
        user = _find_link_owner(user_uuid, "max")
        if not user:
            db.session.rollback()
            return None

        attach_messenger(user, "max", max_user_id)
        db.session.commit()
        return _serialize_linked_user(user)
    except (IntegrityError, OperationalError, ProgrammingError, ValueError):
        db.session.rollback()
        return None
