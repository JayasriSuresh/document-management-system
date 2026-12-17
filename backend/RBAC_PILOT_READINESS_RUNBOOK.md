# Dynamic RBAC — Pilot Readiness & Rollback Runbook (Stage 5.3)

## 1. Preconditions for `legacy` → `shadow`
1. **Alembic Schema:** Confirm `alembic current` is at `m4a5b6c7d8e9` (or newer approved head).
2. **Read-Only Readiness Gate:** Run `python -m app.cli.rbac_shadow_report --assess-company <company_id>` and verify `blockers == []` (`verdict` is `READY WITH CONDITIONS` or `READY`):
   - Every active user has **exactly 1** active `UserRoleAssignment` with a non-null `role_id`.
   - Zero expired active assignments, zero retired/inactive `CompanyRole` assignments, zero cross-company assignments.
   - Every active user has a valid primary `UserBranchAssignment` matching `users.branch_id` and active `Branch` records.
   - All built-in role snapshots (`GLOBAL_ADMIN`, `ADMIN`, `STAFF`, `UPLOADER`) match code-owned `ROLE_PERMISSIONS` (minus `PLATFORM_TENANT_PROHIBITED`, and minus `COMPANY_ONLY_PERMISSIONS` for branch roles).
   - `CompanyAdminPolicy` rows cover all `ALL_PERMISSIONS` and all `PLATFORM_TENANT_PROHIBITED` permissions have `can_exercise=False, can_delegate=False`.
   - `resolve_dynamic_authz(db, user, company)` returns `allowed=True` for 100% of active users.
3. **Pre-Change Backup:** Export `0600` backup with SHA-256 checksum via `app.cli.stage_5_1_parity.export_stage_5_1_backup`.
4. **Regression Baseline:** Focused RBAC, MFA, Invoice, Folder, and Branch-User suites pass before enabling shadow mode.

## 2. Scope of Current Shadow Pilot vs. Mandatory Pre-Enforcement Parity
- **Current Shadow Pilot Scope:** Shadow comparison currently runs at the `PermissionChecker` (`require_permission` / `@requires`) gate and validates **permission-code decisions** and user primary branch validity. It does **not** yet prove full resource-level parity.
- **Mandatory Pre-Enforcement Requirement:** Before any company is promoted from `shadow` to `enforced`, **resource-level parity validation** must be implemented and verified for:
  - `DocumentAccessPolicy` (document/invoice branch scope, uploader own-document, and 30-day window)
  - `FolderService` (company-wide vs branch-scoped folder permissions and cross-branch copy restrictions)
  - `invoice_issuance.py` (own vs `INVOICE_SALES_MANAGE_ALL_DRAFTS` draft ownership and creator/approver SoD)
  - Target-branch parameters (`requested_branch_id` from path/query/body rather than only default `ctx.branch_id`)

## 3. Preconditions for `shadow` → `enforced`
1. **Shadow Observation Period & Minimum Volume:**
   - Company has operated in `shadow` mode for at least **7–14 days**.
   - Minimum comparison volume: **≥ 1,000 shadow comparisons** (`total_comparisons >= 1000`) covering active user roles and representative permission categories (documents, folders, invoices, user/branch management, MFA). A low-traffic or zero-event window does **not** qualify.
2. **Verified Monitoring Availability:**
   - Persistent shadow log (`backend/logs/rbac_shadow.log` or `RBAC_SHADOW_LOG_PATH`) reports `monitoring_status == "ok"` with both `RBAC_SHADOW_MATCH` (`INFO`) and any `RBAC_SHADOW_MISMATCH`/`RBAC_SHADOW_ERROR` events captured continuously throughout the observation window.
3. **Acceptable Mismatch Thresholds:**
   - `dynamic_evaluation_errors == 0`
   - `invalid_assignment_counts == 0`
   - `missing_or_retired_role_counts == 0`
   - `branch_scope_mismatch_counts == 0`
   - `mismatch_rate == 0.0` (or every remaining mismatch is explicitly triaged and confirmed to be an intentional policy change rather than a defect).
