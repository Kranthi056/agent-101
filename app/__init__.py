"""Flask application factory for Website, SSL & Domain Renewal Intelligence Agent."""

from __future__ import annotations

import logging
import os
from dotenv import load_dotenv
from flask import Flask, jsonify
from flask_wtf.csrf import CSRFError

from app.config import BASE_DIR, CONFIG_MAP
from app.extensions import csrf, login_manager

_SQLITE_FK_LISTENER_REGISTERED = False


def _register_sqlite_foreign_keys_listener() -> None:
    """Register SQLite PRAGMA foreign_keys=ON listener strictly in SQLite mode."""
    global _SQLITE_FK_LISTENER_REGISTERED
    if _SQLITE_FK_LISTENER_REGISTERED:
        return
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    @event.listens_for(Engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        """Ensure SQLite enforces ON DELETE CASCADE / SET NULL referential integrity."""
        module_name = dbapi_connection.__class__.__module__
        if "sqlite" in module_name:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    _SQLITE_FK_LISTENER_REGISTERED = True


def create_app(config_name: str | None = None) -> Flask:
    load_dotenv()

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )

    env_name = config_name or os.getenv("FLASK_ENV", "development")
    config_cls = CONFIG_MAP.get(env_name, CONFIG_MAP["development"])
    app.config.from_object(config_cls)
    if env_name == "production" and not (os.getenv("SECRET_KEY") or "").strip():
        raise RuntimeError(
            "SECRET_KEY environment variable must be explicitly configured when FLASK_ENV=production."
        )
    config_cls.ensure_directories()

    from database.config import (
        MySQLConfig,
        get_database_backend,
        is_mysql_auth_extensions_enabled,
    )
    from database.pool import init_pool

    database_backend = get_database_backend()
    app.config["DATABASE_BACKEND"] = database_backend
    app.config["MYSQL_AUTH_EXTENSIONS_ENABLED"] = is_mysql_auth_extensions_enabled()
    app.config["MYSQL_FOUNDATION_ONLY"] = False
    app.config["MYSQL_DUAL_TRACK_ENABLED"] = database_backend == "mysql"

    csrf.init_app(app)
    login_manager.init_app(app)

    if database_backend == "mysql":
        # Strictly fail closed if MySQL env vars are missing/invalid — never fall back to SQLite.
        mysql_cfg = MySQLConfig.from_env(enforce_backend_mysql=True)
        app.extensions["mysql_pool"] = init_pool(mysql_cfg)
        logging.getLogger(__name__).info(
            "DATABASE_BACKEND=mysql active: PyMySQL pool initialized for database '%s'. "
            "SQLAlchemy/Flask-Migrate are NOT initialized in MySQL mode. "
            "No automatic fallback to SQLite and no automatic migrations were performed.",
            mysql_cfg.database,
        )
    else:
        from app.extensions import db, migrate

        _register_sqlite_foreign_keys_listener()
        # Initialize legacy SQLite extensions (render_as_batch=True enables safe SQLite ALTER migrations)
        db.init_app(app)
        migrate.init_app(
            app,
            db,
            directory=str(BASE_DIR / "migrations"),
            render_as_batch=True,
        )
        # Register all models so SQLAlchemy metadata & Alembic detect every table
        from app import models  # noqa: F401

    @login_manager.user_loader
    def load_user(user_id: str):
        if app.config.get("DATABASE_BACKEND") == "mysql" and "mysql_pool" in app.extensions:
            from flask import session
            from app.repositories.user_repository import UserRepository
            from app.services.auth_mysql_service import load_auth_user_from_mysql

            repo = UserRepository(
                pool=app.extensions["mysql_pool"],
                include_auth_extensions=bool(app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
            )
            return load_auth_user_from_mysql(
                user_id,
                repo=repo,
                expected_session_version=session.get("auth_session_version"),
            )

        from app.extensions import db
        from app.models.user import User
        from app.services.retention_service import is_record_accessible

        user = db.session.get(User, int(user_id))
        if not is_record_accessible(user):
            return None
        return user

    @app.before_request
    def enforce_retention_on_request():
        """Ensure expired records/workbooks are purged immediately even after downtime."""
        from flask import request

        if request.endpoint == "static" or app.config.get("SKIP_AUTO_PURGE_BEFORE_REQUEST", False):
            return
        if app.config.get("DATABASE_BACKEND") == "mysql":
            pool = app.extensions.get("mysql_pool")
            if pool is None:
                return
            try:
                from app.services.retention_mysql_service import purge_if_any_expired_mysql

                purge_if_any_expired_mysql(
                    pool=pool,
                    include_auth_extensions=bool(app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
                )
            except Exception:
                # Skip silently only before initial migrations have created tables
                logging.getLogger(__name__).debug("Skipped MySQL before_request retention check.", exc_info=True)
            return

        from app.extensions import db
        from app.services.retention_service import purge_if_any_expired

        try:
            purge_if_any_expired()
        except Exception:
            # Skip silently only before initial migrations have created tables
            db.session.rollback()

    @login_manager.unauthorized_handler
    def unauthorized():
        from flask import redirect, request, url_for

        if request.path.startswith("/api/"):
            return jsonify({"error": "Authentication required."}), 401
        return redirect(url_for("auth.login_page"))

    # Register blueprints
    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.domain_renewals import domain_renewals_bp
    from app.routes.firebase_realtime import firebase_realtime_bp
    from app.routes.gmail_notifications import gmail_notifications_bp
    from app.routes.messages import messages_bp
    from app.routes.monitoring import monitoring_bp
    from app.routes.push_notifications import push_notifications_bp
    from app.routes.renewal_agent import renewal_agent_bp
    from app.routes.ssl_monitoring import ssl_monitoring_bp
    from app.routes.workbooks import workbooks_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(domain_renewals_bp)
    app.register_blueprint(firebase_realtime_bp)
    app.register_blueprint(gmail_notifications_bp)
    app.register_blueprint(messages_bp)
    app.register_blueprint(monitoring_bp)
    app.register_blueprint(push_notifications_bp)
    app.register_blueprint(renewal_agent_bp)
    app.register_blueprint(ssl_monitoring_bp)
    app.register_blueprint(workbooks_bp)

    @app.route("/health", methods=["GET"])
    def health_check():
        """Public non-sensitive liveness probe for reverse proxies and process monitors."""
        resp = jsonify({"status": "ok"})
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp, 200

    # Security response headers
    @app.after_request
    def apply_security_headers(response):
        from flask import request

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        if app.config.get("SESSION_COOKIE_SECURE"):
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        elif request.path.startswith("/verify/email/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # Consistent JSON error handlers
    @app.errorhandler(CSRFError)
    def handle_csrf_error(exc: CSRFError):
        return jsonify({"error": f"CSRF verification failed: {exc.description}"}), 400

    @app.errorhandler(413)
    def handle_file_too_large(_exc):
        max_mb = app.config.get("MAX_UPLOAD_MB", 10)
        return jsonify({"error": f"Uploaded file exceeds the {max_mb} MB limit."}), 413

    @app.errorhandler(500)
    def handle_internal_error(exc):
        from flask import request

        logging.getLogger(__name__).exception("Unhandled server error on %s", request.path)
        if request.path.startswith("/api/"):
            return jsonify({"error": "Internal server error."}), 500
        return "Internal server error.", 500

    # Explicit CLI commands (never silently drop/recreate an existing DB on startup)
    @app.cli.command("init-db")
    def init_db_command():
        """Safely initialize missing tables (SQLite only; MySQL uses migration_runner)."""
        if app.config.get("DATABASE_BACKEND") == "mysql":
            import click

            raise click.ClickException(
                "DATABASE_BACKEND=mysql uses explicit SQL migrations. "
                "Run: python -m database.migration_runner upgrade --confirm-backup"
            )
        from app.extensions import db

        with app.app_context():
            db.create_all()
            from app.models.setting import ensure_default_settings
            from app.services.auth_service import sync_env_admin_if_configured

            ensure_default_settings()
            sync_env_admin_if_configured()
            print("Database initialized safely (existing data preserved).")

    @app.cli.command("purge-expired")
    def purge_expired_command():
        """Run the central 10-day complete-deletion retention purge."""
        with app.app_context():
            if app.config.get("DATABASE_BACKEND") == "mysql":
                from app.services.retention_mysql_service import purge_expired_data_mysql

                result = purge_expired_data_mysql(
                    pool=app.extensions["mysql_pool"],
                    include_auth_extensions=bool(app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
                )
            else:
                from app.services.retention_service import purge_expired_data

                result = purge_expired_data()
            print(f"Purge completed: {result}")

    @app.cli.command("create-admin")
    def create_admin_command():
        """Interactively create a fresh SUPER_ADMIN only when no valid admin exists."""
        import click

        with app.app_context():
            if app.config.get("DATABASE_BACKEND") == "mysql":
                from app.repositories.user_repository import UserRepository
                from app.services.auth_mysql_service import (
                    create_super_admin_mysql,
                    has_valid_admin_mysql,
                )

                repo = UserRepository(
                    pool=app.extensions["mysql_pool"],
                    include_auth_extensions=bool(app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
                )
                if has_valid_admin_mysql(repo=repo):
                    raise click.ClickException(
                        "A valid non-expired administrator already exists. Normal authentication is enforced."
                    )
                email = click.prompt("Administrator email")
                full_name = click.prompt("Full name", default="Administrator")
                password = click.prompt("Password (min 10 chars)", hide_input=True, confirmation_prompt=True)
                user, err = create_super_admin_mysql(email, full_name, password, repo=repo)
                if err:
                    raise click.ClickException(err)
                print(f"Created SUPER_ADMIN '{user.email}' (expires in 10 days).")
                return

            from app.services.auth_service import create_super_admin_record, has_valid_admin

            if has_valid_admin():
                raise click.ClickException(
                    "A valid non-expired administrator already exists. Normal authentication is enforced."
                )
            email = click.prompt("Administrator email")
            full_name = click.prompt("Full name", default="Administrator")
            password = click.prompt("Password (min 10 chars)", hide_input=True, confirmation_prompt=True)
            user, err = create_super_admin_record(email, full_name, password)
            if err:
                raise click.ClickException(err)
            print(f"Created SUPER_ADMIN '{user.email}' (expires in 10 days).")

    @app.cli.command("monitoring-run")
    def monitoring_run_command():
        """Execute one explicit scheduled monitoring cycle (domain calc + SSL inspection)."""
        import json

        with app.app_context():
            if app.config.get("DATABASE_BACKEND") == "mysql":
                import click

                raise click.ClickException(
                    "DATABASE_BACKEND=mysql uses the MySQL background workers for monitoring cycles. "
                    "Run: python scheduler_worker.py --once (enqueue) and python monitoring_worker.py --once (execute)."
                )
            from app.services.monitoring_core import SOURCE_MANUAL
            from app.services.monitoring_service import MonitoringError, run_monitoring_cycle

            try:
                result = run_monitoring_cycle(SOURCE_MANUAL)
                print(json.dumps(result, indent=2, default=str))
            except MonitoringError as exc:
                import click

                raise click.ClickException(f"{exc.code}: {exc}")

    @app.cli.command("monitoring-status")
    def monitoring_status_command():
        """Print the live scheduler lease and latest monitoring run summary."""
        import json

        with app.app_context():
            if app.config.get("DATABASE_BACKEND") == "mysql":
                import click

                pool = app.extensions.get("mysql_pool")
                if pool is None:
                    raise click.ClickException("DATABASE_BACKEND=mysql is active, but mysql_pool is not initialized.")
                from app.services.monitoring_mysql_service import get_scheduler_status_mysql

                print(json.dumps(get_scheduler_status_mysql(pool, app_config=app.config), indent=2, default=str))
                return
            from app.services.monitoring_service import get_scheduler_status_snapshot

            print(json.dumps(get_scheduler_status_snapshot(), indent=2, default=str))

    @app.cli.command("notifications-run-once")
    def notifications_run_once_command():
        """Execute one explicit email + Web Push notification delivery cycle."""
        import json

        with app.app_context():
            if app.config.get("DATABASE_BACKEND") == "mysql":
                import click

                pool = app.extensions.get("mysql_pool")
                if pool is None:
                    raise click.ClickException("DATABASE_BACKEND=mysql is active, but mysql_pool is not initialized.")
                from app.services.gmail_mysql_service import process_email_delivery_cycle_mysql
                from app.services.push_mysql_service import process_push_delivery_cycle_mysql

                try:
                    email_summary = process_email_delivery_cycle_mysql(pool=pool, config=dict(app.config))
                except Exception as exc:
                    email_summary = {"status": "ERROR", "error": str(exc)}
                try:
                    push_summary = process_push_delivery_cycle_mysql(pool=pool, config=dict(app.config))
                except Exception as exc:
                    push_summary = {"status": "ERROR", "error": str(exc)}
                print(json.dumps({"email": email_summary, "push": push_summary}, indent=2, default=str))
                return

            from app.services.email_delivery_service import process_email_delivery_cycle
            from app.services.push_delivery_service import process_push_delivery_cycle

            try:
                email_summary = process_email_delivery_cycle()
            except Exception as exc:
                email_summary = {"status": "ERROR", "error": str(exc)}
            try:
                push_summary = process_push_delivery_cycle()
            except Exception as exc:
                push_summary = {"status": "ERROR", "error": str(exc)}
            print(json.dumps({"email": email_summary, "push": push_summary}, indent=2, default=str))

    @app.cli.command("notifications-status")
    def notifications_status_command():
        """Print Gmail OAuth connection, Web Push readiness, worker status, and queue counts."""
        import json

        with app.app_context():
            if app.config.get("DATABASE_BACKEND") == "mysql":
                import click

                pool = app.extensions.get("mysql_pool")
                if pool is None:
                    raise click.ClickException("DATABASE_BACKEND=mysql is active, but mysql_pool is not initialized.")
                from app.repositories.gmail_repository import GmailRepository
                from app.repositories.notification_repository import NotificationRepository
                from app.services.gmail_mysql_service import (
                    get_email_worker_status_snapshot_mysql,
                    get_gmail_status_snapshot_mysql,
                )
                from app.services.push_mysql_service import get_push_status_snapshot_mysql

                cfg = dict(app.config)
                print(
                    json.dumps(
                        {
                            "gmail": get_gmail_status_snapshot_mysql(
                                pool=pool, config=cfg, include_admin_details=False
                            ),
                            "worker": get_email_worker_status_snapshot_mysql(pool=pool),
                            "counts": GmailRepository(pool=pool).count_deliveries_by_status(),
                            "push": get_push_status_snapshot_mysql(
                                pool=pool, config=cfg, include_admin_details=False
                            ),
                            "push_counts": NotificationRepository(pool=pool).count_deliveries_by_status(
                                include_all=True
                            ),
                        },
                        indent=2,
                        default=str,
                    )
                )
                return

            from app.services.email_delivery_service import (
                get_email_delivery_counts,
                get_email_worker_status_snapshot,
            )
            from app.services.gmail_oauth_service import get_gmail_status_snapshot
            from app.services.push_delivery_service import (
                get_push_delivery_counts,
                get_push_status_snapshot,
            )

            print(
                json.dumps(
                    {
                        "gmail": get_gmail_status_snapshot(include_admin_details=False),
                        "worker": get_email_worker_status_snapshot(),
                        "counts": get_email_delivery_counts(),
                        "push": get_push_status_snapshot(include_admin_details=False),
                        "push_counts": get_push_delivery_counts(include_all=True),
                    },
                    indent=2,
                    default=str,
                )
            )

    return app
