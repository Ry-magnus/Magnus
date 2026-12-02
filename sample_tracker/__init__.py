import os

import click
from flask import Flask

from . import db


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "change-me-in-production"),
        DATABASE=os.environ.get("SAMPLE_TRACKER_DB", os.path.join(app.instance_path, "samples.db")),
        # Package tracking (see tracking.py).
        TRACKING_PROVIDER=os.environ.get("TRACKING_PROVIDER", ""),
        SHIP24_API_KEY=os.environ.get("SHIP24_API_KEY", ""),
        TRACKING_REFRESH_MINUTES=int(os.environ.get("TRACKING_REFRESH_MINUTES", 30)),
        TRACKING_BACKGROUND=os.environ.get("TRACKING_BACKGROUND", "1") != "0",
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(app.instance_path, exist_ok=True)

    app.teardown_appcontext(db.close_db)
    with app.app_context():
        db.init_db()

    from .packages import bp as packages_bp
    from .views import bp

    app.register_blueprint(bp)
    app.register_blueprint(packages_bp)

    from . import tracking

    @app.cli.command("refresh-packages")
    @click.option("--all", "force", is_flag=True, help="Refresh every active package, not just those due.")
    def refresh_packages_command(force):
        """Fetch the latest carrier status for active packages (for use from cron)."""
        n = tracking.refresh_due(interval_minutes=0 if force else None)
        click.echo(f"Refreshed {n} package(s).")

    # The Flask debug reloader runs the app twice; only start the refresher in the serving process.
    reloader_parent = os.environ.get("DEBUG") and os.environ.get("WERKZEUG_RUN_MAIN") != "true"
    if app.config["TRACKING_BACKGROUND"] and not app.config.get("TESTING") and not reloader_parent:
        tracking.start_background_refresher(app)
    return app
