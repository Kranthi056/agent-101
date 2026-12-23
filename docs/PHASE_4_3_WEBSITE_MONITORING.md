# Phase 4.3 — Website Availability Monitoring (MySQL / PyMySQL)

## Implementation
- **`app/services/website_monitor_core.py`** (pure stdlib SSRF-hardened checker)
- **`app/services/website_monitoring_mysql_service.py`** (PyMySQL service persisting idempotent results in `monitoring_logs`)

## Scope & Strict Prohibitions
- Checks **only** the `website_url` stored on an authorised active workbook asset.
- Never crawls websites, discovers subdomains, probes admin endpoints, follows sitemaps/`robots.txt`, executes JavaScript, or submits forms/credentials.
- `POST /api/monitoring/website/<asset_code>/check` rejects any request body fields (`UNEXPECTED_FIELD`, HTTP 400).

## SSRF, DNS Rebinding & Redirect Protections
1. **URL Validation (`validate_website_url`):**
   - Allows only `http` and `https` schemes.
   - Blocks `localhost`, `localhost.localdomain`, `*.local`, `*.internal`, `*.home.arpa`, `metadata.google.internal`, `metadata.goog`, embedded credentials, control chars, whitespace, non-standard ports (unless explicitly overridden), and invalid DNS labels.
   - Blocks non-public IP literals including loopback, private IPv4/IPv6, IPv4-mapped IPv6, link-local, multicast, reserved, unspecified, and cloud metadata IPs (`169.254.169.254`, `169.254.170.2`, `100.100.100.200`, `fd00:ec2::254`).
2. **DNS Resolution & Anti-Rebinding:**
   - Resolves DNS once per hop and validates **every** returned IP via `is_ip_public_and_safe()` + metadata check.
   - Uses custom `_PinnedHTTPConnection` / `_PinnedHTTPSConnection` subclasses connecting directly to the pre-validated numeric IP and re-checking `sock.getpeername()[0]` before sending requests.
   - HTTPS preserves exact `server_hostname` SNI and enforces TLS 1.2+ with `CERT_REQUIRED` + `check_hostname=True`.
3. **Redirect Safety:**
   - Disables automatic redirect following.
   - For every `301`/`302`/`303`/`307`/`308` hop, resolves destination via `urljoin`, re-validates scheme/hostname/DNS/IP, detects redirect loops (`REDIRECT_LOOP`), and enforces `WEBSITE_CHECK_MAX_REDIRECTS` (default `3`, capped at `5`).
4. **Conservative Request Limits:**
   - Prefers `HEAD`, falling back to `GET` only on `405`/`501`.
   - Reads at most `4096` bytes (`MAX_RESPONSE_BYTES`).
   - Conservative timeout `WEBSITE_CHECK_TIMEOUT_SECONDS` (default `6.0s`, bounded `1..15s`).

## Distinct Availability Classifications
`AVAILABLE`, `HTTP_ERROR`, `DNS_FAILURE`, `CONNECTION_REFUSED`, `TIMEOUT`, `TLS_FAILURE`, `UNSAFE_DESTINATION`, `INVALID_URL`, `SKIPPED`.

Valid HTTP error responses (e.g., `404`) are classified as `HTTP_ERROR` with `http_status_code=404`, distinct from DNS/connection/TLS failures.

## Deduplication & Retention
- Deduplicated via SHA-256 `idempotency_key` over `(WEBSITE_AVAILABILITY, workbook_id, asset_pk, url, run_id_or_day)` so multiple users sharing an asset never trigger repeated checks.
- Persisted in existing `monitoring_logs` table (using additive migration `006` columns) under strict 10-day retention.
