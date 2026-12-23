"""Current sheet (Sheet 1) Asset model preserving all Identity, Domain, SSL, and Website fields."""

from __future__ import annotations

from sqlalchemy import Index

from app.extensions import db
from app.utils.time_utils import compute_expiry, to_ist_display, utc_now


class Asset(db.Model):
    __tablename__ = "assets"
    __table_args__ = (
        db.UniqueConstraint("workbook_id", "asset_id", name="uq_asset_workbook_asset_id"),
        Index("ix_assets_domain_expiry", "domain_expiry_date"),
        Index("ix_assets_ssl_expiry", "ssl_expiry_date"),
        Index("ix_assets_expires_retention", "expires_at", "retention_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.String(100), nullable=False, index=True)
    workbook_id = db.Column(
        db.String(36), db.ForeignKey("workbooks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    serial_number = db.Column(db.String(50), nullable=True)
    organisation = db.Column(db.String(255), nullable=True)
    domain_or_subdomain = db.Column(db.String(255), nullable=False, index=True)
    asset_type = db.Column(db.String(100), nullable=True)  # e.g. Root Domain | Subdomain | Website

    # Self-referential parent domain link (subdomains point to their verified root domain)
    parent_domain_id = db.Column(
        db.Integer, db.ForeignKey("assets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Prompt 12.4 canonical metadata fields
    parent_registered_root_domain = db.Column(db.String(255), nullable=True, index=True)
    record_owner = db.Column(db.String(200), nullable=True)

    # ---- Domain information (strictly independent from SSL) ----
    domain_registrar = db.Column(db.String(200), nullable=True)
    domain_purchase_date = db.Column(db.Date, nullable=True)
    domain_purchase_cost = db.Column(db.Numeric(12, 2), nullable=True)
    domain_renewal_cost = db.Column(db.Numeric(12, 2), nullable=True)
    original_domain_purchase_date = db.Column(db.Date, nullable=True)  # Immutable — never overwritten on renewal
    latest_domain_renewal_start_date = db.Column(db.Date, nullable=True)
    domain_expiry_date = db.Column(db.Date, nullable=True)  # NULL = Unknown (never guessed)
    domain_auto_renew = db.Column(db.String(32), nullable=True)
    domain_renewal_status = db.Column(db.String(32), nullable=True)  # Active | Renewal Progress | Renewal Upcoming | Expired | Unknown
    domain_expiry_notification = db.Column(db.String(100), nullable=True)
    domain_currency = db.Column(db.String(10), nullable=True)
    dns_provider = db.Column(db.String(200), nullable=True)
    domain_renewal_in_progress = db.Column(db.Boolean, nullable=False, default=False)

    # ---- SSL information (strictly independent from Domain) ----
    ssl_provider = db.Column(db.String(200), nullable=True)
    ssl_issue_date = db.Column(db.Date, nullable=True)
    ssl_cost = db.Column(db.Numeric(12, 2), nullable=True)
    ssl_expiry_date = db.Column(db.Date, nullable=True)  # NULL = Unknown (never guessed)
    ssl_renewal_status = db.Column(db.String(32), nullable=True)  # Active | Renewal Progress | Renewal Upcoming | Expired | Unknown
    ssl_issuer = db.Column(db.String(255), nullable=True)
    ssl_subject = db.Column(db.String(255), nullable=True)
    ssl_serial_number = db.Column(db.String(200), nullable=True)
    ssl_fingerprint = db.Column(db.String(255), nullable=True)
    ssl_san_names = db.Column(db.Text, nullable=True)
    ssl_hostname = db.Column(db.String(255), nullable=True, index=True)
    ssl_type = db.Column(db.String(100), nullable=True)
    ssl_currency = db.Column(db.String(10), nullable=True)
    ssl_auto_renew = db.Column(db.String(32), nullable=True)
    ssl_renewal_in_progress = db.Column(db.Boolean, nullable=False, default=False)

    # ---- Website & operational metadata ----
    website_system = db.Column(db.String(255), nullable=True)
    website_url = db.Column(db.String(500), nullable=True)
    environment = db.Column(db.String(64), nullable=True)
    hosting_provider = db.Column(db.String(200), nullable=True)
    server_ip = db.Column(db.String(64), nullable=True)
    website_status = db.Column(db.String(64), nullable=True)
    primary_contact_email = db.Column(db.String(255), nullable=True)
    secondary_contact_email = db.Column(db.String(255), nullable=True)
    contact_phone = db.Column(db.String(64), nullable=True)
    domain_verification_status = db.Column(db.String(64), nullable=True, default="Unverified")
    ssl_verification_status = db.Column(db.String(64), nullable=True, default="Unverified")
    verification_status = db.Column(db.String(64), nullable=True, default="Unverified")
    verification_source = db.Column(db.String(160), nullable=True)
    last_independently_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_ssl_check = db.Column(db.DateTime(timezone=True), nullable=True)
    ssl_check_status = db.Column(db.String(64), nullable=True)
    monitoring_enabled = db.Column(db.Boolean, nullable=False, default=False)
    missing_fields = db.Column(db.Text, nullable=True)
    remarks = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    extra_fields_json = db.Column(db.JSON, nullable=False, default=dict)

    # Strict 10-day retention metadata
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

    # Relationships
    workbook = db.relationship("Workbook", back_populates="assets")
    parent_domain = db.relationship("Asset", remote_side=[id], back_populates="subdomains")
    subdomains = db.relationship("Asset", back_populates="parent_domain")
    pending_updates = db.relationship(
        "PendingUpdate",
        back_populates="asset",
        foreign_keys="PendingUpdate.asset_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    renewal_events = db.relationship(
        "RenewalEvent",
        back_populates="asset",
        foreign_keys="RenewalEvent.asset_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    monitoring_logs = db.relationship(
        "MonitoringLog",
        back_populates="asset",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    notification_logs = db.relationship(
        "NotificationLog",
        back_populates="asset",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def preserve_original_purchase_date(self, candidate_date) -> None:
        """Set original_domain_purchase_date only once; never overwrite it on renewals."""
        if self.original_domain_purchase_date is None and candidate_date is not None:
            self.original_domain_purchase_date = candidate_date

    def to_export_dict(self) -> dict:
        """Canonical ordered row values matching Sheet 1 (Current) export contract."""
        return {
            "Asset ID": self.asset_id,
            "Parent Domain ID": self.parent_domain.asset_id if self.parent_domain else "",
            "Parent / Registered Root Domain": self.parent_registered_root_domain or "",
            "S. No.": self.serial_number or "",
            "Organisation": self.organisation or "",
            "Record Owner / Responsible Person": self.record_owner or "",
            "Domain / Subdomain": self.domain_or_subdomain or "",
            "Type": self.asset_type or "",
            "Domain Registrar": self.domain_registrar or "",
            "Domain Purchase Date": self.original_domain_purchase_date.isoformat()
            if self.original_domain_purchase_date
            else (self.domain_purchase_date.isoformat() if self.domain_purchase_date else ""),
            "Domain Purchase Cost": float(self.domain_purchase_cost)
            if self.domain_purchase_cost is not None
            else "",
            "Domain Renewal Cost": float(self.domain_renewal_cost)
            if self.domain_renewal_cost is not None
            else "",
            "Domain Expiry Date": self.domain_expiry_date.isoformat() if self.domain_expiry_date else "",
            "Domain Auto-Renew": self.domain_auto_renew or "UNKNOWN",
            "Domain Expiry Notification": self.domain_expiry_notification or "",
            "Domain Renewal Status": (self.domain_renewal_status or "UNKNOWN").upper().replace(" ", "_"),
            "Latest Domain Renewal Start Date": self.latest_domain_renewal_start_date.isoformat()
            if self.latest_domain_renewal_start_date
            else "",
            "SSL Provider": self.ssl_provider or "",
            "SSL Purchase / Issue Date": self.ssl_issue_date.isoformat() if self.ssl_issue_date else "",
            "SSL Cost": float(self.ssl_cost) if self.ssl_cost is not None else "",
            "SSL Expiry Date": self.ssl_expiry_date.isoformat() if self.ssl_expiry_date else "",
            "SSL Renewal Status": self.ssl_renewal_status or "Unknown",
            "Website / System": self.website_system or "",
            "Website URL": self.website_url or "",
            "Last SSL Check": to_ist_display(self.last_ssl_check) or "",
            "SSL Check Status": self.ssl_check_status or "",
            "Domain Verification Status": self.domain_verification_status or "",
            "SSL Verification Status": self.ssl_verification_status or "",
            "Last Independently Verified": to_ist_display(self.last_independently_verified_at) or "",
            "Verification Status": self.verification_status or "Unverified",
            "Verification Source": self.verification_source or "",
            "Missing Fields": self.missing_fields or "",
            "Monitoring Enabled": "Yes" if self.monitoring_enabled else "No",
        }

    def to_dict(self) -> dict:
        from app.services.status_service import compute_asset_statuses

        status_info = compute_asset_statuses(self)
        return {
            "id": self.id,
            "asset_id": self.asset_id,
            "workbook_id": self.workbook_id,
            "parent_domain_id": self.parent_domain_id,
            "parent_registered_root_domain": self.parent_registered_root_domain,
            "serial_number": self.serial_number,
            "organisation": self.organisation,
            "record_owner": self.record_owner,
            "domain_or_subdomain": self.domain_or_subdomain,
            "asset_type": self.asset_type,
            "domain_registrar": self.domain_registrar,
            "domain_purchase_date": self.domain_purchase_date.isoformat() if self.domain_purchase_date else None,
            "original_domain_purchase_date": self.original_domain_purchase_date.isoformat()
            if self.original_domain_purchase_date
            else None,
            "latest_domain_renewal_start_date": self.latest_domain_renewal_start_date.isoformat()
            if self.latest_domain_renewal_start_date
            else None,
            "domain_expiry_date": self.domain_expiry_date.isoformat() if self.domain_expiry_date else None,
            "domain_auto_renew": self.domain_auto_renew or "UNKNOWN",
            "domain_renewal_status": self.domain_renewal_status or "UNKNOWN",
            "ssl_provider": self.ssl_provider,
            "ssl_issue_date": self.ssl_issue_date.isoformat() if self.ssl_issue_date else None,
            "ssl_expiry_date": self.ssl_expiry_date.isoformat() if self.ssl_expiry_date else None,
            "ssl_renewal_status": self.ssl_renewal_status or "Unknown",
            "website_system": self.website_system,
            "website_url": self.website_url,
            "domain_verification_status": self.domain_verification_status or "Unverified",
            "ssl_verification_status": self.ssl_verification_status or "Unverified",
            "verification_status": self.verification_status or "Unverified",
            "verification_source": self.verification_source,
            "last_independently_verified": to_ist_display(self.last_independently_verified_at)
            if self.last_independently_verified_at
            else None,
            "monitoring_enabled": self.monitoring_enabled,
            "missing_fields": self.missing_fields,
            "calculated_status": status_info,
            "extra_fields": self.extra_fields_json or {},
            "expires_at_display": to_ist_display(self.expires_at),
            "retention_status": self.retention_status,
        }
