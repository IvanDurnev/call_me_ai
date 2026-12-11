"""Store Telegram chatbot settings and conversation turns."""
from alembic import op
import sqlalchemy as sa

revision = "8a9b0c1d2e3f"
down_revision = "7f8a9b0c1d2e"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("telegram_bot_settings"):
        op.create_table(
            "telegram_bot_settings",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("hero_id", sa.Integer(), sa.ForeignKey("hero.id", ondelete="SET NULL"), nullable=True),
            sa.Column("model", sa.String(200), nullable=True),
            sa.CheckConstraint("id = 1", name="ck_telegram_bot_settings_singleton"),
        )
    if not inspector.has_table("telegram_bot_turn"):
        op.create_table(
            "telegram_bot_turn",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("message_id", sa.String(255), nullable=False, unique=True),
            sa.Column("dialog_key", sa.String(64), nullable=False),
            sa.Column("character_slug", sa.String(64), nullable=False),
            sa.Column("user_text", sa.Text(), nullable=True),
            sa.Column("reply_text", sa.Text(), nullable=True),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
            sa.Column("claimed_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_telegram_bot_turn_dialog_hero_id", "telegram_bot_turn", ["dialog_key", "character_slug", "id"])


def downgrade():
    op.drop_table("telegram_bot_turn")
    op.drop_table("telegram_bot_settings")
