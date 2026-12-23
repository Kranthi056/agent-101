"""PyMySQL repositories package (Phases 1–4.8 — zero SQLAlchemy imports)."""

from app.repositories.asset_access_repository import AssetAccessRepository
from app.repositories.asset_relationship_repository import AssetRelationshipRepository
from app.repositories.asset_repository import AssetRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.auth_otp_repository import AuthOtpRepository
from app.repositories.authorization_repository import AuthorizationRepository
from app.repositories.background_job_repository import BackgroundJobRepository
from app.repositories.base_repository import BaseRepository
from app.repositories.contact_repository import ContactRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.custom_field_repository import CustomFieldRepository
from app.repositories.firebase_repository import FirebaseRepository
from app.repositories.gmail_repository import GmailRepository
from app.repositories.monitoring_repository import MonitoringRepository
from app.repositories.notification_repository import NotificationRepository
from app.repositories.pending_update_repository import PendingUpdateRepository
from app.repositories.schema_version_repository import SchemaVersionRepository
from app.repositories.user_repository import UserRepository
from app.repositories.verification_repository import VerificationRepository
from app.repositories.workbook_repository import WorkbookRepository

__all__ = [
    "AssetAccessRepository",
    "AssetRelationshipRepository",
    "AssetRepository",
    "AuditLogRepository",
    "AuthOtpRepository",
    "AuthorizationRepository",
    "BackgroundJobRepository",
    "BaseRepository",
    "ContactRepository",
    "ConversationRepository",
    "CustomFieldRepository",
    "FirebaseRepository",
    "GmailRepository",
    "MonitoringRepository",
    "NotificationRepository",
    "PendingUpdateRepository",
    "SchemaVersionRepository",
    "UserRepository",
    "VerificationRepository",
    "WorkbookRepository",
]
