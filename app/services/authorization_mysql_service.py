"""PyMySQL RBAC, asset-scope, and agent message authorization service (Phase 2 — zero SQLAlchemy).

Mirrors `app/services/authorization_service.py` without importing SQLAlchemy or ORM models:
- Roles: SUPER_ADMIN, ADMIN, VERIFIER, VIEWER (users); ADMIN, APPROVER, READ_ONLY, NOTIFY_ONLY (contacts).
- Job designation, department, and organization NEVER grant permissions.
- Email verification NEVER authorizes phone messages, and phone verification NEVER authorizes email messages.
- Expired (10-day retention) or disabled users/contacts fail closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from app.repositories.authorization_repository import AuthorizationRepository
from app.security.auth_user import ADMIN_ROLES, ROLE_PERMISSIONS

PERM_MANAGE_USERS = "MANAGE_USERS"
PERM_MANAGE_CONTACTS = "MANAGE_CONTACTS"
PERM_ASSIGN_ROLES = "ASSIGN_ROLES"
PERM_MANAGE_ASSET_ACCESS = "MANAGE_ASSET_ACCESS"
PERM_APPROVE_UPDATES = "APPROVE_UPDATES"
PERM_VIEW_AUDIT = "VIEW_AUDIT"
PERM_MANAGE_WORKBOOKS = "MANAGE_WORKBOOKS"
PERM_MANAGE_SETTINGS = "MANAGE_SETTINGS"
PERM_VIEW_ASSETS = "VIEW_ASSETS"
PERM_SUBMIT_UPDATE = "SUBMIT_UPDATE"
PERM_VIEW_NOTIFICATIONS = "VIEW_NOTIFICATIONS"
PERM_USE_AGENT = "USE_AGENT"

_ADMIN_PERMS = ROLE_PERMISSIONS["ADMIN"]

CONTACT_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "ADMIN": _ADMIN_PERMS,
    "APPROVER": frozenset(
        {
            PERM_VIEW_ASSETS,
            PERM_SUBMIT_UPDATE,
            PERM_APPROVE_UPDATES,
            PERM_VIEW_NOTIFICATIONS,
            PERM_USE_AGENT,
        }
    ),
    "READ_ONLY": frozenset(
        {
            PERM_VIEW_ASSETS,
            PERM_VIEW_NOTIFICATIONS,
            PERM_USE_AGENT,
        }
    ),
    "NOTIFY_ONLY": frozenset(
        {
            PERM_VIEW_NOTIFICATIONS,
        }
    ),
}

ALLOWED_CONTACT_ROLES: frozenset[str] = frozenset(CONTACT_ROLE_PERMISSIONS.keys())

AUTH_AUTHORIZED = "AUTHORIZED"
AUTH_UNKNOWN_SENDER = "UNKNOWN_SENDER"
AUTH_UNVERIFIED_IDENTITY = "UNVERIFIED_IDENTITY"
AUTH_DISABLED_CONTACT = "DISABLED_CONTACT"
AUTH_EXPIRED_CONTACT = "EXPIRED_CONTACT"
AUTH_INSUFFICIENT_ROLE = "INSUFFICIENT_ROLE"
AUTH_ASSET_ACCESS_DENIED = "ASSET_ACCESS_DENIED"
AUTH_CHANNEL_NOT_VERIFIED = "CHANNEL_NOT_VERIFIED"
AUTH_EXPIRED_USER = "EXPIRED_USER"


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    outcome: str
    reason: str
    contact_id: int | None = None
    contact_role: str | None = None
    channel: str | None = None
    operation: str | None = None
    asset_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "outcome": self.outcome,
            "reason": self.reason,
            "contact_id": self.contact_id,
            "contact_role": self.contact_role,
            "channel": self.channel,
            "operation": self.operation,
            "asset_code": self.asset_code,
        }


def _ensure_aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_accessible_row(row: Mapping[str, Any] | None, *, now: datetime | None = None) -> bool:
    if not row:
        return False
    if str(row.get("retention_status") or "").upper() != "ACTIVE":
        return False
    if str(row.get("scheduled_deletion_status") or "").upper() == "DELETED":
        return False
    exp = row.get("expires_at")
    if exp is None:
        return False
    if isinstance(exp, str):
        raw = exp.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            exp = datetime.fromisoformat(raw)
        except ValueError:
            return False
    exp_aware = _ensure_aware_utc(exp)
    current = _ensure_aware_utc(now) or datetime.now(timezone.utc)
    return exp_aware is not None and exp_aware > current


def _is_user_accessible(user: Any, *, now: datetime | None = None) -> bool:
    if user is None:
        return False
    if hasattr(user, "is_expired") and callable(user.is_expired):
        return not user.is_expired(now=now)
    return _is_accessible_row(
        {
            "retention_status": getattr(user, "retention_status", None),
            "scheduled_deletion_status": getattr(user, "scheduled_deletion_status", None),
            "expires_at": getattr(user, "expires_at", None),
        },
        now=now,
    )


def _is_email_verified_authoritative(contact: Mapping[str, Any]) -> bool:
    return bool(
        contact.get("email_address")
        and bool(contact.get("email_verified", False))
        and contact.get("email_verified_at") is not None
    )


def _is_phone_verified_authoritative(contact: Mapping[str, Any]) -> bool:
    return bool(
        contact.get("phone_number")
        and bool(contact.get("phone_verified", False))
        and contact.get("phone_verified_at") is not None
    )


def _normalize_channel(channel: str | None) -> str:
    chan = (channel or "").upper().strip()
    if chan in ("SMS", "WHATSAPP", "PHONE", "VOICE"):
        return "PHONE"
    if chan in ("EMAIL", "GMAIL", "MAIL"):
        return "EMAIL"
    return chan


def user_has_permission(user: Any, permission: str) -> bool:
    """Permission derived strictly from canonical RBAC role (designation/title ignored)."""
    if user is None or not getattr(user, "is_active", False):
        return False
    role = getattr(user, "role", "")
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


def user_has_all_assets(user: Any) -> bool:
    """Only active SUPER_ADMIN and ADMIN have unrestricted asset scope."""
    if user is None or not getattr(user, "is_active", False):
        return False
    return getattr(user, "role", "") in ADMIN_ROLES


def get_permitted_asset_codes_for_user(
    user: Any,
    *,
    repo: AuthorizationRepository,
    now: datetime | None = None,
    connection: Any | None = None,
) -> set[str]:
    if user is None or not getattr(user, "is_active", False):
        return set()
    return repo.get_permitted_asset_codes_for_user(int(user.id), now=now, connection=connection)


def user_can_access_asset(
    user: Any,
    asset_code: str | None,
    *,
    repo: AuthorizationRepository,
    now: datetime | None = None,
    connection: Any | None = None,
) -> bool:
    if user_has_all_assets(user):
        return True
    if not asset_code:
        return False
    return asset_code in get_permitted_asset_codes_for_user(
        user, repo=repo, now=now, connection=connection
    )


def contact_has_asset_access(
    contact: Mapping[str, Any],
    asset_code: str | None,
    *,
    repo: AuthorizationRepository,
    now: datetime | None = None,
    connection: Any | None = None,
) -> bool:
    if str(contact.get("asset_scope_mode") or "").upper() == "ALL":
        return True
    if not asset_code:
        return False
    return repo.contact_has_asset_access(
        int(contact["id"]),
        asset_code,
        now=now,
        connection=connection,
    )


AuditCallback = Callable[..., Any]


def authorize_agent_message(
    sender_identity: str | None,
    channel: str | None,
    operation: str,
    *,
    repo: AuthorizationRepository,
    asset_code: str | None = None,
    audit_callback: AuditCallback | None = None,
    now: datetime | None = None,
    connection: Any | None = None,
) -> AuthorizationDecision:
    """Authorise incoming email, SMS, or WhatsApp contact messages using PyMySQL."""
    raw_sender = (sender_identity or "").strip()
    norm_chan = _normalize_channel(channel)
    norm_op = (operation or "").upper().strip()

    def _finish(decision: AuthorizationDecision) -> AuthorizationDecision:
        if audit_callback is not None:
            audit_callback(
                actor_email=raw_sender[:255] if raw_sender else "unknown_sender",
                action="MESSAGE_AUTH_ACCEPTED" if decision.allowed else "MESSAGE_AUTH_REJECTED",
                entity_type="authorised_contact",
                entity_id=str(decision.contact_id) if decision.contact_id else None,
                status="SUCCESS" if decision.allowed else "DENIED",
                summary=f"{decision.outcome} | ch={norm_chan or 'UNKNOWN'} op={norm_op}"
                + (f" asset={asset_code}" if asset_code else ""),
            )
        return decision

    if not raw_sender or norm_chan not in ("EMAIL", "PHONE"):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_UNKNOWN_SENDER,
                reason="Sender identity or channel is missing or unsupported.",
                channel=norm_chan or None,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if norm_chan == "EMAIL":
        contact = repo.find_contact_by_email(raw_sender, connection=connection)
    else:
        contact = repo.find_contact_by_phone(raw_sender, connection=connection)

    if contact is None:
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_UNKNOWN_SENDER,
                reason="Sender identity is not registered as an authorised contact.",
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    cid = int(contact["id"])
    crole = str(contact.get("role") or "")

    if not _is_accessible_row(contact, now=now):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_EXPIRED_CONTACT,
                reason="Contact record has expired under the 10-day retention policy.",
                contact_id=cid,
                contact_role=crole,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if not bool(contact.get("is_active", False)):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_DISABLED_CONTACT,
                reason="Contact is disabled.",
                contact_id=cid,
                contact_role=crole,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    e_verified = _is_email_verified_authoritative(contact)
    p_verified = _is_phone_verified_authoritative(contact)
    if norm_chan == "EMAIL" and not e_verified:
        outcome = AUTH_CHANNEL_NOT_VERIFIED if p_verified else AUTH_UNVERIFIED_IDENTITY
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=outcome,
                reason="Email channel is not authoritatively verified for this contact.",
                contact_id=cid,
                contact_role=crole,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )
    if norm_chan == "PHONE" and not p_verified:
        outcome = AUTH_CHANNEL_NOT_VERIFIED if e_verified else AUTH_UNVERIFIED_IDENTITY
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=outcome,
                reason="Phone channel is not authoritatively verified for this contact.",
                contact_id=cid,
                contact_role=crole,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    allowed_perms = CONTACT_ROLE_PERMISSIONS.get(crole, frozenset())
    if norm_op not in allowed_perms:
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_INSUFFICIENT_ROLE,
                reason=f"Role '{crole}' is not permitted to perform '{norm_op}'.",
                contact_id=cid,
                contact_role=crole,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    asset_scoped_op = norm_op in (PERM_SUBMIT_UPDATE, PERM_APPROVE_UPDATES)
    scope_mode = str(contact.get("asset_scope_mode") or "").upper()
    if (asset_code is not None or (asset_scoped_op and scope_mode != "ALL")) and (
        not contact_has_asset_access(contact, asset_code, repo=repo, now=now, connection=connection)
    ):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_ASSET_ACCESS_DENIED,
                reason=f"Contact does not have access to asset '{asset_code or 'UNSPECIFIED'}'.",
                contact_id=cid,
                contact_role=crole,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    return _finish(
        AuthorizationDecision(
            allowed=True,
            outcome=AUTH_AUTHORIZED,
            reason="Sender, channel, role, and asset scope are authorised.",
            contact_id=cid,
            contact_role=crole,
            channel=norm_chan,
            operation=norm_op,
            asset_code=asset_code,
        )
    )


def authorize_user_message(
    user: Any,
    *,
    repo: AuthorizationRepository,
    channel: str | None = "WEB_DASHBOARD",
    operation: str = PERM_USE_AGENT,
    asset_code: str | None = None,
    audit_callback: AuditCallback | None = None,
    now: datetime | None = None,
    connection: Any | None = None,
) -> AuthorizationDecision:
    """Authorise an authenticated dashboard user message using canonical RBAC and asset scope."""
    norm_chan = (channel or "WEB_DASHBOARD").upper().strip()
    norm_op = (operation or PERM_USE_AGENT).upper().strip()
    actor = getattr(user, "email", None) or "unknown_user"
    uid = getattr(user, "id", None)
    role = getattr(user, "role", None)

    def _finish(decision: AuthorizationDecision) -> AuthorizationDecision:
        if audit_callback is not None:
            audit_callback(
                actor_email=str(actor)[:255],
                action="MESSAGE_AUTH_ACCEPTED" if decision.allowed else "MESSAGE_AUTH_REJECTED",
                entity_type="user",
                entity_id=str(uid) if uid is not None else None,
                status="SUCCESS" if decision.allowed else "DENIED",
                summary=f"{decision.outcome} | ch={norm_chan} op={norm_op}"
                + (f" asset={asset_code}" if asset_code else ""),
                actor_id=uid if isinstance(uid, int) else None,
            )
        return decision

    if user is None or getattr(user, "is_anonymous", False):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_UNKNOWN_SENDER,
                reason="Authentication is required to send messages.",
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if not _is_user_accessible(user, now=now):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_EXPIRED_USER,
                reason="User account has expired under the 10-day retention policy.",
                contact_role=role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if not getattr(user, "is_active", False):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_DISABLED_CONTACT,
                reason="User account is disabled.",
                contact_role=role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if not getattr(user, "is_authenticated", True):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_UNKNOWN_SENDER,
                reason="Authentication is required to send messages.",
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if not user_has_permission(user, norm_op):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_INSUFFICIENT_ROLE,
                reason=f"Role '{role}' is not permitted to perform '{norm_op}'.",
                contact_role=role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if asset_code is not None and not user_can_access_asset(
        user, asset_code, repo=repo, now=now, connection=connection
    ):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_ASSET_ACCESS_DENIED,
                reason=f"You do not have access to asset '{asset_code}'.",
                contact_role=role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    return _finish(
        AuthorizationDecision(
            allowed=True,
            outcome=AUTH_AUTHORIZED,
            reason="Authenticated user, role, and asset scope are authorised.",
            contact_role=role,
            channel=norm_chan,
            operation=norm_op,
            asset_code=asset_code,
        )
    )
