from __future__ import annotations

from datetime import datetime, timedelta
import math

from sqlalchemy import or_

from ..extensions import db
from ..models import AppUser, CallSession, PricingPlan, SubscriptionPurchase, TrialMinuteDefault, TrialMinuteGrant


def trial_minute_defaults():
    return TrialMinuteDefault.query.order_by(TrialMinuteDefault.effective_at.desc(), TrialMinuteDefault.id.desc())


def initial_trial_minutes(fallback: int, *, at: datetime | None = None,
                          defaults: list[TrialMinuteDefault] | None = None) -> int:
    if defaults is None:
        query = trial_minute_defaults()
        if at is not None:
            query = query.filter(TrialMinuteDefault.effective_at <= at)
        default = query.first()
    else:
        default = next((entry for entry in defaults if at is None or entry.effective_at <= at), None)
    return default.minutes if default else max(0, int(fallback))


def list_call_usage(user_ids: list[int]):
    return (
        db.session.query(
            CallSession.app_user_id, CallSession.corporate_page_id, CallSession.status,
            CallSession.started_at, CallSession.ended_at,
            CallSession.meta_json["call_budget_seconds"].as_integer().label("call_budget_seconds"),
        )
        .filter(CallSession.app_user_id.in_(user_ids),
                or_(CallSession.ended_at.isnot(None), CallSession.status == "finished"))
        .order_by(CallSession.started_at.asc(), CallSession.id.asc())
        .all()
    )


def _call_duration_seconds(call) -> float:
    if not call.started_at or not call.ended_at:
        return 0
    return max(0.0, (call.ended_at - call.started_at).total_seconds())


def _purchase_plan_snapshot(
    purchase: SubscriptionPurchase,
    plan_cache: dict[str, PricingPlan | None],
) -> dict:
    provider_snapshot = dict((purchase.provider_payload_json or {}).get("pricing_plan") or {})
    plan_code = purchase.plan_code or ""

    if plan_code not in plan_cache:
        plan_cache[plan_code] = PricingPlan.query.filter_by(code=plan_code).first() if plan_code else None

    plan = plan_cache.get(plan_code)
    kind = provider_snapshot.get("kind") or (plan.kind if plan else None) or "call_package"
    minutes_included = provider_snapshot.get("minutes_included")
    if minutes_included is None:
        minutes_included = provider_snapshot.get("calls_included")
    if minutes_included is None and plan:
        minutes_included = plan.calls_included

    period_days = provider_snapshot.get("period_days")
    if period_days is None and plan:
        period_days = plan.period_days

    description = provider_snapshot.get("description") or (plan.description if plan else "") or ""
    paid_at = purchase.paid_at or purchase.created_at
    expires_at = None
    if kind == "unlimited" and paid_at and period_days:
        expires_at = paid_at + timedelta(days=int(period_days))

    return {
        "purchase": purchase,
        "kind": kind,
        "minutes_included": int(minutes_included or 0) if minutes_included is not None else 0,
        "period_days": int(period_days or 0) if period_days is not None else 0,
        "description": description,
        "paid_at": paid_at,
        "expires_at": expires_at,
        "purchase_id": purchase.id,
        "cloudpayments_token": purchase.cloudpayments_token,
        "subscription_id": purchase.cloudpayments_subscription_id,
        "subscription_status": purchase.subscription_status,
        "next_transaction_at": purchase.next_transaction_at or expires_at,
        "canceled_at": purchase.canceled_at,
    }


def _find_active_unlimited_bucket(unlimited_buckets: list[dict], at: datetime) -> dict | None:
    return next(
        (
            bucket
            for bucket in unlimited_buckets
            if bucket["paid_at"]
            and bucket["paid_at"] <= at
            and bucket["expires_at"]
            and bucket["expires_at"] >= at
        ),
        None,
    )