4. **Resource-Level Parity & Readiness Re-Verification:** Resource-level parity validation completed and `rbac_shadow_report --assess-company <company_id>` confirms `blockers == []`.
5. **Explicit Master Admin Review & Sign-Off:** Documented, auditable manual Master Admin approval recorded before changing `rbac_mode` to `'enforced'` during an approved change window with rollback operator on standby.

## 4. Monitoring & Review Requirements
- Structured shadow logs (`dms.rbac.shadow` logger) emit JSON events at `INFO` (`RBAC_SHADOW_MATCH`), `WARNING` (`RBAC_SHADOW_MISMATCH`), and `ERROR` (`RBAC_SHADOW_ERROR`) to both stdout (`StreamHandler`) and persistent rotating file `backend/logs/rbac_shadow.log` (`RBAC_SHADOW_LOG_PATH`, 10 MB × 10 backups). Events contain `company_id`, `permission_code`, `mismatch_category`, `mismatch_direction`, `legacy_allowed`, `dynamic_allowed`, `role_code`, `branch_id`, `request_id`, `timestamp`, and `error_class` — **never** JWTs, passwords, MFA secrets, or document/invoice contents.
- **Filesystem Ownership & Permissions (POSIX):** `backend/logs/` must be owned by the application service user with mode `0700`, and `rbac_shadow.log` (plus rotated `.1`..`.10` backups) with mode `0600` (enforced at startup and rollover without following symlinks).
- **Single-Process Topology Constraint:** The built-in `_SecureShadowRotatingFileHandler` is safe for the confirmed single-process Uvicorn topology (`start.sh`). Multi-worker Gunicorn/Uvicorn deployments (`WEB_CONCURRENCY > 1`) must NOT share a single `RotatingFileHandler` file across processes; configure centralized stdout log shipping or per-worker `RBAC_SHADOW_LOG_PATH` files before enabling multi-worker production.
- Summarize active + all rotated logs via:
  `python -m app.cli.rbac_shadow_report --shadow-log backend/logs/rbac_shadow.log --company-id <id>`
- Or inspect in-process metrics via Master Admin endpoint `GET /api/admin/rbac/shadow-summary` and readiness via `GET /api/admin/rbac/companies/{company_id}/readiness`.

## 4. Safeguards Against Accidental Mode Changes
- `companies.rbac_mode` is never modified by user, role, or policy management APIs (`POST/PUT/PATCH /api/company/rbac/*` and `/api/branch/rbac/*` cannot toggle `rbac_mode`).
- `PermissionChecker` and `_build_auth_context` only switch to Dynamic RBAC enforcement when `company.rbac_mode == 'enforced'` (normalized lowercase); all other values default to legacy behavior (`shadow` runs non-blocking comparison only).

## 5. Rollback Procedure (`enforced` / `shadow` → `legacy`)
1. **Immediate Mode Revert:** In a single transaction, set `UPDATE companies SET rbac_mode = 'legacy' WHERE id = <company_id>;` (or via approved platform maintenance command).
2. **Session/Version Refresh:** If role snapshots or policies were also modified, restore from the verified `0600` backup using `rollback_stage_5_1` (which restores `company_roles.version` pointers and `company_admin_policies` and increments `users.authz_version` and `companies.admin_policy_version` without deleting immutable `CompanyRoleVersion` rows).
3. **Verify Legacy Behavior Restored:**
   - Confirm `SELECT rbac_mode FROM companies WHERE id = <company_id>` returns `'legacy'`.
   - Confirm requests authenticate and authorize using `ROLE_PERMISSIONS` + `users.role`.
   - Confirm `RBAC_SHADOW_*` logging stops for the reverted company.
4. **Audit History Preservation:**
   - Never delete `audit_logs`, `company_role_versions`, or historical `user_role_assignments` rows during rollback; all rollback actions record new audit events (`ActorType.SYSTEM` / `MASTER_ADMIN`).
