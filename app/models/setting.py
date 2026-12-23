"""SystemSetting model storing minimal non-user-specific technical configuration only."""

from __future__ import annotations

from app.extensions import db
from app.utils.time_utils import compute_expiry, utc_now

# Only minimal non-user-specific technical defaults may be stored here.
# Code-level defaults always apply if a database row expires or is absent.
DEFAULT_SETTINGS: dict[str, tuple[str, bool]] = {
    "expiry_warning_threshold_days": ("15", True),
    "retention_period_days": ("10", True),
    "default_timezone": ("Asia/Kolkata", True),
    "daily_monitoring_time": ("09:00", True),
    "workbook_active_state": ("NO_ACTIVE_WORKBOOK", True),
}

TECHNICAL_SETTING_KEYS: frozenset[str] = frozenset(DEFAULT_SETTINGS.keys())

_FORBIDDEN_KEY_MARKERS = ("email", "phone", "user", "password", "secret", "token", "contact", "name")


class SystemSetting(db.Model):
    __tablename__ = "system_settings"

    id = db.Column(db.Integer, primary_key=True)
    setting_key = db.Column(db.String(120), unique=True, nullable=False, index=True)
    setting_value = db.Column(db.Text, nullable=False)
    is_protected = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "setting_key": self.setting_key,
            "setting_value": self.setting_value,
            "is_protected": self.is_protected,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


def get_setting_value(key: str, default: str | None = None) -> str | None:
    """Return active setting value or code-enforced technical default if absent/expired."""
    now = utc_now()
    row = SystemSetting.query.filter_by(setting_key=key).first()
    if row is not None:
        if row.expires_at is None or row.expires_at > now or key in TECHNICAL_SETTING_KEYS:
            # Never allow expired non-technical settings to remain readable
            if key not in TECHNICAL_SETTING_KEYS and row.expires_at is not None and row.expires_at <= now:
                return default
            if row.expires_at is None or row.expires_at > now:
                return row.setting_value
    if key in DEFAULT_SETTINGS:
        return DEFAULT_SETTINGS[key][0]
    return default


def set_setting_value(key: str, value: str, user_role: str, is_protected: bool = True) -> SystemSetting:
    """Only SUPER_ADMIN / ADMIN may update protected settings; blocks user-specific PII keys."""
    lowered = key.strip().lower()
    if key not in TECHNICAL_SETTING_KEYS and any(m in lowered for m in _FORBIDDEN_KEY_MARKERS):
        raise ValueError("User-specific or secret information may not be stored in SystemSetting.")

    row = SystemSetting.query.filter_by(setting_key=key).first()
    protected = row.is_protected if row else is_protected
    if protected and user_role not in ("SUPER_ADMIN", "ADMIN"):
        raise PermissionError("Only administrators may modify protected system settings.")

    # Technical defaults remain non-user-specific; retention period cannot exceed 10 days
    safe_value = str(value)
    if key == "retention_period_days":
        safe_value = str(min(max(int(value), 1), 10))

    if row is None:
        row = SystemSetting(
            setting_key=key,
            setting_value=safe_value,
            is_protected=is_protected,
            expires_at=compute_expiry(utc_now(), 10),
        )
        db.session.add(row)
    else:
        row.setting_value = safe_value
        row.updated_at = utc_now()
        row.expires_at = compute_expiry(utc_now(), 10)
    return row


def set_system_workbook_state(state_value: str) -> None:
    """Internal helper to synchronize workbook_active_state without exposing user data."""
    row = SystemSetting.query.filter_by(setting_key="workbook_active_state").first()
    now = utc_now()
    if row is None:
        db.session.add(
            SystemSetting(
                setting_key="workbook_active_state",
                setting_value=state_value,
                is_protected=True,
                updated_at=now,
                expires_at=compute_expiry(now, 10),
            )
        )
    else:
        row.setting_value = state_value
        row.updated_at = now
        row.expires_at = compute_expiry(now, 10)


def ensure_default_settings() -> None:
    """Insert missing minimal technical defaults without overwriting customized values."""
    changed = False
    for key, (val, protected) in DEFAULT_SETTINGS.items():
        if SystemSetting.query.filter_by(setting_key=key).first() is None:
            db.session.add(
                SystemSetting(
                    setting_key=key,
                    setting_value=val,
                    is_protected=protected,
                    expires_at=compute_expiry(utc_now(), 10),
                )
            )
            changed = True
    if changed:
        db.session.commit()
