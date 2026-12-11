"""Create the trial minute grant table on an existing installation."""
import os

from app import create_app
from app.extensions import db
from app.models import TrialMinuteGrant


def main():
    os.environ["APP_ENABLE_RECURRING_WORKER"] = "false"
    app = create_app()
    with app.app_context(), db.engine.begin() as connection:
        TrialMinuteGrant.__table__.create(connection, checkfirst=True)
    print("Trial minute grant table ready")


if __name__ == "__main__":
    main()
