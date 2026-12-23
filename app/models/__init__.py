"""SQLAlchemy models package — single canonical registry for Flask-Migrate/Alembic."""

from app.models.access import AssetAccessAssignment
from app.models.asset import Asset
from app.models.audit import AuditLog, AuditRecord
from app.models.chat_job import MessageProcessingJob
from app.models.contact import AuthorisedContact, ContactVerificationChallenge
from app.models.conversation import Conversation, ConversationLog, MessageAttachment
from app.models.custom_field import AssetCustomFieldValue, CustomFieldDefinition
from app.models.email_notification import EmailDeliveryRecord, GmailIntegration, GmailOAuthState
from app.models.monitoring import MonitoringLog, MonitoringRun, SchedulerLease
from app.models.notification import NotificationLog
from app.models.pending import PendingStatus, PendingUpdate
from app.models.push_notification import PushDeliveryRecord, PushSubscription
from app.models.renewal import RenewalEvent, RenewalType
from app.models.renewal_agent import (
    IncomingRenewalMessage,
    RenewalConfirmationDelivery,
    RenewalVerificationCase,
)
from app.models.setting import SystemSetting
from app.models.user import User, UserRole
from app.models.workbook import (
    Workbook,
    WorkbookGuidance,
    WorkbookState,
    WorkbookStatusHistory,
)

__all__ = [
    "Asset",
    "AssetAccessAssignment",
    "AssetCustomFieldValue",
    "AuditLog",
    "AuditRecord",
    "AuthorisedContact",
    "ContactVerificationChallenge",
    "Conversation",
    "ConversationLog",
    "CustomFieldDefinition",
    "EmailDeliveryRecord",
    "GmailIntegration",
    "GmailOAuthState",
    "IncomingRenewalMessage",
    "MessageAttachment",
    "MessageProcessingJob",
    "MonitoringLog",
    "MonitoringRun",
    "NotificationLog",
    "PendingStatus",
    "PendingUpdate",
    "PushDeliveryRecord",
    "PushSubscription",
    "RenewalConfirmationDelivery",
    "RenewalEvent",
    "RenewalType",
    "RenewalVerificationCase",
    "SchedulerLease",
    "SystemSetting",
    "User",
    "UserRole",
    "Workbook",
    "WorkbookGuidance",
    "WorkbookStatusHistory",
    "WorkbookState",
]
