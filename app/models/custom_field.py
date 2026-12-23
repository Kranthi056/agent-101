"""Dynamic custom workbook field definitions & per-asset typed values (Prompt 12.4).

Uses an EAV/typed-slot schema so adding future Excel columns NEVER requires
running ALTER TABLE or adding new SQL columns dynamically.
All user-uploaded definitions and values obey the strict 10-day retention policy.
A custom date/datetime field NEVER triggers monitoring automatically without
explicit administrator approval, purpose, verification method, and notification rules.
"""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class CustomFieldDefinition(db.Model):
    __tablename__ = "custom_field_definitions"
    __table_args__ = (
        db.UniqueConstraint("field_key", name="uq_custom_field_def_key"),
        CheckConstraint(
            "data_type IN ('text','number','decimal','date','datetime','boolean','url','currency','select')",
            name="ck_custom_field_data_type",
        ),
        CheckConstraint(
            "status IN ('DETECTED_UNMAPPED','APPROVED','ARCHIVED')",
            name="ck_custom_field_status",
        ),
        Index("ix_custom_field_defs_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    field_key = db.Column(db.String(100), nullable=False, index=True)
    original_header = db.Column(db.String(200), nullable=False)
    display_name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    data_type = db.Column(db.String(24), nullable=False, default="text")
    allowed_options_json = db.Column(db.JSON, nullable=False, default=list)
    status = db.Column(db.String(32), nullable=False, default="DETECTED_UNMAPPED", index=True)
    source_sheet = db.Column(db.String(120), nullable=False, default="Current")
    sample_values_json = db.Column(db.JSON, nullable=False, default=list)

    # Explicit opt-in monitoring configuration (NEVER auto-enabled for date columns)
    is_monitoring_enabled = db.Column(db.Boolean, nullable=False, default=False)
    monitoring_purpose = db.Column(db.String(255), nullable=True)
    verification_method = db.Column(db.String(120), nullable=True)
    notification_rules_json = db.Column(db.JSON, nullable=False, default=dict)

    defined_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    values = db.relationship(
        "AssetCustomFieldValue",
        back_populates="definition",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "field_key": self.field_key,
            "original_header": self.original_header,
            "display_name": self.display_name,
            "description": self.description,
            "data_type": self.data_type,
            "allowed_options": list(self.allowed_options_json or []),
            "status": self.status,
            "source_sheet": self.source_sheet,
            "sample_values": list(self.sample_values_json or []),
            "is_monitoring_enabled": bool(self.is_monitoring_enabled),
            "monitoring_purpose": self.monitoring_purpose,
            "verification_method": self.verification_method,
            "notification_rules": dict(self.notification_rules_json or {}),
            "created_at_display": to_ist_display(self.created_at),
            "updated_at_display": to_ist_display(self.updated_at),
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }


class AssetCustomFieldValue(db.Model):
    __tablename__ = "asset_custom_field_values"
    __table_args__ = (
        db.UniqueConstraint("asset_id", "field_definition_id", name="uq_asset_custom_field_val"),
        Index("ix_asset_cf_values_workbook", "workbook_id"),
        Index("ix_asset_cf_values_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    field_definition_id = db.Column(
        db.Integer, db.ForeignKey("custom_field_definitions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    value_text = db.Column(db.Text, nullable=True)
    value_number = db.Column(db.Float, nullable=True)
    value_date = db.Column(db.Date, nullable=True)
    value_datetime_iso = db.Column(db.String(40), nullable=True)
    value_bool = db.Column(db.Boolean, nullable=True)
    value_raw = db.Column(db.Text, nullable=True)
    validation_error = db.Column(db.String(255), nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: compute_expiry(utc_now(), 10),
        index=True,
    )
    retention_status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    scheduled_deletion_status = db.Column(db.String(32), nullable=False, default="SCHEDULED")

    asset = db.relationship("Asset", foreign_keys=[asset_id])
    definition = db.relationship("CustomFieldDefinition", back_populates="values")

    def typed_display_value(self):
        if self.value_bool is not None:
            return "Yes" if self.value_bool else "No"
        if self.value_datetime_iso:
            return self.value_datetime_iso
        if self.value_date is not None:
            return self.value_date.isoformat()
        if self.value_number is not None:
            return self.value_text if self.value_text is not None else self.value_number
        if self.value_text is not None:
            return self.value_text
        return self.value_raw

    def to_dict(self) -> dict:
        return {
            "field_key": self.definition.field_key if self.definition else None,
            "display_name": self.definition.display_name if self.definition else None,
            "data_type": self.definition.data_type if self.definition else "text",
            "status": self.definition.status if self.definition else "DETECTED_UNMAPPED",
            "value": self.typed_display_value(),
            "value_raw": self.value_raw,
            "validation_error": self.validation_error,
        }
