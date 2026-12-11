"""Allow each messenger's linking URL to be revoked separately."""
from alembic import op
import sqlalchemy as sa

revision = "7f8a9b0c1d2e"
down_revision = "6e7f8a9b0c1d"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("app_user")}
    indexes = {index["name"] for index in inspector.get_indexes("app_user")}
    for column in ("telegram_link_uuid", "max_link_uuid"):
        if column not in columns:
            op.add_column("app_user", sa.Column(column, sa.String(36), nullable=True))
        index = f"ix_app_user_{column}"
        if index not in indexes:
            op.create_index(index, "app_user", [column], unique=True)


def downgrade():
    with op.batch_alter_table("app_user") as batch:
        for column in ("telegram_link_uuid", "max_link_uuid"):
            batch.drop_index(f"ix_app_user_{column}")
            batch.drop_column(column)
