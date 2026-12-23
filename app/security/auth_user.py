"""Custom Flask-Login-compatible AuthUser backed by plain Python dicts (no SQLAlchemy).

Preserves the exact role & permission model from `app/models/user.py` and
`app/services/authorization_service.py`:
- Roles: SUPER_ADMIN, ADMIN, VERIFIER, VIEWER.
- Designation/title does NOT grant permissions.
- Inactive accounts, expired accounts (10-day retention policy), or revoked
  `session_version` values fail closed.
- No blanket retention exemption is granted to administrators for operational,
  conversational, personal contact, upload, renewal, or log records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

ADMIN_ROLES: frozenset[str] = frozenset({"SUPER_ADMIN", "ADMIN"})
VIEW_ROLES: frozenset[str] = frozenset({"SUPER_ADMIN", "ADMIN", "VERIFIER", "VIEWER"})

_ADMIN_PERMS: frozenset[str] = frozenset(
    {
        "MANAGE_USERS",
        "MANAGE_CONTACTS",
        "ASSIGN_ROLES",
        "MANAGE_ASSET_ACCESS",
        "APPROVE_UPDATES",
        "VIEW_AUDIT",
        "MANAGE_WORKBOOKS",
        "MANAGE_SETTINGS",
        "VIEW_ASSETS",
        "SUBMIT_UPDATE",
        "VIEW_NOTIFICATIONS",
        "USE_AGENT",
    }
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "SUPER_ADMIN": _ADMIN_PERMS,
    "ADMIN": _ADMIN_PERMS,
    "VERIFIER": frozenset(
        {
            "VIEW_ASSETS",
            "SUBMIT_UPDATE",
            "VIEW_NOTIFICATIONS",
            "USE_AGENT",
        }
    ),
    "VIEWER": frozenset(
        {
            "VIEW_ASSETS",
            "VIEW_NOTIFICATIONS",
        }
    ),
}


def _ensure_aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_aware_utc(value)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            return _ensure_aware_utc(datetime.fromisoformat(raw))
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class AuthUser:
    """SQLAlchemy-free Flask-Login user object representing an authenticated account."""

    id: int
    email: str
    full_name: str
    role: str
    _account_active: bool
    username: str | None = None
    session_version: int | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    retention_status: str = "ACTIVE"
    scheduled_deletion_status: str = "SCHEDULED"
    last_login_at: datetime | None = None
    # Session-bound metadata only; never store password_hash in this object.
    _session_version_claim: int | None = field(default=None, repr=False)

    def get_id(self) -> str:
        """Return string ID expected by Flask-Login."""
        return str(self.id)

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Enforce strict 10-day retention policy check without blanket admin exemption."""
        if (self.retention_status or "").upper() != "ACTIVE":
            return True
        if (self.scheduled_deletion_status or "").upper() == "DELETED":
            return True
        exp = _ensure_aware_utc(self.expires_at)
        if exp is None:
            return True
        current = _ensure_aware_utc(now) or datetime.now(timezone.utc)
        return exp <= current

    def matches_session_version(self, expected_version: int | None) -> bool:
        """Return False if session version claim mismatches current record version."""
        if self.session_version is None or expected_version is None:
            return expected_version is None
        return int(self.session_version) == int(expected_version)

    @property
    def is_active(self) -> bool:
        """Active only when enabled, not expired, and session version matches claim."""
        if not bool(self._account_active):
            return False
        if self.is_expired():
            return False
        if self._session_version_claim is not None and not self.matches_session_version(
            self._session_version_claim
        ):
            return False
        return True

    @property
    def is_authenticated(self) -> bool:
        """Authenticated only while account remains active and valid."""
        return self.is_active

    @property
    def is_anonymous(self) -> bool:
        return False

    @property
    def is_admin(self) -> bool:
        """Derived strictly from canonical RBAC role (never from job designation/title)."""
        return self.is_active and self.role in ADMIN_ROLES

    @property
    def permissions(self) -> frozenset[str]:
        if not self.is_active:
            return frozenset()
        return ROLE_PERMISSIONS.get(self.role, frozenset())

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def to_session_payload(self) -> dict[str, Any]:
        """Minimal JSON-safe session payload (never includes password hashes or PII extras)."""
        payload: dict[str, Any] = {
            "user_id": self.id,
        }
        if self.session_version is not None:
            payload["session_version"] = int(self.session_version)
        return payload

    def to_dict(self) -> dict[str, Any]:
        """Safe API representation matching existing User.to_dict() without credentials."""
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "full_name": self.full_name,
            "role": self.role,
            "is_active": self.is_active,
            "retention_status": self.retention_status,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }

    def __getstate__(self) -> dict[str, Any]:
        # Restrict pickle/session serialization strictly to safe minimal identifiers
        return {
            "id": self.id,
            "session_version": self.session_version,
            "role": self.role,
            "_account_active": False,  # Force re-load & re-validation on deserialize
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        object.__setattr__(self, "id", int(state.get("id", 0)))
        object.__setattr__(self, "email", "")
        object.__setattr__(self, "full_name", "")
        object.__setattr__(self, "role", str(state.get("role", "VIEWER")))
        object.__setattr__(self, "_account_active", False)
        object.__setattr__(self, "username", None)
        object.__setattr__(self, "session_version", state.get("session_version"))
        object.__setattr__(self, "created_at", None)
        object.__setattr__(self, "expires_at", None)
        object.__setattr__(self, "retention_status", "EXPIRED")
        object.__setattr__(self, "scheduled_deletion_status", "SCHEDULED")
        object.__setattr__(self, "last_login_at", None)
        object.__setattr__(self, "_session_version_claim", state.get("session_version"))

    @classmethod
    def from_row(
        cls,
        row: Mapping[str, Any] | None,
        *,
        expected_session_version: int | None = None,
    ) -> AuthUser | None:
        """Build an AuthUser from a PyMySQL DictCursor row; never stores password_hash."""
        if not row:
            return None
        raw_id = row.get("id")
        if raw_id is None:
            return None
        raw_sv = row.get("session_version")
        sv = int(raw_sv) if raw_sv is not None else None
        return cls(
            id=int(raw_id),
            email=str(row.get("email") or ""),
            full_name=str(row.get("full_name") or "Administrator"),
            role=str(row.get("role") or "VIEWER"),
            _account_active=bool(row.get("is_active", False)),
            username=row.get("username"),
            session_version=sv,
            created_at=_parse_datetime(row.get("created_at")),
            expires_at=_parse_datetime(row.get("expires_at")),
            retention_status=str(row.get("retention_status") or "ACTIVE"),
            scheduled_deletion_status=str(row.get("scheduled_deletion_status") or "SCHEDULED"),
            last_login_at=_parse_datetime(row.get("last_login_at")),
            _session_version_claim=expected_session_version,
        )
