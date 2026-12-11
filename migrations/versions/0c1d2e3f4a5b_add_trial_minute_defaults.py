"""Store the trial allowance in effect at account registration."""
from alembic import op
import sqlalchemy as sa

revision = "0c1d2e3f4a5b"
down_revision = "9b0c1d2e3f4a"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("trial_minute_default"):
        op.create_table(
            "trial_minute_default",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("minutes", sa.Integer(), sa.CheckConstraint("minutes >= 0"), nullable=False),
            sa.Column("effective_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_trial_minute_default_effective_at", "trial_minute_default", ["effective_at"])


def downgrade():
    op.drop_table("trial_minute_default")
