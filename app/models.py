from __future__ import annotations

from datetime import datetime
import hashlib
import uuid as uuid_lib

from werkzeug.security import check_password_hash, generate_password_hash

from .extensions import db


class AdminUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(128), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


class AppUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_uuid = db.Column(db.String(36), nullable=False, unique=True, index=True, default=lambda: str(uuid_lib.uuid4()))
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    phone = db.Column(db.String(64), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    telegram_user_id = db.Column(db.BigInteger, nullable=True, unique=True, index=True)
    telegram_username = db.Column(db.String(255), nullable=True)
    max_user_id = db.Column(db.BigInteger, nullable=True, unique=True, index=True)
    telegram_link_uuid = db.Column(db.String(36), nullable=True, unique=True, index=True)
    max_link_uuid = db.Column(db.String(36), nullable=True, unique=True, index=True)
    consent_to_personal_data = db.Column(db.Boolean, nullable=False, default=False)
    consented_at = db.Column(db.DateTime, nullable=True)
    email_verified = db.Column(db.Boolean, nullable=False, default=False)
    email_verified_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class TrialMinuteGrant(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=False, index=True)
    reference = db.Column(db.String(128), nullable=False, unique=True)
    minutes = db.Column(db.Integer, db.CheckConstraint("minutes > 0"), nullable=False)
    granted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class TrialMinuteDefault(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    minutes = db.Column(db.Integer, db.CheckConstraint("minutes >= 0"), nullable=False)
    effective_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class EmailCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    email = db.Column(db.String(255), nullable=False, index=True)
    purpose = db.Column(db.String(32), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    consumed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    @staticmethod
    def hash_code(code: str) -> str:
        return hashlib.sha256(code.encode("utf-8")).hexdigest()

    def matches(self, code: str) -> bool:
        return self.code_hash == self.hash_code(code)


class MobileAuthToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=False, index=True)
    access_token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    refresh_token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    device_name = db.Column(db.String(255), nullable=True)
    last_used_at = db.Column(db.DateTime, nullable=True)
    access_expires_at = db.Column(db.DateTime, nullable=False)
    refresh_expires_at = db.Column(db.DateTime, nullable=False)
    revoked_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    @staticmethod
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def matches_access_token(self, token: str) -> bool:
        return self.access_token_hash == self.hash_token(token)

    def matches_refresh_token(self, token: str) -> bool:
        return self.refresh_token_hash == self.hash_token(token)


class ChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=False, index=True)
    character_slug = db.Column(db.String(64), nullable=False, index=True)
    role = db.Column(db.String(32), nullable=False)
    text = db.Column(db.Text, nullable=False)
    source = db.Column(db.String(32), nullable=False, default="mobile")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class ChatOperation(db.Model):
    """Idempotency record and short-lived per-conversation write lock."""
    id = db.Column(db.Integer, primary_key=True)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=False, index=True)
    character_slug = db.Column(db.String(64), nullable=False)
    request_key = db.Column(db.String(128), nullable=False)
    kind = db.Column(db.String(16), nullable=False, default="send")
    status = db.Column(db.String(16), nullable=False, default="pending")
    user_message_id = db.Column(db.Integer, db.ForeignKey("chat_message.id"), nullable=True)
    assistant_message_id = db.Column(db.Integer, db.ForeignKey("chat_message.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (
        db.UniqueConstraint("app_user_id", "request_key", name="uq_chat_operation_request"),
        db.Index("uq_chat_operation_pending", "app_user_id", "character_slug", unique=True,
                 postgresql_where=db.text("status = 'pending'"), sqlite_where=db.text("status = 'pending'")),
    )


class Hero(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(64), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    emoji = db.Column(db.String(16), nullable=False, default="AI")
    voice = db.Column(db.String(128), nullable=False, default="alloy")
    elevenlabs_voice_id = db.Column(db.String(128), nullable=True)
    elevenlabs_first_message = db.Column(db.Text, nullable=True)
    avatar_path = db.Column(db.String(512), nullable=True)
    knowledge_file_name = db.Column(db.String(255), nullable=True)
    knowledge_file_path = db.Column(db.String(512), nullable=True)
    knowledge_text = db.Column(db.Text, nullable=True)
    system_prompt = db.Column(db.Text, nullable=True)
    greeting_prompt = db.Column(db.Text, nullable=True)
    realtime_settings_json = db.Column(db.JSON, nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class BotSettings(db.Model):
    __abstract__ = True

    id = db.Column(db.Integer, primary_key=True)
    hero_id = db.Column(db.Integer, db.ForeignKey("hero.id", ondelete="SET NULL"), nullable=True)
    model = db.Column(db.String(200), nullable=True)


class MaxBotSettings(BotSettings):
    __table_args__ = (db.CheckConstraint("id = 1", name="ck_max_bot_settings_singleton"),)


class TelegramBotSettings(BotSettings):
    __table_args__ = (db.CheckConstraint("id = 1", name="ck_telegram_bot_settings_singleton"),)


class BotTurn(db.Model):
    __abstract__ = True

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(255), nullable=False, unique=True)
    dialog_key = db.Column(db.String(64), nullable=False)
    character_slug = db.Column(db.String(64), nullable=False)
    user_text = db.Column(db.Text, nullable=True)
    reply_text = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    claimed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class MaxBotTurn(BotTurn):
    __table_args__ = (db.Index("ix_max_bot_turn_dialog_hero_id", "dialog_key", "character_slug", "id"),)


class TelegramBotTurn(BotTurn):
    __table_args__ = (db.Index("ix_telegram_bot_turn_dialog_hero_id", "dialog_key", "character_slug", "id"),)


class CallSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    corporate_page_id = db.Column(db.Integer, db.ForeignKey("corporate_page.id"), nullable=True, index=True)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=True, index=True)
    telegram_user_id = db.Column(db.BigInteger, nullable=True, index=True)
    telegram_username = db.Column(db.String(255), nullable=True)
    character_slug = db.Column(db.String(64), nullable=False, index=True)
    status = db.Column(db.String(32), nullable=False, default="created")
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)
    meta_json = db.Column(db.JSON, nullable=True)

    def mark_finished(self) -> None:
        self.status = "finished"
        self.ended_at = datetime.utcnow()


