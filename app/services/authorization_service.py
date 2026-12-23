"""Central RBAC, asset-level access control, and agent message authorisation service (Prompt 5).

Reuses existing application UserRole values without duplication:
- SUPER_ADMIN / ADMIN: full administrative access across all assets
- VERIFIER (Operational user): view permitted assets, submit updates, use permitted agent functions
- VIEWER (Read-only user): view only assigned assets & records; no mutations/approvals

Authorised contact roles:
- ADMIN: full operational & administrative message permissions
- APPROVER: may view, submit, and confirm/approve renewals for permitted assets
- READ_ONLY: may query status for permitted assets only
- NOTIFY_ONLY: receives notifications only (cannot issue operational agent instructions)
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, or_

from app.models.access import AssetAccessAssignment
from app.models.asset import Asset
from app.models.contact import AuthorisedContact
from app.models.pending import PendingUpdate
from app.models.renewal import RenewalEvent
from app.models.user import ADMIN_ROLES, UserRole
from app.services.retention_service import is_record_accessible, record_audit_event
from app.utils.time_utils import utc_now

# Canonical permission identifiers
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

_ADMIN_PERMS = frozenset(
    {
        PERM_MANAGE_USERS,
        PERM_MANAGE_CONTACTS,
        PERM_ASSIGN_ROLES,
        PERM_MANAGE_ASSET_ACCESS,
        PERM_APPROVE_UPDATES,
        PERM_VIEW_AUDIT,
        PERM_MANAGE_WORKBOOKS,
        PERM_MANAGE_SETTINGS,
        PERM_VIEW_ASSETS,
        PERM_SUBMIT_UPDATE,
        PERM_VIEW_NOTIFICATIONS,
        PERM_USE_AGENT,
    }
)

USER_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    UserRole.SUPER_ADMIN.value: _ADMIN_PERMS,
    UserRole.ADMIN.value: _ADMIN_PERMS,
    UserRole.VERIFIER.value: frozenset(
        {
            PERM_VIEW_ASSETS,
            PERM_SUBMIT_UPDATE,
            PERM_VIEW_NOTIFICATIONS,
            PERM_USE_AGENT,
        }
    ),
    UserRole.VIEWER.value: frozenset(
        {
            PERM_VIEW_ASSETS,
            PERM_VIEW_NOTIFICATIONS,
        }
    ),
}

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

# Explicit outcomes required for reusable future email/SMS/WhatsApp agent authorisation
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

    def to_dict(self) -> dict:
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


def user_has_permission(user, permission: str) -> bool:
    if user is None or not getattr(user, "is_active", False):
        return False
    role = getattr(user, "role", "")
    return permission in USER_ROLE_PERMISSIONS.get(role, frozenset())


def user_has_all_assets(user) -> bool:
    """Only SUPER_ADMIN and ADMIN have unrestricted asset scope; others follow least privilege."""
    return user is not None and getattr(user, "role", "") in ADMIN_ROLES


def get_permitted_asset_codes_for_user(user) -> set[str]:
    if user is None:
        return set()
    now = utc_now()
    rows = AssetAccessAssignment.query.filter(
        AssetAccessAssignment.user_id == user.id,
        AssetAccessAssignment.expires_at > now,
        AssetAccessAssignment.retention_status == "ACTIVE",
        AssetAccessAssignment.scheduled_deletion_status != "DELETED",
    ).all()
    return {r.asset_code for r in rows}


def user_can_access_asset(user, asset_code: str | None) -> bool:
    if user_has_all_assets(user):
        return True
    if not asset_code:
        return False
    return asset_code in get_permitted_asset_codes_for_user(user)


def filter_assets_for_user(query, user):
    if user_has_all_assets(user):
        return query
    permitted = get_permitted_asset_codes_for_user(user)
    if not permitted:
        return query.filter(Asset.id == -1)
    return query.filter(Asset.asset_id.in_(permitted))


def filter_pending_for_user(query, user):
    if user_has_all_assets(user):
        return query
    permitted = get_permitted_asset_codes_for_user(user)
    if not permitted:
        return query.filter(PendingUpdate.id == -1)
    return query.filter(PendingUpdate.target_asset_code.in_(permitted))


def filter_renewals_for_user(query, user):
    if user_has_all_assets(user):
        return query
    permitted = get_permitted_asset_codes_for_user(user)
    if not permitted:
        return query.filter(RenewalEvent.id == -1)
    return query.filter(RenewalEvent.asset_code.in_(permitted))


def contact_has_asset_access(contact: AuthorisedContact, asset_code: str | None) -> bool:
    if contact.asset_scope_mode == "ALL":
        return True
    if not asset_code:
        return False
    now = utc_now()
    row = AssetAccessAssignment.query.filter(
        AssetAccessAssignment.contact_id == contact.id,
        AssetAccessAssignment.asset_code == asset_code,
        AssetAccessAssignment.expires_at > now,
        AssetAccessAssignment.retention_status == "ACTIVE",
        AssetAccessAssignment.scheduled_deletion_status != "DELETED",
    ).first()
    return row is not None


def _normalize_channel(channel: str | None) -> str:
    chan = (channel or "").upper().strip()
    if chan in ("SMS", "WHATSAPP", "PHONE", "VOICE"):
        return "PHONE"
    if chan in ("EMAIL", "GMAIL", "MAIL"):
        return "EMAIL"
    return chan


def authorize_agent_message(
    sender_identity: str | None,
    channel: str | None,
    operation: str,
    asset_code: str | None = None,
    audit: bool = True,
) -> AuthorizationDecision:
    """Reusable authorisation check for incoming email, SMS, or WhatsApp agent messages.

    Email verification NEVER authorises phone messages, and phone verification NEVER
    authorises email messages. Unverified, disabled, or expired contacts cannot issue
    operational instructions or create/approve PendingUpdates.
    """
    raw_sender = (sender_identity or "").strip()
    norm_chan = _normalize_channel(channel)
    norm_op = (operation or "").upper().strip()

    def _finish(decision: AuthorizationDecision) -> AuthorizationDecision:
        if audit:
            record_audit_event(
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
        contact = AuthorisedContact.query.filter(
            func.lower(AuthorisedContact.email_address) == raw_sender.lower()
        ).first()
    else:
        compact_sender = raw_sender.replace(" ", "")
        contact = AuthorisedContact.query.filter(
            or_(
                AuthorisedContact.phone_number == raw_sender,
                func.replace(AuthorisedContact.phone_number, " ", "") == compact_sender,
            )
        ).first()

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

    if contact.retention_status != "ACTIVE" or not is_record_accessible(contact):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_EXPIRED_CONTACT,
                reason="Contact record has expired under the 10-day retention policy.",
                contact_id=contact.id,
                contact_role=contact.role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    if not contact.is_active:
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_DISABLED_CONTACT,
                reason="Contact is disabled.",
                contact_id=contact.id,
                contact_role=contact.role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    # Channel-specific authoritative verification (strictly independent: email != phone)
    e_verified = contact.is_email_verified_authoritative
    p_verified = contact.is_phone_verified_authoritative
    if norm_chan == "EMAIL" and not e_verified:
        outcome = AUTH_CHANNEL_NOT_VERIFIED if p_verified else AUTH_UNVERIFIED_IDENTITY
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=outcome,
                reason="Email channel is not authoritatively verified for this contact.",
                contact_id=contact.id,
                contact_role=contact.role,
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
                contact_id=contact.id,
                contact_role=contact.role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    allowed_perms = CONTACT_ROLE_PERMISSIONS.get(contact.role, frozenset())
    if norm_op not in allowed_perms:
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_INSUFFICIENT_ROLE,
                reason=f"Role '{contact.role}' is not permitted to perform '{norm_op}'.",
                contact_id=contact.id,
                contact_role=contact.role,
                channel=norm_chan,
                operation=norm_op,
                asset_code=asset_code,
            )
        )

    asset_scoped_op = norm_op in (PERM_SUBMIT_UPDATE, PERM_APPROVE_UPDATES)
    if (asset_code is not None or (asset_scoped_op and contact.asset_scope_mode != "ALL")) and (
        not contact_has_asset_access(contact, asset_code)
    ):
        return _finish(
            AuthorizationDecision(
                allowed=False,
                outcome=AUTH_ASSET_ACCESS_DENIED,
                reason=f"Contact does not have access to asset '{asset_code or 'UNSPECIFIED'}'.",
                contact_id=contact.id,
                contact_role=contact.role,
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
            contact_id=contact.id,
            contact_role=contact.role,
            channel=norm_chan,
            operation=norm_op,
            asset_code=asset_code,
        )
    )


def authorize_user_message(
    user,
    channel: str | None = "WEB_DASHBOARD",
    operation: str = PERM_USE_AGENT,
    asset_code: str | None = None,
    audit: bool = True,
) -> AuthorizationDecision:
    """Authorise an authenticated dashboard User message reusing canonical RBAC and asset scope."""
    norm_chan = (channel or "WEB_DASHBOARD").upper().strip()
    norm_op = (operation or PERM_USE_AGENT).upper().strip()
    actor = getattr(user, "email", None) or "unknown_user"
    uid = getattr(user, "id", None)
    role = getattr(user, "role", None)

    def _finish(decision: AuthorizationDecision) -> AuthorizationDecision:
        if audit:
            record_audit_event(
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

    if user is None or not getattr(user, "is_authenticated", True):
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

    if not is_record_accessible(user):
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

    if asset_code is not None and not user_can_access_asset(user, asset_code):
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

