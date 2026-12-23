# Phase 4.2 — Domain & SSL Monitoring (MySQL / PyMySQL)

## Implementation (`app/services/domain_ssl_monitoring_mysql_service.py`)

### Reused Modules
- `app/services/monitoring_core.py` (`is_root_domain_eligible`, `build_expiry_cycle`, `calculate_reminder_stage`).
- `app/services/status_service.py` (`calculate_expiry_status` with explicit `threshold_days` and `Asia/Kolkata` business date).
- `app/services/domain_verification_service.py` (`UnconfiguredDomainAdapter` default + opt-in `RdapDomainAdapter`).
- `app/services/ssl_inspector.py` (`inspect_certificate_tls` with exact-hostname validation, SNI, `CERT_REQUIRED`, TLS 1.2+, numeric-IP anti-DNS-rebinding connect, and private/loopback/IPv4-mapped-IPv6 blocking).

### Domain Monitoring Rules
- Subdomains (rows with `parent_domain_id` or subdomain type without `independent_registration=true`) are marked `SKIPPED_SUBDOMAIN` and never treated as independently registered domains.
- No simplistic last-two-label domain extraction is used.
- `UnconfiguredDomainAdapter` honestly reports `UNAVAILABLE` / `confidence_status=UNAVAILABLE`; RDAP observations distinguish `CONFIRMED`, `ESTIMATED`, and `UNAVAILABLE`.
- Approved workflow statuses use `Asia/Kolkata` date boundaries and 15-day inclusive threshold:
  - `Renewal Progress` (precedence)
  - `Unknown` (missing expiry)
  - `Expired` (`< 0` days remaining)
  - `Renewal Upcoming` (`0..15` days inclusive)
  - `Active` (`> 15` days)
- Never overwrites approved `domain_expiry_date`; queues a deduplicated `PENDING` `PendingUpdate` (`source_channel="DOMAIN_MONITOR"`) when a `VERIFIED` observation differs.

### SSL Monitoring Rules
- Inspects strictly `asset.ssl_hostname` (or `asset.domain_or_subdomain`) on port 443.
- Never disables TLS certificate verification or treats hostname mismatch as a valid or expired cert.
- Reports distinct technical outcomes (`VALID`, `EXPIRING`, `EXPIRED`, `HOSTNAME_MISMATCH`, `UNTRUSTED_CERT`, `INVALID_CERT`, `TLS_ERROR`, `DNS_ERROR`, `BLOCKED_NETWORK`, `NOT_INSPECTED`) separately from business renewal status.
- Updates only `last_ssl_check`, `ssl_check_status`, and `ssl_renewal_status`; never modifies `ssl_expiry_date` or any `domain_*` column.
- Queues a deduplicated `PENDING` `PendingUpdate` (`source_channel="SSL_READER"`) when a trusted certificate differs in expiry or fingerprint.

### Idempotency, Retention & APIs
- Stores observations in `monitoring_logs` using SHA-256 `idempotency_key` scoped to `(monitoring_type, workbook_id, asset_pk, run_id_or_day)` with 10-day retention cap.
- Existing SSL routes in `app/routes/ssl_monitoring.py` now import `VIEW_ROLES` from `app.security.auth_user` and execute pure PyMySQL paths when `DATABASE_BACKEND=mysql`.
- `GET /api/monitoring/assets/<asset_code>/observations` exposes authorised latest Domain, SSL, and Website results.