class SubscriptionPurchase(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=False, index=True)
    invoice_id = db.Column(db.String(128), nullable=False, unique=True, index=True)
    plan_code = db.Column(db.String(64), nullable=False, default="test-plan")
    plan_name = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    currency = db.Column(db.String(8), nullable=False, default="RUB")
    status = db.Column(db.String(32), nullable=False, default="created", index=True)
    transaction_id = db.Column(db.String(64), nullable=True, index=True)
    paid_at = db.Column(db.DateTime, nullable=True)
    cloudpayments_token = db.Column(db.String(128), nullable=True)
    cloudpayments_subscription_id = db.Column(db.String(64), nullable=True, index=True)
    subscription_status = db.Column(db.String(32), nullable=True, index=True)
    recurring_interval = db.Column(db.String(16), nullable=True)
    recurring_period = db.Column(db.Integer, nullable=True)
    next_transaction_at = db.Column(db.DateTime, nullable=True)
    canceled_at = db.Column(db.DateTime, nullable=True)
    provider_payload_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class PricingPlan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(64), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    kind = db.Column(db.String(32), nullable=False, default="call_package", index=True)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    currency = db.Column(db.String(8), nullable=False, default="RUB")
    calls_included = db.Column(db.Integer, nullable=True)
    period_days = db.Column(db.Integer, nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class CorporatePage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    endpoint = db.Column(db.String(80), nullable=False, unique=True)
    name = db.Column(db.String(255), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    button_label = db.Column(db.String(120), nullable=False, default="Позвонить Деду Морозу")
    call_instructions = db.Column(db.Text, nullable=False, default="", server_default="")
    hero_id = db.Column(db.Integer, db.ForeignKey("hero.id"), nullable=False)
    hero = db.relationship("Hero")
    email_domains = db.Column(db.Text, nullable=False, default="")
    background_path = db.Column(db.String(512), nullable=True)
    logo_path = db.Column(db.String(512), nullable=True)
    logo_border_radius = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    font_path = db.Column(db.String(512), nullable=True)
    font_original_name = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class CorporateMembership(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    page_id = db.Column(db.Integer, db.ForeignKey("corporate_page.id"), nullable=False)
    app_user_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=False)
    source = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("page_id", "app_user_id", name="uq_corporate_member"),)


class CorporateRegistrationCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    page_id = db.Column(db.Integer, db.ForeignKey("corporate_page.id"), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False, unique=True)
    label = db.Column(db.String(32), nullable=False)
    used_by_id = db.Column(db.Integer, db.ForeignKey("app_user.id"), nullable=True)
    used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