def build_user_access_state(
    user: AppUser | None,
    *,
    trial_minutes_limit: int,
    purchases: list[SubscriptionPurchase] | None = None,
    calls: list | None = None,
    trial_grants: list[TrialMinuteGrant] | None = None,
    trial_defaults: list[TrialMinuteDefault] | None = None,
    plan_cache: dict[str, PricingPlan | None] | None = None,
    now: datetime | None = None,
) -> dict:
    empty_state = {
        "trial_total_minutes": max(0, int(trial_minutes_limit)),
        "trial_remaining_minutes": 0,
        "trial_used_minutes": 0,
        "trial_remaining_seconds": 0,
        "call_budget_seconds": 0,
        "trial_calls_tried": False,
        "package_total_minutes": 0,
        "package_remaining_minutes": 0,
        "package_used_minutes": 0,
        "has_call_access": False,
        "current_subscription": None,
    }
    if not user:
        return empty_state
    now = now or datetime.utcnow()

    if purchases is None:
        purchases = (
            SubscriptionPurchase.query.filter_by(app_user_id=user.id, status="paid")
            .order_by(SubscriptionPurchase.paid_at.asc(), SubscriptionPurchase.created_at.asc(), SubscriptionPurchase.id.asc())
            .all()
        )
    if calls is None:
        calls = list_call_usage([user.id])
    if trial_grants is None:
        trial_grants = TrialMinuteGrant.query.filter_by(app_user_id=user.id).all()

    if plan_cache is None:
        plan_cache = {}
    package_buckets = []
    unlimited_buckets = []
    for purchase in purchases:
        snapshot = _purchase_plan_snapshot(purchase, plan_cache)
        if snapshot["kind"] == "unlimited":
            unlimited_buckets.append(snapshot)
        else:
            package_buckets.append(
                {
                    **snapshot,
                    "minutes_total": snapshot["minutes_included"],
                    "seconds_remaining": snapshot["minutes_included"] * 60,
                }
            )

    trial_remaining_seconds = initial_trial_minutes(
        trial_minutes_limit, at=user.created_at, defaults=trial_defaults,
    ) * 60
    trial_total_minutes = trial_remaining_seconds // 60
    pending_grants = sorted(
        (grant for grant in trial_grants if grant.granted_at <= now),
        key=lambda grant: grant.granted_at, reverse=True,
    )
    trial_total_minutes += sum(grant.minutes for grant in pending_grants)
    legacy_trial_seconds = 5 * 60
    trial_calls_tried = False

    for call in calls:
        if call.corporate_page_id or call.status == "failed":
            continue
        elapsed_seconds = _call_duration_seconds(call)
        budget = (call.meta_json or {}).get("call_budget_seconds") if isinstance(call, CallSession) else call.call_budget_seconds
        if budget is not None:
            elapsed_seconds = min(elapsed_seconds, budget)
        call_started_at = call.started_at or call.ended_at or datetime.utcnow()
        while pending_grants and pending_grants[-1].granted_at <= call_started_at:
            trial_remaining_seconds += pending_grants.pop().minutes * 60
        active_unlimited = _find_active_unlimited_bucket(unlimited_buckets, call_started_at)
        if (
            not active_unlimited
            and trial_remaining_seconds > 0
            and call.status == "finished"
            and call.started_at and call.ended_at
            and call.ended_at > call.started_at
        ):
            trial_calls_tried = True
        if elapsed_seconds <= 0:
            continue
        if active_unlimited:
            # While an unlimited plan is active, we do not spend any minute balance at all:
            # neither purchased minute packages nor trial minutes.
            continue

        trial_seconds = min(trial_remaining_seconds, elapsed_seconds)
        trial_remaining_seconds -= trial_seconds
        remaining_to_bill = elapsed_seconds - trial_seconds
        if budget is None:
            # Keep historical package debits based on the original five-minute trial.
            legacy_billed_seconds = math.floor(elapsed_seconds / 60) * 60
            legacy_trial_used = min(legacy_trial_seconds, legacy_billed_seconds)
            legacy_trial_seconds -= legacy_trial_used
            remaining_to_bill = legacy_billed_seconds - legacy_trial_used

        # After trial minutes are exhausted, we start consuming purchased minute packages.
        for bucket in package_buckets:
            if remaining_to_bill <= 0:
                break
            if bucket["paid_at"] and bucket["paid_at"] > call_started_at:
                continue
            if bucket["seconds_remaining"] <= 0:
                continue
            consume = min(bucket["seconds_remaining"], remaining_to_bill)
            bucket["seconds_remaining"] -= consume
            remaining_to_bill -= consume

    trial_remaining_seconds += sum(grant.minutes * 60 for grant in pending_grants)
    active_unlimited = _find_active_unlimited_bucket(list(reversed(unlimited_buckets)), now)

    package_total_minutes = sum(bucket["minutes_total"] for bucket in package_buckets)
    package_remaining_seconds = sum(bucket["seconds_remaining"] for bucket in package_buckets)
    package_remaining_minutes = math.ceil(package_remaining_seconds / 60)
    trial_remaining_minutes = math.ceil(trial_remaining_seconds / 60)
    trial_used_minutes = trial_total_minutes - trial_remaining_minutes
    package_used_minutes = max(0, package_total_minutes - package_remaining_minutes)

    current_subscription = None
    if active_unlimited:
        purchase = active_unlimited["purchase"]
        current_subscription = {
            "purchase_id": purchase.id,
            "plan_code": purchase.plan_code,
            "plan_name": purchase.plan_name,
            "kind": "unlimited",
            "status": purchase.status,
            "amount": float(purchase.amount or 0),
            "currency": purchase.currency,
            "paid_at": active_unlimited["paid_at"],
            "expires_at": active_unlimited["expires_at"],
            "minutes_included": None,
            "remaining_minutes": None,
            "period_days": active_unlimited["period_days"],
            "description": active_unlimited["description"],
            "cloudpayments_token": active_unlimited["cloudpayments_token"],
            "subscription_id": active_unlimited["subscription_id"],
            "subscription_status": active_unlimited["subscription_status"],
            "next_transaction_at": active_unlimited["next_transaction_at"],
            "canceled_at": active_unlimited["canceled_at"],
            "auto_renew_enabled": bool(
                bool(active_unlimited["cloudpayments_token"] or active_unlimited["subscription_id"])
                and
                (active_unlimited["subscription_status"] or "active").lower() not in {"canceled", "cancelled"}
                and active_unlimited["canceled_at"] is None
            ),
        }
    elif package_remaining_minutes > 0:
        latest_package = next(
            (
                bucket
                for bucket in reversed(package_buckets)
                if bucket["seconds_remaining"] > 0
            ),
            None,
        )
        if latest_package:
            purchase = latest_package["purchase"]
            current_subscription = {
                "purchase_id": purchase.id,
                "plan_code": purchase.plan_code,
                "plan_name": purchase.plan_name,
                "kind": "call_package",
                "status": purchase.status,
                "amount": float(purchase.amount or 0),
                "currency": purchase.currency,
                "paid_at": latest_package["paid_at"],
                "expires_at": None,
                "minutes_included": package_total_minutes,
                "remaining_minutes": package_remaining_minutes,
                "period_days": None,
                "description": latest_package["description"],
                "cloudpayments_token": None,
                "subscription_id": None,
                "subscription_status": None,
                "next_transaction_at": None,
                "canceled_at": None,
                "auto_renew_enabled": False,
            }

    return {
        "trial_total_minutes": trial_total_minutes,
        "trial_remaining_minutes": trial_remaining_minutes,
        "trial_used_minutes": trial_used_minutes,
        "trial_remaining_seconds": math.ceil(trial_remaining_seconds),
        "call_budget_seconds": None if active_unlimited else math.ceil(trial_remaining_seconds + package_remaining_seconds),
        "trial_calls_tried": trial_calls_tried,
        "package_total_minutes": package_total_minutes,
        "package_remaining_minutes": package_remaining_minutes,
        "package_used_minutes": package_used_minutes,
        "has_call_access": bool(active_unlimited or package_remaining_minutes > 0 or trial_remaining_minutes > 0),
        "current_subscription": current_subscription,
    }
