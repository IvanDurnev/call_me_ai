from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from flask import current_app
from flask_mail import Message

from ..extensions import db, mail
from ..models import AppUser, EmailCode


MESSENGER_LINK_PURPOSE = "link_messenger"


def _code_digest(code: str, purpose: str, scope: str | None) -> str:
    if purpose == MESSENGER_LINK_PURPOSE:
        if not scope:
            raise ValueError("Откройте подключение из бота.")
        key = current_app.secret_key.encode()
        scope_digest = hmac.new(key, f"messenger:{scope}".encode(), hashlib.sha256).hexdigest()[:32]
        code_digest = hmac.new(key, f"messenger:{scope}:{code}".encode(), hashlib.sha256).hexdigest()[:32]
        return scope_digest + code_digest
    return EmailCode.hash_code(code)


def issue_email_code(*, user: AppUser, purpose: str, scope: str | None = None) -> str:
    return _issue_email_code(email=user.email, name=user.name, user_id=user.id, purpose=purpose, scope=scope)


def issue_messenger_registration_code(*, email: str, scope: str) -> str:
    return _issue_email_code(email=email, name=None, user_id=None, purpose=MESSENGER_LINK_PURPOSE, scope=scope)


def _issue_email_code(*, email: str, name: str | None, user_id: int | None, purpose: str, scope: str | None) -> str:
    resend_seconds = current_app.config["EMAIL_VERIFICATION_RESEND_INTERVAL_SECONDS"]
    ttl_minutes = current_app.config["EMAIL_VERIFICATION_CODE_TTL_MINUTES"]
    if purpose == MESSENGER_LINK_PURPOSE:
        if not scope:
            raise ValueError("Откройте подключение из бота.")
        if db.session.get_bind().dialect.name == "postgresql":
            # A new email has no AppUser row to lock yet.
            digest = hashlib.sha256(f"messenger-email-code:{email}".encode()).digest()
            db.session.execute(
                db.text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], byteorder="big", signed=True)},
            )
    now = datetime.utcnow()

    recent = (
        EmailCode.query.filter_by(email=email, purpose=purpose)
        .order_by(EmailCode.created_at.desc(), EmailCode.id.desc())
        .first()
    )
    if recent and (purpose != MESSENGER_LINK_PURPOSE or not recent.consumed_at) and (
        now - recent.created_at
    ).total_seconds() < resend_seconds:
        remaining = resend_seconds - int((now - recent.created_at).total_seconds())
        raise ValueError(f"Повторно запросить код можно через {remaining} сек.")

    digits = 5 if purpose == MESSENGER_LINK_PURPOSE else 6
    code = f"{secrets.randbelow(10 ** digits):0{digits}d}"
    entry = EmailCode(
        email=email,
        purpose=purpose,
        code_hash=_code_digest(code, purpose, scope),
        app_user_id=user_id,
        expires_at=now + timedelta(minutes=ttl_minutes),
    )
    db.session.add(entry)
    db.session.commit()
    send_email_code(email=email, name=name, code=code, purpose=purpose, ttl_minutes=ttl_minutes)
    return code


def _verified_email_code(*, email: str, code: str, purpose: str, scope: str | None) -> EmailCode:
    normalized_email = email.strip().lower()
    normalized_code = code.strip()
    digest = _code_digest(normalized_code, purpose, scope)
    now = datetime.utcnow()

    query = EmailCode.query.filter_by(email=normalized_email, purpose=purpose)
    if purpose != MESSENGER_LINK_PURPOSE:
        query = query.filter_by(consumed_at=None)
    entry = (
        query.with_for_update()
        .order_by(EmailCode.created_at.desc(), EmailCode.id.desc())
        .first()
    )
    if not entry or entry.consumed_at:
        raise ValueError("Код не найден. Запросите новый.")
    if entry.expires_at < now:
        raise ValueError("Срок действия кода истёк. Запросите новый.")
    if purpose == MESSENGER_LINK_PURPOSE and not hmac.compare_digest(entry.code_hash[:32], digest[:32]):
        raise ValueError("Код был запрошен в другом чате.")
    if entry.failed_attempts >= 5:
        raise ValueError("Лимит попыток исчерпан. Запросите новый код.")
    if not hmac.compare_digest(entry.code_hash, digest):
        EmailCode.query.filter_by(id=entry.id).update({EmailCode.failed_attempts: EmailCode.failed_attempts + 1})
        db.session.commit()
        raise ValueError("Неверный код.")

    return entry


def consume_messenger_link_code(*, email: str, code: str, scope: str) -> EmailCode:
    entry = _verified_email_code(email=email, code=code, purpose=MESSENGER_LINK_PURPOSE, scope=scope)
    entry.consumed_at = datetime.utcnow()
    return entry


def verify_email_code(*, email: str, code: str, purpose: str) -> AppUser:
    entry = _verified_email_code(email=email, code=code, purpose=purpose, scope=None)
    user = db.session.get(AppUser, entry.app_user_id) if entry.app_user_id else None
    if not user:
        raise ValueError("Пользователь не найден.")

    now = datetime.utcnow()
    entry.consumed_at = now
    if purpose == "verify_email":
        user.email_verified = True
        user.email_verified_at = now
    db.session.commit()
    return user


def send_email_code(*, email: str, name: str | None, code: str, purpose: str, ttl_minutes: int) -> None:
    if purpose == "verify_email":
        subject = "Подтвердите электронную почту"
        title = "Подтверждение почты"
    elif purpose == MESSENGER_LINK_PURPOSE:
        subject = "Код для подключения бота"
        title = "Подключение бота к аккаунту"
    else:
        subject = "Одноразовый код для входа"
        title = "Вход в личный кабинет"

    greeting = f"Здравствуйте, {name}." if name else "Здравствуйте!"
    body = (
        f"{title}\n\n"
        f"{greeting}\n\n"
        f"Ваш одноразовый код: {code}\n\n"
        f"Код действует {ttl_minutes} минут.\n"
        "Если это были не вы, просто проигнорируйте это письмо.\n"
    )
    message = Message(
        subject=subject,
        recipients=[email],
        body=body,
    )
    mail.send(message)
