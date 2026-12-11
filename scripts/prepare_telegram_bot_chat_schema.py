"""Create Telegram chatbot settings and conversation tables on an existing installation."""
from __future__ import annotations

import os

from sqlalchemy import inspect

from app import create_app
from app.extensions import db
from app.models import TelegramBotSettings, TelegramBotTurn


def main():
    os.environ["APP_ENABLE_RECURRING_WORKER"] = "false"
    app = create_app()
    tables = [TelegramBotSettings.__table__, TelegramBotTurn.__table__]
    with app.app_context(), db.engine.begin() as connection:
        inspector = inspect(connection)
        for table in tables:
            if inspector.has_table(table.name):
                missing = set(table.columns.keys()) - {column["name"] for column in inspector.get_columns(table.name)}
                if missing:
                    raise RuntimeError(f"{table.name}: missing columns {sorted(missing)}")
        db.metadata.create_all(bind=connection, tables=tables, checkfirst=True)
    print("Telegram chatbot tables ready")


if __name__ == "__main__":
    main()
