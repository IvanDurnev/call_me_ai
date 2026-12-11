from __future__ import annotations

from flask import current_app, request
from itsdangerous import BadData, URLSafeTimedSerializer

from .extensions import db
from .models import AppUser

MAX_SESSION_COOKIE = "__Host-max_miniapp"
MAX_SESSION_LIFETIME = 3600
MAX_SESSION_READ_ENDPOINTS = {
    "main.max_index", "main.max_miniapp", "main.max_call_availability", "main.max_miniapp_session",
}
MAX_SESSION_SAME_ORIGIN_ENDPOINTS = {
    "main.start_call_session_api", "main.call_session_connected_api", "main.finish_call_session_api",
    "yandex_call", "elevenlabs_relay", "call_socket",
}


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt="max-miniapp-session")


def _link_identity(user: AppUser) -> list:
    return [user.id, user.max_user_id, user.max_link_uuid]


def set_max_miniapp_session(response, user: AppUser) -> None:
    response.set_cookie(
        MAX_SESSION_COOKIE, _serializer().dumps(_link_identity(user)), max_age=MAX_SESSION_LIFETIME,
        path="/", secure=True, httponly=True, samesite="None", partitioned=True,
    )


def clear_max_miniapp_session(response) -> None:
    response.delete_cookie(
        MAX_SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="None", partitioned=True,
    )


def current_max_miniapp_user() -> AppUser | None:
    token = request.cookies.get(MAX_SESSION_COOKIE)
    if not token:
        return None
    if request.endpoint in MAX_SESSION_SAME_ORIGIN_ENDPOINTS:
        if request.headers.get("Origin") != f"https://{request.host}":
            return None
    elif request.endpoint not in MAX_SESSION_READ_ENDPOINTS:
        return None
    try:
        user_id, max_user_id, link_key = _serializer().loads(token, max_age=MAX_SESSION_LIFETIME)
    except (BadData, TypeError, ValueError):
        return None
    if type(user_id) is not int or type(max_user_id) is not int:
        return None
    user = db.session.get(AppUser, user_id)
    if user and _link_identity(user) == [user_id, max_user_id, link_key]:
        return user
    return None
