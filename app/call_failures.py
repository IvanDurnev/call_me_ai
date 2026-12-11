"""Capacity errors and accounting for calls rejected before connecting."""

from datetime import datetime

BUSY_MESSAGE = "Все линии заняты. Попробуйте чуть позже"
BUSY_CODE = "provider_busy"
BUSY_CLOSE = 1013

_QUOTA_CODES = {
    "resource_exhausted", "rate_limit_exceeded", "rate_limit_error", "quota_exceeded",
    "too_many_concurrent_requests", "concurrency_limit_exceeded", "daily_limit_exceeded",
    "daily_call_limit_exceeded", "system_busy",
}
_QUOTA_PHRASES = (
    "quota exceeded", "exceeded quota", "too many concurrent", "concurrency limit",
    "daily call limit", "daily limit exceeded", "rate limit exceeded",
)


class ProviderBusy(Exception):
    pass


def is_quota_error(error):
    if isinstance(error, ProviderBusy):
        return True
    if isinstance(error, BaseException):
        # ElevenLabs wraps HTTPStatusError in ValueError. Inspect its cause
        # without returning the upstream body to the user.
        cause = error.__cause__ or error
        return (getattr(cause, "status_code", None) == 429
                or getattr(getattr(cause, "response", None), "status_code", None) == 429)
    if isinstance(error, dict):
        return any(is_quota_error(error.get(field)) for field in
                   ("error", "detail", "code", "status", "type", "message", "reason"))
    if isinstance(error, str):
        value = error.strip().lower()
        return value in _QUOTA_CODES or any(phrase in value for phrase in _QUOTA_PHRASES)
    return error == 429


def mark_unconnected_failed(call, reason):
    if call.ended_at or (call.meta_json or {}).get("connected_at"):
        return
    call.started_at = call.ended_at = datetime.utcnow()
    call.status = "failed"
    call.meta_json = {**(call.meta_json or {}), "ended_by": reason}
