"""Create the trial minute grant and default tables on an existing installation."""
import os

from app import create_app
from app.extensions import db
from app.models import TrialMinuteDefault, TrialMinuteGrant


def main():
    os.environ["APP_ENABLE_RECURRING_WORKER"] = "false"
    app = create_app()
    with app.app_context(), db.engine.begin() as connection:
        db.metadata.create_all(bind=connection, tables=[TrialMinuteDefault.__table__, TrialMinuteGrant.__table__])
    print("Trial minute tables ready")


if __name__ == "__main__":
    main()
