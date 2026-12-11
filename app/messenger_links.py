from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


CONNECT_ACCOUNT_PAYLOAD = "connect_account"
CONNECT_ACCOUNT_LABEL = "Подключиться к аккаунту"


def _get_config_value(flask_app, key: str, default: str = "") -> str:
    if hasattr(flask_app, "config"):
        return flask_app.config.get(key, default)
    return default


def build_bot_start_url(flask_app, platform: str, payload: str = "") -> str:
    if platform == "telegram":
        link = _get_config_value(flask_app, "TG_BOT_LINK")
        bot_name = _get_config_value(flask_app, "TG_BOT_NAME").lstrip("@")
        host = "t.me"
    else:
        link = _get_config_value(flask_app, "MAX_BOT_LINK")
        bot_name = _get_config_value(flask_app, "MAX_BOT_ID").lstrip("@")
        host = "max.ru"
    parts = urlsplit(link or (f"https://{host}/{bot_name}" if bot_name else ""))
    if parts.scheme != "https" or parts.hostname != host or not parts.path.strip("/"):
        return ""
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.pop("startapp", None)
    if payload:
        query["start"] = payload
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def build_connect_account_url(flask_app, platform: str) -> str:
    base = _get_config_value(flask_app, "PUBLIC_BASE_URL", "http://127.0.0.1:5000")
    return f"{base.rstrip('/')}/connect-account/{platform}"


def max_connect_account_button(flask_app) -> dict:
    button = {"type": "open_app", "text": CONNECT_ACCOUNT_LABEL, "payload": CONNECT_ACCOUNT_PAYLOAD}
    bot_url = build_bot_start_url(flask_app, "max")
    if bot_url:
        button["web_app"] = urlsplit(bot_url).path.strip("/")
    return {"type": "inline_keyboard", "payload": {"buttons": [[button]]}}


def build_miniapp_url(flask_app, slug: str, *, platform: str) -> str:
    base_url = _get_config_value(flask_app, "PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/") + "/"
    if platform == "max":
        max_base = _resolve_max_app_base(flask_app)
        return urljoin(max_base.rstrip("/") + "/", slug)
    return urljoin(base_url, f"miniapp/{slug}?source=telegram-miniapp")


def build_picker_url(flask_app, *, platform: str) -> str:
    base_url = _get_config_value(flask_app, "PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/") + "/"
    if platform == "max":
        max_base = _resolve_max_app_base(flask_app)
        return max_base.rstrip("/")
    return urljoin(base_url, "miniapp?source=telegram-miniapp")


def build_heroes_url(flask_app, *, platform: str) -> str:
    if platform == "max":
        max_base = _resolve_max_app_base(flask_app)
        return urljoin(max_base.rstrip("/") + "/", "heroes")
    return f"{_get_config_value(flask_app, 'PUBLIC_BASE_URL', 'http://127.0.0.1:5000').rstrip('/')}/miniapp/heroes?source=telegram-miniapp"


def build_voices_url(flask_app, *, platform: str) -> str:
    if platform == "max":
        max_base = _resolve_max_app_base(flask_app)
        return urljoin(max_base.rstrip("/") + "/", "voices")
    return f"{_get_config_value(flask_app, 'PUBLIC_BASE_URL', 'http://127.0.0.1:5000').rstrip('/')}/miniapp/voices?source=telegram-miniapp"


def _resolve_max_app_base(flask_app) -> str:
    raw_link = (_get_config_value(flask_app, "MAX_BOT_APP_LINK", "/max/miniapp") or "/max/miniapp").strip()
    public_base = _get_config_value(flask_app, "PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/") + "/"
    if raw_link.startswith("http://") or raw_link.startswith("https://"):
        return raw_link
    return urljoin(public_base, raw_link.lstrip("/"))
