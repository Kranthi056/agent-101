# Renewal Intelligence Agent Workflow (Prompt 12.3)

## Overview

The end-to-end renewal intelligence pipeline connects:

1. **Workbook monitoring** (`scheduler_worker.py`) generating deduplicated `NotificationLog` reminders (15 / 10 / 5 / 2 / 0 / overdue-daily).
2. **Outgoing Gmail reminders** (`gmail.send` scope, default) and **Web Push** alerts via `notification_worker.py`.
3. **Incoming Gmail replies** (optional, explicit admin opt-in reconnect requesting `gmail.readonly` alongside `gmail.send`).
4. **Sender identity & anti-spoofing validation** against active, non-expired, email-verified `AuthorisedContact` records and per-asset permissions.
5. **Deterministic response parsing** (no LLM calls) classifying replies as `RENEWAL_COMPLETED`, `RENEWAL_NOT_COMPLETED`, `CLAIM_CORRECTION`, or `AMBIGUOUS`.
6. **Pending verification first** (`PendingUpdate` + `RenewalVerificationCase`). Incoming emails **never** modify `Current` (`Asset`) directly.
7. **Independent verification**:
   - **SSL certificates**: restricted live TLS reader (`inspect_certificate_tls`) targeting the exact hostname recorded on `Current` (never email-supplied URLs).
   - **Domain registrations**: provider-independent `DomainVerificationAdapter` protocol. Defaults honestly to `UnconfiguredDomainAdapter` (`VERIFICATION_UNAVAILABLE`). Optional standards-based `RdapDomainAdapter` is disabled by default (`DOMAIN_RDAP_ENABLED=false`) and blocks private/loopback/redirected URLs.
8. **Atomic verified auto-update** in a single DB transaction (with rollback on error): updates only the matching expiry field (`domain_expiry_date` or `ssl_expiry_date`), logs an approved `RenewalEvent`, marks `PendingUpdate` and `RenewalVerificationCase` verified, and cancels old-cycle reminders strictly for that renewal type.
9. **Post-commit confirmation emails** queued in `renewal_confirmation_deliveries` and dispatched independently with retries and deduplication. Email failures never roll back a verified renewal update.

## OAuth Scope Policy

- Default outgoing connection uses **only** `https://www.googleapis.com/auth/gmail.send`.
- Incoming reply reading uses `https://www.googleapis.com/auth/gmail.readonly` **only** after an administrator clicks **Reconnect with Read-Only** (`POST /api/gmail/oauth/start-incoming`) and explicitly toggles polling on (`PATCH /api/gmail/incoming-config`).
- `gmail.modify`, `gmail.compose`, `gmail.metadata`, `gmail.insert`, and `https://mail.google.com/` remain strictly forbidden.
- Incoming polling errors are recorded separately (`last_incoming_error_code`, `last_incoming_error_summary`) and never block outgoing Gmail reminders or Web Push.

## Configuration Keys (`.env.example`)

- `GMAIL_INCOMING_POLL_BATCH_SIZE` (default `25`)
- `GMAIL_INCOMING_MAX_BODY_BYTES` (default `65536`)
- `VERIFICATION_MAX_ATTEMPTS` (default `5`)
- `VERIFICATION_RETRY_SECONDS` (default `1800`)
- `VERIFICATION_JOB_BATCH_SIZE` (default `20`)
- `DOMAIN_VERIFICATION_PROVIDER` (default empty / unconfigured; set to `rdap` to opt in)
- `DOMAIN_RDAP_ENABLED` (default `false`)
- `DOMAIN_RDAP_TIMEOUT_SECONDS` (default `8.0`)
- `DOMAIN_RDAP_BOOTSTRAP_URL` (default `https://data.iana.org/rdap/dns.json`)

## Database Schema (Migration `0012_incoming_email_verification`)

- Extends `gmail_integrations` with `incoming_reply_enabled`, `incoming_read_scope_granted`, `last_incoming_poll_at`, `incoming_history_cursor`, `last_incoming_error_code`, and `last_incoming_error_summary`.
- Extends `gmail_oauth_states` with `requested_scopes` so OAuth callbacks only permit `gmail.readonly` when explicitly initiated for that state.
- Creates `incoming_renewal_messages` (unique `(connection_key, gmail_message_id)`).
- Creates `renewal_verification_cases` (`CHECK renewal_type IN ('DOMAIN', 'SSL')`).
- Creates `renewal_confirmation_deliveries` (unique `(case_id, contact_id, notification_kind)`).

## 10-Day Complete Retention (Option B)

`retention_service.purge_expired_data()` hard-deletes expired `RenewalConfirmationDelivery`, `RenewalVerificationCase`, and `IncomingRenewalMessage` rows (and cascades when parent workbooks/assets expire).

## Preview Mode Isolation

All `DEMO` incoming reply cases and mock endpoint handlers reside strictly under `public/preview/`. Production Flask code contains zero mock fallbacks and never contacts real Gmail/RDAP/TLS from Preview mode.
