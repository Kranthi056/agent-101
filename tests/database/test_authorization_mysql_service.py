"""Unit tests for Phase 2 PyMySQL authorization service (MOCKED)."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from app.repositories.authorization_repository import AuthorizationRepository
from app.security.auth_user import AuthUser
from app.services.authorization_mysql_service import (
    AUTH_ASSET_ACCESS_DENIED,
    AUTH_AUTHORIZED,
    AUTH_CHANNEL_NOT_VERIFIED,
    AUTH_DISABLED_CONTACT,
    AUTH_EXPIRED_CONTACT,
    AUTH_EXPIRED_USER,
    AUTH_INSUFFICIENT_ROLE,
    AUTH_UNVERIFIED_IDENTITY,
    PERM_APPROVE_UPDATES,
    PERM_MANAGE_USERS,
    PERM_SUBMIT_UPDATE,
    PERM_VIEW_ASSETS,
    authorize_agent_message,
    authorize_user_message,
    user_can_access_asset,
    user_has_permission,
)


class _MemoryAuthzRepo(AuthorizationRepository):
    def __init__(self, contacts: dict[str, dict], user_assets: dict[int, set[str]], contact_assets: dict[int, set[str]]):
        super().__init__(pool=None)
        self.contacts = contacts
        self.user_assets = user_assets
        self.contact_assets = contact_assets

    def get_permitted_asset_codes_for_user(self, user_id: int, *, now=None, connection=None) -> set[str]:
        return set(self.user_assets.get(int(user_id), set()))

    def contact_has_asset_access(self, contact_id: int, asset_code: str, *, now=None, connection=None) -> bool:
        return asset_code in self.contact_assets.get(int(contact_id), set())

    def find_contact_by_email(self, email: str, *, connection=None):
        return self.contacts.get(email.strip().lower())

    def find_contact_by_phone(self, phone: str, *, connection=None):
        return self.contacts.get(phone.strip().replace(" ", ""))


class TestAuthorizationMySQLService(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime.now(timezone.utc)
        self.future = self.now + timedelta(days=5)
        self.past = self.now - timedelta(days=1)

        self.active_viewer = AuthUser(
            id=1, email="viewer@example.test", full_name="Chief Executive Officer",
            role="VIEWER", _account_active=True, expires_at=self.future,
        )
        self.expired_admin = AuthUser(
            id=2, email="oldadmin@example.test", full_name="Admin",
            role="ADMIN", _account_active=True, expires_at=self.past,
        )
        self.contacts = {
            "emailonly@example.test": {
                "id": 10, "contact_name": "Ops Approver",
                "email_address": "emailonly@example.test", "phone_number": "+919876543210",
                "email_verified": 1, "email_verified_at": self.now,
                "phone_verified": 0, "phone_verified_at": None,
                "role": "APPROVER", "asset_scope_mode": "ASSIGNED_ONLY",
                "is_active": 1, "expires_at": self.future,
                "retention_status": "ACTIVE", "scheduled_deletion_status": "SCHEDULED",
            },
            "+919876543210": None,
            "disabled@example.test": {
                "id": 11, "contact_name": "Disabled",
                "email_address": "disabled@example.test", "phone_number": None,
                "email_verified": 1, "email_verified_at": self.now,
                "phone_verified": 0, "phone_verified_at": None,
                "role": "ADMIN", "asset_scope_mode": "ALL",
                "is_active": 0, "expires_at": self.future,
                "retention_status": "ACTIVE", "scheduled_deletion_status": "SCHEDULED",
            },
            "expired@example.test": {
                "id": 12, "contact_name": "Expired",
                "email_address": "expired@example.test", "phone_number": None,
                "email_verified": 1, "email_verified_at": self.now,
                "phone_verified": 0, "phone_verified_at": None,
                "role": "ADMIN", "asset_scope_mode": "ALL",
                "is_active": 1, "expires_at": self.past,
                "retention_status": "ACTIVE", "scheduled_deletion_status": "SCHEDULED",
            },
            "unverified@example.test": {
                "id": 13, "contact_name": "Unverified",
                "email_address": "unverified@example.test", "phone_number": None,
                "email_verified": 1, "email_verified_at": None,  # missing authoritative timestamp
                "phone_verified": 0, "phone_verified_at": None,
                "role": "APPROVER", "asset_scope_mode": "ALL",
                "is_active": 1, "expires_at": self.future,
                "retention_status": "ACTIVE", "scheduled_deletion_status": "SCHEDULED",
            },
        }
        self.contacts["+919876543210"] = self.contacts["emailonly@example.test"]
        self.repo = _MemoryAuthzRepo(
            contacts=self.contacts,
            user_assets={1: {"AST-001"}},
            contact_assets={10: {"AST-001"}},
        )

    def test_designation_never_grants_permissions_and_asset_scope_enforced(self):
        # full_name says CEO but role is VIEWER
        self.assertTrue(user_has_permission(self.active_viewer, PERM_VIEW_ASSETS))
        self.assertFalse(user_has_permission(self.active_viewer, PERM_MANAGE_USERS))
        self.assertFalse(user_has_permission(self.active_viewer, PERM_APPROVE_UPDATES))
        self.assertTrue(user_can_access_asset(self.active_viewer, "AST-001", repo=self.repo))
        self.assertFalse(user_can_access_asset(self.active_viewer, "AST-999", repo=self.repo))

    def test_expired_admin_has_no_blanket_exemption(self):
        decision = authorize_user_message(self.expired_admin, repo=self.repo, operation=PERM_MANAGE_USERS, now=self.now)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.outcome, AUTH_EXPIRED_USER)

    def test_email_verification_never_authorizes_phone_channel(self):
        email_ok = authorize_agent_message(
            "emailonly@example.test", "EMAIL", PERM_APPROVE_UPDATES,
            repo=self.repo, asset_code="AST-001", now=self.now,
        )
        self.assertTrue(email_ok.allowed)
        self.assertEqual(email_ok.outcome, AUTH_AUTHORIZED)

        phone_denied = authorize_agent_message(
            "+91 98765 43210", "WHATSAPP", PERM_APPROVE_UPDATES,
            repo=self.repo, asset_code="AST-001", now=self.now,
        )
        self.assertFalse(phone_denied.allowed)
        self.assertEqual(phone_denied.outcome, AUTH_CHANNEL_NOT_VERIFIED)

    def test_contact_asset_scope_disabled_expired_and_unverified_denied(self):
        asset_denied = authorize_agent_message(
            "emailonly@example.test", "EMAIL", PERM_SUBMIT_UPDATE,
            repo=self.repo, asset_code="AST-999", now=self.now,
        )
        self.assertEqual(asset_denied.outcome, AUTH_ASSET_ACCESS_DENIED)

        disabled = authorize_agent_message("disabled@example.test", "EMAIL", PERM_MANAGE_USERS, repo=self.repo, now=self.now)
        self.assertEqual(disabled.outcome, AUTH_DISABLED_CONTACT)

        expired = authorize_agent_message("expired@example.test", "EMAIL", PERM_MANAGE_USERS, repo=self.repo, now=self.now)
        self.assertEqual(expired.outcome, AUTH_EXPIRED_CONTACT)

        unverified = authorize_agent_message("unverified@example.test", "EMAIL", PERM_APPROVE_UPDATES, repo=self.repo, now=self.now)
        self.assertEqual(unverified.outcome, AUTH_UNVERIFIED_IDENTITY)

        audits: list[dict] = []
        denied_role = authorize_user_message(
            self.active_viewer, repo=self.repo, operation=PERM_MANAGE_USERS,
            audit_callback=lambda **kw: audits.append(kw), now=self.now,
        )
        self.assertEqual(denied_role.outcome, AUTH_INSUFFICIENT_ROLE)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["status"], "DENIED")


if __name__ == "__main__":
    unittest.main()
