from __future__ import annotations

from threading import Lock

from flask import current_app

from .bot_chat import complete_bot_reply, prepare_bot_reply
from .max_bot_media import prepare_user_message


dialog_locks = tuple(Lock() for _ in range(32))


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
        reply = prepare_bot_reply("max", dialog_key, message_id[:255], lambda: prepare_user_message(text, attachments, api))
        if not reply:
            return
        turn_id, reply_text = reply
        payload = {
            "text": reply_text,
            "format": "markdown",
            "attachments": [],
            "link": {"type": "reply", "mid": mid} if mid else None,
        }
        try:
            if chat_id is not None:
                api.send_message(chat_id=chat_id, body=payload)
            else:
                api.send_message(user_id=user_id, body=payload)
        except Exception as exc:
            complete_bot_reply("max", turn_id, delivered=False)
            current_app.logger.warning("MAX bot could not send a reply (%s)", type(exc).__name__)
        else:
            complete_bot_reply("max", turn_id, delivered=True)
