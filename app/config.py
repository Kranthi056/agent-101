"""Application configuration for the Website, SSL & Domain Renewal Intelligence Agent."""

from __future__ import annotations

import os
import secrets
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


class BaseConfig:
    """Shared secure defaults across all environments."""

    SECRET_KEY: str = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    DISPLAY_TIMEZONE: str = os.getenv("DISPLAY_TIMEZONE", "Asia/Kolkata")

    # Strict Option B retention policy: all retained data expires after 10 days.
    # System-level configurable, but capped so it can never exceed 10 days.
    RETENTION_DAYS: int = min(max(int(os.getenv("RETENTION_DAYS", "10")), 1), 10)

    STORAGE_DIR: Path = Path(os.getenv("STORAGE_DIR", str(BASE_DIR / "storage"))).resolve()
    ACTIVE_WORKBOOK_DIR: Path = STORAGE_DIR / "active"
    UPLOAD_STAGING_DIR: Path = STORAGE_DIR / "uploads"
    BACKUP_DIR: Path = STORAGE_DIR / "backups"
    ATTACHMENTS_DIR: Path = STORAGE_DIR / "attachments"
    DATABASE_DIR: Path = STORAGE_DIR / "database"

    SQLALCHEMY_DATABASE_URI: str = os.getenv(
        "DATABASE_URL",
        f"sqlite:///{(DATABASE_DIR / 'renewal_agent.db').as_posix()}",
    )
    SQLALCHEMY_TRACK_MODIFICATIONS: bool = False
    SQLALCHEMY_ENGINE_OPTIONS: dict = {
        "pool_pre_ping": True,
        "connect_args": {"check_same_thread": False, "timeout": 15},
    }

    # Upload validation limits
    MAX_UPLOAD_MB: int = int(os.getenv("MAX_UPLOAD_MB", "10"))
    MAX_CONTENT_LENGTH: int = MAX_UPLOAD_MB * 1024 * 1024
    ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".xlsx"})
    MAX_ZIP_UNCOMPRESSED_BYTES: int = 50 * 1024 * 1024  # 50 MB decompression cap
    MAX_ZIP_ENTRIES: int = 500
    MAX_ROWS_PER_SHEET: int = 10_000

    # Session & CSRF cookie security
    SESSION_COOKIE_HTTPONLY: bool = True
    SESSION_COOKIE_SAMESITE: str = "Lax"
    SESSION_COOKIE_SECURE: bool = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
    PERMANENT_SESSION_LIFETIME: timedelta = timedelta(hours=8)
    WTF_CSRF_TIME_LIMIT: int = 3600
    WTF_CSRF_ENABLED: bool = True

    # Optional env-configured initial admin account (never hardcoded defaults)
    ADMIN_EMAIL: str = os.getenv("ADMIN_EMAIL", "").strip().lower()
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")
    # Optional one-time setup token required by POST /setup when no valid admin exists
    SETUP_TOKEN: str = os.getenv("SETUP_TOKEN", "")

    # Identity verification policy (Prompt 5 — delivery providers remain Not Configured until Phase 6+)
    EMAIL_VERIFICATION_EXPIRY_MINUTES: int = max(5, int(os.getenv("EMAIL_VERIFICATION_EXPIRY_MINUTES", "30")))
    PHONE_OTP_EXPIRY_MINUTES: int = max(2, int(os.getenv("PHONE_OTP_EXPIRY_MINUTES", "10")))
    VERIFICATION_MAX_ATTEMPTS: int = max(1, min(int(os.getenv("VERIFICATION_MAX_ATTEMPTS", "5")), 10))
    VERIFICATION_RESEND_COOLDOWN_SECONDS: int = max(10, int(os.getenv("VERIFICATION_RESEND_COOLDOWN_SECONDS", "60")))
    VERIFICATION_MAX_REQUESTS_PER_HOUR: int = max(1, int(os.getenv("VERIFICATION_MAX_REQUESTS_PER_HOUR", "5")))
    MYSQL_AUTH_EXTENSIONS_ENABLED: bool = (
        os.getenv("MYSQL_AUTH_EXTENSIONS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    )
    EMAIL_PROVIDER_CONFIGURED: bool = False
    SMS_PROVIDER_CONFIGURED: bool = False

    # Message intake & conversation limits (Prompt 6)
    MESSAGE_MAX_LENGTH: int = max(100, min(int(os.getenv("MESSAGE_MAX_LENGTH", "2000")), 10_000))
    MESSAGE_SUBJECT_MAX_LENGTH: int = 160
    MESSAGE_REQUEST_MAX_BYTES: int = max(2048, int(os.getenv("MESSAGE_REQUEST_MAX_BYTES", "32768")))

    # Restricted SSL certificate reader limits (Prompt 8)
    SSL_READER_PORT: int = 443
    SSL_READER_CONNECT_TIMEOUT_SECONDS: float = max(
        1.0, min(float(os.getenv("SSL_READER_CONNECT_TIMEOUT_SECONDS", "5.0")), 15.0)
    )
    # Must remain False in production. Only set explicitly for approved internal/local test targets.
    SSL_READER_ALLOW_INTERNAL_TARGETS: bool = (
        os.getenv("SSL_READER_ALLOW_INTERNAL_TARGETS", "false").lower() == "true"
    )
    SSL_READER_ALLOWED_INTERNAL_HOSTS: frozenset[str] = frozenset(
        h.strip().lower()
        for h in os.getenv("SSL_READER_ALLOWED_INTERNAL_HOSTS", "").split(",")
        if h.strip()
    )

    # Daily monitoring scheduler worker settings (Prompt 10 — explicit worker only; never auto-started in web workers)
    SCHEDULER_ENABLED: bool = os.getenv("SCHEDULER_ENABLED", "true").lower() == "true"
    SCHEDULER_LEASE_SECONDS: int = max(30, min(int(os.getenv("SCHEDULER_LEASE_SECONDS", "120")), 600))
    SCHEDULER_HEARTBEAT_SECONDS: int = max(10, min(int(os.getenv("SCHEDULER_HEARTBEAT_SECONDS", "30")), 120))
    SCHEDULER_SSL_MAX_WORKERS: int = max(1, min(int(os.getenv("SCHEDULER_SSL_MAX_WORKERS", "4")), 6))
    SCHEDULER_CATCHUP_ENABLED: bool = os.getenv("SCHEDULER_CATCHUP_ENABLED", "true").lower() == "true"
    SCHEDULER_STALE_RUN_SECONDS: int = max(120, min(int(os.getenv("SCHEDULER_STALE_RUN_SECONDS", "900")), 3600))
    SCHEDULER_MAX_SLOT_ATTEMPTS: int = max(1, min(int(os.getenv("SCHEDULER_MAX_SLOT_ATTEMPTS", "2")), 3))
    SCHEDULER_SSL_BATCH_TIMEOUT_SECONDS: int = max(
        15, min(int(os.getenv("SCHEDULER_SSL_BATCH_TIMEOUT_SECONDS", "120")), 600)
    )
    MONITORING_DAILY_TIME_IST: str = os.getenv("MONITORING_DAILY_TIME_IST", "09:00").strip() or "09:00"
    MONITORING_WORKER_POLL_SECONDS: float = max(
        1.0, min(float(os.getenv("MONITORING_WORKER_POLL_SECONDS", "5.0")), 60.0)
    )
    MONITORING_WORKER_LEASE_SECONDS: int = max(
        30, min(int(os.getenv("MONITORING_WORKER_LEASE_SECONDS", "120")), 600)
    )
    MONITORING_JOB_TIMEOUT_SECONDS: float = max(
        5.0, min(float(os.getenv("MONITORING_JOB_TIMEOUT_SECONDS", "30.0")), 180.0)
    )
    MONITORING_JOB_MAX_ATTEMPTS: int = max(
        1, min(int(os.getenv("MONITORING_JOB_MAX_ATTEMPTS", "3")), 10)
    )
    MONITORING_JOB_BACKOFF_BASE_SECONDS: float = max(
        5.0, min(float(os.getenv("MONITORING_JOB_BACKOFF_BASE_SECONDS", "30.0")), 600.0)
    )
    MONITORING_JOB_BACKOFF_MAX_SECONDS: float = max(
        60.0, min(float(os.getenv("MONITORING_JOB_BACKOFF_MAX_SECONDS", "1800.0")), 86400.0)
    )
    WEBSITE_CHECK_TIMEOUT_SECONDS: float = max(
        1.0, min(float(os.getenv("WEBSITE_CHECK_TIMEOUT_SECONDS", "6.0")), 15.0)
    )
    WEBSITE_CHECK_MAX_REDIRECTS: int = max(
        0, min(int(os.getenv("WEBSITE_CHECK_MAX_REDIRECTS", "3")), 5)
    )

    # Gmail API / Google OAuth 2.0 notification settings (Prompt 11 — zero hardcoded secrets)
    GMAIL_OAUTH_CLIENT_ID: str = os.getenv("GMAIL_OAUTH_CLIENT_ID", "").strip()
    GMAIL_OAUTH_CLIENT_SECRET: str = os.getenv("GMAIL_OAUTH_CLIENT_SECRET", "").strip()
    GMAIL_OAUTH_REDIRECT_URI: str = os.getenv("GMAIL_OAUTH_REDIRECT_URI", "").strip()
    GMAIL_TOKEN_ENCRYPTION_KEY: str = os.getenv("GMAIL_TOKEN_ENCRYPTION_KEY", "").strip()
    GMAIL_OAUTH_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/gmail.send",)
    GMAIL_OAUTH_STATE_TTL_SECONDS: int = max(
        60, min(int(os.getenv("GMAIL_OAUTH_STATE_TTL_SECONDS", "600")), 900)
    )
    GMAIL_APP_BASE_URL: str = os.getenv("GMAIL_APP_BASE_URL", "").strip()

    # Dedicated email delivery worker settings (Prompt 11 — never auto-started in web workers)
    EMAIL_DELIVERY_BATCH_SIZE: int = max(1, min(int(os.getenv("EMAIL_DELIVERY_BATCH_SIZE", "20")), 100))
    EMAIL_DELIVERY_MAX_ATTEMPTS: int = max(1, min(int(os.getenv("EMAIL_DELIVERY_MAX_ATTEMPTS", "4")), 10))
    EMAIL_DELIVERY_BASE_BACKOFF_SECONDS: int = max(
        10, min(int(os.getenv("EMAIL_DELIVERY_BASE_BACKOFF_SECONDS", "60")), 600)
    )
    EMAIL_DELIVERY_MAX_BACKOFF_SECONDS: int = max(
        60, min(int(os.getenv("EMAIL_DELIVERY_MAX_BACKOFF_SECONDS", "3600")), 86400)
    )
    EMAIL_DELIVERY_POLL_SECONDS: int = max(5, min(int(os.getenv("EMAIL_DELIVERY_POLL_SECONDS", "30")), 300))
    EMAIL_DELIVERY_STALE_CLAIM_SECONDS: int = max(
        60, min(int(os.getenv("EMAIL_DELIVERY_STALE_CLAIM_SECONDS", "300")), 1800)
    )
    EMAIL_DELIVERY_LEASE_SECONDS: int = max(30, min(int(os.getenv("EMAIL_DELIVERY_LEASE_SECONDS", "120")), 600))
    EMAIL_DELIVERY_HEARTBEAT_SECONDS: int = max(
        10, min(int(os.getenv("EMAIL_DELIVERY_HEARTBEAT_SECONDS", "30")), 120)
    )

    # Incoming Gmail reply polling settings (Prompt 12.3 — explicit opt-in read-only scope)
    GMAIL_INCOMING_POLL_BATCH_SIZE: int = max(
        1, min(int(os.getenv("GMAIL_INCOMING_POLL_BATCH_SIZE", "25")), 100)
    )
    GMAIL_INCOMING_MAX_BODY_BYTES: int = max(
        4096, min(int(os.getenv("GMAIL_INCOMING_MAX_BODY_BYTES", "65536")), 262144)
    )
    VERIFICATION_RETRY_SECONDS: int = max(
        60, min(int(os.getenv("VERIFICATION_RETRY_SECONDS", "1800")), 86400)
    )
    VERIFICATION_JOB_BATCH_SIZE: int = max(
        1, min(int(os.getenv("VERIFICATION_JOB_BATCH_SIZE", "20")), 100)
    )

    # Provider-independent domain verification adapter settings (unconfigured by default)
    DOMAIN_VERIFICATION_PROVIDER: str = os.getenv("DOMAIN_VERIFICATION_PROVIDER", "").strip().lower()
    DOMAIN_RDAP_ENABLED: bool = os.getenv("DOMAIN_RDAP_ENABLED", "false").lower() == "true"
    DOMAIN_RDAP_TIMEOUT_SECONDS: float = max(
        2.0, min(float(os.getenv("DOMAIN_RDAP_TIMEOUT_SECONDS", "8.0")), 20.0)
    )
    DOMAIN_RDAP_BOOTSTRAP_URL: str = os.getenv(
        "DOMAIN_RDAP_BOOTSTRAP_URL",
        "https://data.iana.org/rdap/dns.json",
    ).strip()

    # Browser & mobile Web Push / VAPID settings (Prompt 12 — private keys strictly server-side)
    VAPID_PUBLIC_KEY: str = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    VAPID_PRIVATE_KEY: str = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    VAPID_SUBJECT: str = os.getenv("VAPID_SUBJECT", "").strip()
    PUSH_ENCRYPTION_KEY: str = os.getenv("PUSH_ENCRYPTION_KEY", "").strip()
    PUSH_REQUIRE_HTTPS: bool = os.getenv("PUSH_REQUIRE_HTTPS", "true").lower() == "true"
    PUSH_APP_BASE_URL: str = os.getenv("PUSH_APP_BASE_URL", "").strip()
    PUSH_SUBSCRIPTION_TTL_DAYS: int = min(max(int(os.getenv("PUSH_SUBSCRIPTION_TTL_DAYS", "10")), 1), 10)
    PUSH_DELIVERY_BATCH_SIZE: int = max(1, min(int(os.getenv("PUSH_DELIVERY_BATCH_SIZE", "25")), 100))
    PUSH_DELIVERY_MAX_ATTEMPTS: int = max(1, min(int(os.getenv("PUSH_DELIVERY_MAX_ATTEMPTS", "4")), 10))
    PUSH_DELIVERY_BASE_BACKOFF_SECONDS: int = max(
        10, min(int(os.getenv("PUSH_DELIVERY_BASE_BACKOFF_SECONDS", "60")), 600)
    )
    PUSH_DELIVERY_MAX_BACKOFF_SECONDS: int = max(
        60, min(int(os.getenv("PUSH_DELIVERY_MAX_BACKOFF_SECONDS", "3600")), 86400)
    )
    PUSH_DELIVERY_STALE_CLAIM_SECONDS: int = max(
        60, min(int(os.getenv("PUSH_DELIVERY_STALE_CLAIM_SECONDS", "300")), 1800)
    )

    # Multi-user Gemini AI chat & durable message queue settings (Prompt 12.4 — server-side key only)
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
    GEMINI_CHAT_MODEL: str = os.getenv("GEMINI_CHAT_MODEL", "gemini-helium").strip() or "gemini-helium"
    GEMINI_CHAT_TIMEOUT_SECONDS: float = max(
        5.0, min(float(os.getenv("GEMINI_CHAT_TIMEOUT_SECONDS", "30.0")), 120.0)
    )
    CHAT_JOB_BATCH_SIZE: int = max(1, min(int(os.getenv("CHAT_JOB_BATCH_SIZE", "8")), 32))
    CHAT_JOB_MAX_ATTEMPTS: int = max(1, min(int(os.getenv("CHAT_JOB_MAX_ATTEMPTS", "3")), 8))
    CHAT_JOB_BASE_BACKOFF_SECONDS: int = max(
        5, min(int(os.getenv("CHAT_JOB_BASE_BACKOFF_SECONDS", "15")), 300)
    )
    CHAT_JOB_MAX_BACKOFF_SECONDS: int = max(
        30, min(int(os.getenv("CHAT_JOB_MAX_BACKOFF_SECONDS", "300")), 3600)
    )
    CHAT_JOB_STALE_CLAIM_SECONDS: int = max(
        60, min(int(os.getenv("CHAT_JOB_STALE_CLAIM_SECONDS", "180")), 1800)
    )
    CHAT_JOB_POLL_SECONDS: int = max(2, min(int(os.getenv("CHAT_JOB_POLL_SECONDS", "5")), 60))
    CHAT_JOB_LEASE_SECONDS: int = max(30, min(int(os.getenv("CHAT_JOB_LEASE_SECONDS", "90")), 600))

    # Gmail polling & optional local token path (Phase 4.5 — no secrets embedded)
    GMAIL_TOKEN_STORAGE_PATH: str = os.getenv("GMAIL_TOKEN_STORAGE_PATH", "").strip()
    GMAIL_POLL_INTERVAL_SECONDS: int = max(
        60, min(int(os.getenv("GMAIL_POLL_INTERVAL_SECONDS", "300")), 3600)
    )
    GMAIL_ATTACHMENT_MAX_BYTES: int = max(
        1024, min(int(os.getenv("GMAIL_ATTACHMENT_MAX_BYTES", "1048576")), 5 * 1024 * 1024)
    )

    # Firebase Admin SDK, Auth custom-token bridge, RTDB & FCM (Phase 4.6-4.7 — manual config)
    FIREBASE_PROJECT_ID: str = os.getenv("FIREBASE_PROJECT_ID", "").strip()
    FIREBASE_SERVICE_ACCOUNT_PATH: str = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "").strip()
    FIREBASE_DATABASE_URL: str = os.getenv("FIREBASE_DATABASE_URL", "").strip()
    FIREBASE_WEB_API_KEY: str = os.getenv("FIREBASE_WEB_API_KEY", "").strip()
    FIREBASE_WEB_AUTH_DOMAIN: str = os.getenv("FIREBASE_WEB_AUTH_DOMAIN", "").strip()
    FIREBASE_WEB_APP_ID: str = os.getenv("FIREBASE_WEB_APP_ID", "").strip()
    FIREBASE_WEB_MESSAGING_SENDER_ID: str = os.getenv("FIREBASE_WEB_MESSAGING_SENDER_ID", "").strip()
    FIREBASE_WEB_STORAGE_BUCKET: str = os.getenv("FIREBASE_WEB_STORAGE_BUCKET", "").strip()
    FIREBASE_PRESENCE_TTL_SECONDS: int = max(
        30, min(int(os.getenv("FIREBASE_PRESENCE_TTL_SECONDS", "120")), 600)
    )
    FCM_ENABLED: bool = os.getenv("FCM_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}

    @classmethod
    def ensure_directories(cls) -> None:
        for path in (
            cls.STORAGE_DIR,
            cls.ACTIVE_WORKBOOK_DIR,
            cls.UPLOAD_STAGING_DIR,
            cls.BACKUP_DIR,
            cls.ATTACHMENTS_DIR,
            cls.DATABASE_DIR,
        ):
            path.mkdir(parents=True, exist_ok=True)


class DevelopmentConfig(BaseConfig):
    DEBUG = True


class ProductionConfig(BaseConfig):
    DEBUG = False
    SESSION_COOKIE_SECURE = True


class TestingConfig(BaseConfig):
    TESTING = True
    DEBUG = False
    WTF_CSRF_ENABLED = True
    SESSION_COOKIE_SECURE = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"


CONFIG_MAP = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestingConfig,
}
