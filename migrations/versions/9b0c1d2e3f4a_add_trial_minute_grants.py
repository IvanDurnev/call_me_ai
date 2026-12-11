"""Store per-account grants of trial calling time."""
from alembic import op
import sqlalchemy as sa

revision = "9b0c1d2e3f4a"
down_revision = "8a9b0c1d2e3f"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("trial_minute_grant"):
        op.create_table(
            "trial_minute_grant",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("app_user_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
            sa.Column("reference", sa.String(128), nullable=False, unique=True),
            sa.Column("minutes", sa.Integer(), sa.CheckConstraint("minutes > 0"), nullable=False),
            sa.Column("granted_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_trial_minute_grant_app_user_id", "trial_minute_grant", ["app_user_id"])


def downgrade():
    op.drop_table("trial_minute_grant")
