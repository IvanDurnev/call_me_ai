"""Add per-messenger linking keys to the production app_user table."""
from __future__ import annotations

import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa

from app import create_app
from app.extensions import db


def main():
    os.environ["APP_ENABLE_RECURRING_WORKER"] = "false"
    app = create_app()
    with app.app_context(), db.engine.begin() as connection:
        inspector = sa.inspect(connection)
        columns = {column["name"] for column in inspector.get_columns("app_user")}
        indexes = {index["name"] for index in inspector.get_indexes("app_user")}
        operations = Operations(MigrationContext.configure(connection))
        for column in ("telegram_link_uuid", "max_link_uuid"):
            if column not in columns:
                operations.add_column("app_user", sa.Column(column, sa.String(36), nullable=True))
            index = f"ix_app_user_{column}"
            if index not in indexes:
                operations.create_index(index, "app_user", [column], unique=True)
    print("Messenger linking schema ready")


if __name__ == "__main__":
    main()
