from __future__ import annotations

import json
from datetime import datetime, timedelta
from urllib.request import Request, urlopen

from flask import current_app
from sqlalchemy import or_

from ..extensions import db
from ..models import AppUser, CallSession, SubscriptionPurchase
from .billing import _purchase_plan_snapshot, build_user_access_state


def lock_call_account(call: CallSession) -> AppUser | None:
    if call.corporate_page_id or not call.app_user_id:
        return None
    return AppUser.query.filter_by(id=call.app_user_id).populate_existing().with_for_update().first()


def call_balance(user: AppUser, *, now: datetime | None = None) -> dict:
    return build_user_access_state(user, trial_minutes_limit=current_app.config.get("TRY_CALLS_NUMBER", 1), now=now)


def record_exhausted_balance(call: CallSession, user: AppUser | None, before: dict | None) -> bool:
    if not before or call.status != "finished":
        return before["has_call_access"] if before else True
    has_access = call_balance(user)["has_call_access"]
    if before["has_call_access"] and not has_access:
        reason = "trial" if not before["current_subscription"] else "package"
        call.meta_json = {**(call.meta_json or {}), "exhausted_balance": reason}
    return has_access


def _send_notice(channel: str, messenger_id: int, reason: str) -> bool:
    config = current_app.config
    token = config.get("TG_BOT_TOKEN" if channel == "telegram" else "MAX_BOT_TOKEN")
    if not token:
        return False
    messages = {
        "trial": "Пробное время закончилось.",
        "package": "Минуты в пакете закончились.",
        "expired": "Срок действия тарифа закончился.",
    }
    text = f"{messages[reason]} Чтобы продолжить звонить, купите тариф."
    label = "Выбрать тариф"
    url = f"{config['PUBLIC_BASE_URL'].rstrip('/')}/account?plans=1"
    try:
        if channel == "max":
            from ..max_bot import MaxHeaderClient, models

            keyboard = models.inline_keyboard(models.keyboard_row(models.link_button(label, url)))
            MaxHeaderClient(access_token=token, timeout=8).send_message(
                user_id=messenger_id, body={"text": text, "attachments": [keyboard]},
            )
        else:
            payload = {"chat_id": messenger_id, "text": text, "reply_markup": {
                "inline_keyboard": [[{"text": label, "url": url}]],
            }}
            request = Request(f"https://api.telegram.org/bot{token}/sendMessage",
                              data=json.dumps(payload).encode(),
                              headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=8) as response:
                return json.load(response).get("ok") is True
    except Exception as error:
        current_app.logger.warning("%s balance notice failed (%s)", channel, type(error).__name__)
        return False
    return True


def process_call_balance_notices(now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    since = now - timedelta(days=1)
    linked_users = or_(AppUser.telegram_user_id.isnot(None), AppUser.max_user_id.isnot(None))
    events = {}
    calls = (CallSession.query.join(AppUser).filter(
        linked_users, CallSession.ended_at > since,
        CallSession.meta_json["exhausted_balance"].as_string().in_(("trial", "package")),
    ).order_by(CallSession.ended_at, CallSession.id))
    for call in calls:
        events[call.app_user_id] = (call.ended_at, CallSession, call.id, "meta_json", call.meta_json["exhausted_balance"])

    plan_cache = {}
    for purchase in SubscriptionPurchase.query.join(AppUser).filter(linked_users, SubscriptionPurchase.status == "paid"):
        expires_at = _purchase_plan_snapshot(purchase, plan_cache)["expires_at"]
        if not expires_at or not since < expires_at < now:
            continue
        previous = events.get(purchase.app_user_id)
        if not previous or expires_at > previous[0]:
            events[purchase.app_user_id] = (expires_at, SubscriptionPurchase, purchase.id, "provider_payload_json", "expired")

    for user_id, (occurred_at, model, event_id, json_field, reason) in events.items():
        event = model.query.filter_by(id=event_id).populate_existing().with_for_update().first()
        user = db.session.get(AppUser, user_id, populate_existing=True)
        if not event or not user:
            db.session.rollback()
            continue
        metadata = dict(getattr(event, json_field) or {})
        sent = dict(metadata.get("balance_notices_sent") or {})
        recipients = [(channel, messenger_id) for channel, messenger_id in
                      (("telegram", user.telegram_user_id), ("max", user.max_user_id))
                      if messenger_id and sent.get(channel) != messenger_id]
        renewal_pending = reason == "expired" and occurred_at > now - timedelta(minutes=5) and (
            SubscriptionPurchase.query.filter(
                SubscriptionPurchase.app_user_id == user_id,
                SubscriptionPurchase.status == "pending",
                SubscriptionPurchase.created_at >= occurred_at,
            ).first() is not None
        )
        if recipients and not renewal_pending and not call_balance(user, now=now)["has_call_access"]:
            for channel, messenger_id in recipients:
                if _send_notice(channel, messenger_id, reason):
                    sent[channel] = messenger_id
            setattr(event, json_field, {**metadata, "balance_notices_sent": sent})
            db.session.commit()
        else:
            db.session.rollback()
