# Phase 5.2 — Complete 20-Item Application Workflow Validation

## 1. Validation Scope & Ground Rules

- Every workflow must be executed against a **dedicated local or staging MySQL 8 database** (`DATABASE_BACKEND=mysql`, `MYSQL_AUTH_EXTENSIONS_ENABLED=true`, migrations `001`–`007` applied).
- **Workbook contract preservation:** Sheet names, original column names, column ordering, and existing data must round-trip identically on import and export.
- **Cross-user isolation:** Non-admin users may only access assigned assets, their own conversations, and their own notifications.
- **No simulated PASS:** Inside the AI Studio sandbox (no live MySQL 8 server or Flask runtime), live end-to-end execution is **`BLOCKED`**. Offline unit-test coverage is noted separately.

## 2. 20-Workflow Validation Matrix

| ID | Workflow | Primary Routes / CLI | Expected Result | Offline Unit Coverage | Live MySQL Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **WF-01** | First Admin Bootstrap | `POST /setup` or `flask --app run.py create-admin` | Creates single `SUPER_ADMIN` with 10-day expiry; refuses second bootstrap once valid admin exists | Covered (Phase 2/4.8.2 mocked tests) | `BLOCKED` (needs live MySQL) |
| **WF-02** | Admin Login & Session | `POST /login` | Authenticates password hash, sets HttpOnly session cookie, rejects wrong password & inactive users | Covered | `BLOCKED` |
| **WF-03** | User Registration | `POST /api/auth/register` | Creates unapproved user awaiting email OTP & admin approval; rejects duplicate emails | Covered | `BLOCKED` |
| **WF-04** | Email 6-Digit OTP Verification | `POST /api/auth/otp/request`, `/verify`, `/api/auth/email/replace` | Generates 6-digit OTP, enforces expiry/attempts/lockout, stores hash only (never plaintext) | Covered | `BLOCKED` |
| **WF-05** | Admin User Approval / Deactivation | `POST /api/admin/users/<id>/approve`, `/deactivate` | Approval enables login; deactivation increments session version and revokes active access | Covered | `BLOCKED` |
| **WF-06** | Workbook Upload & Security | `POST /api/workbooks/upload` | Accepts valid `.xlsx`; rejects invalid extensions, oversized files, path traversal, and zip bombs | Covered (Phase 3/5.5 unit tests) | `BLOCKED` |
| **WF-07** | Workbook Preview & Validation | `GET /api/workbooks/<id>/preview`, `POST /validate`, `GET /validation` | Reports row/column validation issues without mutating active assets | Covered | `BLOCKED` |
| **WF-08** | Workbook Import (Contract Preserved) | `POST /api/workbooks/<id>/import` | Imports assets & workbook metadata preserving exact sheet names, columns, and column order | Covered | `BLOCKED` |
| **WF-09** | Workbook Export | `GET /api/workbooks/active/export` | Downloads `.xlsx` preserving original sheet name, headers, ordering, and values | Covered | `BLOCKED` |
| **WF-10** | Workbook Replace & Merge | `GET/POST /api/workbooks/<id>/replace*`, `/merge*`, `/cancel` | Preview matches apply; cancel leaves active workbook untouched | Covered | `BLOCKED` |
| **WF-11** | Custom Fields CRUD | `GET/POST /api/custom-fields`, `PATCH/PUT /api/custom-fields/<id>` | Creates and updates custom field definitions without altering original workbook columns | Covered | `BLOCKED` |
| **WF-12** | Asset Listing, Detail & Filters | `GET /api/assets`, `GET /api/assets/<asset_code>` | Returns accurate asset data respecting pagination, filters, and user scope | Covered | `BLOCKED` |
| **WF-13** | Authorised Contacts & Verification | `GET/POST/PATCH /api/contacts*`, `/enable`, `/disable`, `/verify/request`, `/verify/phone`, `/api/verify/email` | Context-bound HMAC-SHA256 (`hmac_v2:`) OTP/token storage; fails closed if secret unset | Covered (Phase 4.8.1/4.8.2) | `BLOCKED` |
| **WF-14** | Contact-to-Asset Scope Assignment | `POST /api/contacts/<id>/assets`, `GET /api/access/assets-catalog` | Grants/revokes asset scope; unmapped assets disappear from scoped user views | Covered | `BLOCKED` |
| **WF-15** | Domain Renewal Lifecycle | `GET /api/domain-renewals/pending`, `POST /api/domain-renewals`, `/approve`, `/reject`, `/cancel`, `GET /history` | Pure-PyMySQL workflow transitions pending → approved/rejected/cancelled; SSL untouched | Covered (Phase 4.8.2) | `BLOCKED` |
| **WF-16** | Independent SSL Monitoring View | `GET /api/ssl`, `/ssl` | Displays live SSL state independently from domain renewal expiry | Covered | `BLOCKED` |
| **WF-17** | Domain Expiry & Dashboard Overview | `GET /api/domains`, `GET /api/dashboard/overview`, `/overview` | Aggregated counts match database rows; timezone `Asia/Kolkata` preserved | Covered | `BLOCKED` |
| **WF-18** | Pending Verification & Renewal Agent | `GET /api/pending`, `/api/pending/<id>`, `POST /action`, `GET /api/renewal-agent/cases`, `/messages` | Pure-PyMySQL reads; `reverify` and `chat-submit` return honest `501 NOT_CONFIGURED` until enabled | Covered (Phase 4.8.2) | `BLOCKED` |
| **WF-19** | AI Chat & Notifications | `POST /api/chat`, `GET /api/notifications` | Scoped per user; returns honest `NOT_CONFIGURED` when `GEMINI_API_KEY` absent | Covered | `BLOCKED` |
| **WF-20** | Cross-User Isolation & Unauth Guards | All protected `/api/*` & `/api/admin/*` routes | Unauthenticated requests return `401`/`403`/`302`; User A cannot read User B's assets, chats, or notifications | Covered (Phase 4.8.1/5.5) | `BLOCKED` |

## 3. Running the Live Guarded Probe Locally

```bash
# List all 20 workflows (read-only)
python scripts/validate_workflows_live.py --list

# Probe running local Flask server (safe: unauthenticated checks only, confirms target is non-prod)
python scripts/validate_workflows_live.py --base-url http://127.0.0.1:5000 --confirm-test-db
```

## 4. Cross-User Isolation Sign-Off Checklist (Run on Local MySQL 8)

Create two non-admin test accounts (**User A** assigned only Asset `AST-001`; **User B** assigned only Asset `AST-002`):

1. **Assets:** User A requesting `GET /api/assets/AST-002` returns `403` or `404` (never returns Asset B's row).
2. **Asset list:** User A's `GET /api/assets` contains `AST-001` only; User B's contains `AST-002` only.
3. **Domains / SSL / Pending:** User A's `/api/domains`, `/api/ssl`, `/api/pending` never leak `AST-002`.
4. **Conversations / Chat:** User A cannot query or append to User B's `conversation_uid`.
5. **Notifications:** User A's `/api/notifications` never returns User B's notifications.
6. **Admin endpoints:** Both User A and User B receive `403` on `/api/admin/health`, `/api/audit`, `/api/workbooks/active` (`DELETE`), and `/api/admin/users/<id>/approve`.
7. **Revoked session:** After Admin deactivates User B, User B's existing cookie is immediately rejected on the next API request.
