"""
Module 4 – Centralized Permission Definitions.

All permission identifiers are defined here as stable constants.
No hardcoded string literals should be scattered throughout the application.
"""

from typing import Dict, FrozenSet, Set


# ── Document Permissions ─────────────────────────────────────────────────────
DOCUMENT_UPLOAD = "document.upload"
DOCUMENT_UPLOAD_SUBMIT = "document.upload_submit"
DOCUMENT_APPROVE_SUBMISSION = "document.approve_submission"
DOCUMENT_VIEW_OWN = "document.view_own"
DOCUMENT_VIEW_BRANCH = "document.view_branch"
DOCUMENT_VIEW_COMPANY = "document.view_company"
DOCUMENT_SEARCH = "document.search"
DOCUMENT_DOWNLOAD = "document.download"
DOCUMENT_DELETE = "document.delete"
DOCUMENT_PERMANENT_DELETE = "document.permanent_delete"
DOCUMENT_REPROCESS = "document.reprocess"
DOCUMENT_VIEW_HISTORY = "document.view_history"

# ── Invoice Permissions ──────────────────────────────────────────────────────
INVOICE_VIEW = "invoice.view"
INVOICE_DOWNLOAD = "invoice.download"
INVOICE_CREATE = "invoice.create"

# ── Module 13: Outbound Sales Invoices & Master Data Permissions ──────────────
INVOICE_SALES_CREATE = "invoice.sales.create"
INVOICE_SALES_EDIT = "invoice.sales.edit"
INVOICE_SALES_DISCARD = "invoice.sales.discard"
INVOICE_SALES_MANAGE_ALL_DRAFTS = "invoice.sales.manage_all_drafts"
INVOICE_SALES_SUBMIT = "invoice.sales.submit"
INVOICE_SALES_APPROVE = "invoice.sales.approve"
INVOICE_SALES_CANCEL = "invoice.sales.cancel"
INVOICE_SALES_VIEW = "invoice.sales.view"

CUSTOMER_MANAGE = "customer.manage"
CUSTOMER_VIEW = "customer.view"

GST_REGISTRATION_MANAGE = "gst_registration.manage"
GST_REGISTRATION_VIEW = "gst_registration.view"

# ── Administration Permissions ───────────────────────────────────────────────
USER_VIEW = "user.view"
USER_INVITE = "user.invite"
USER_ASSIGN_ROLE = "user.assign_role"
USER_DEACTIVATE = "user.deactivate"

USER_VIEW_BRANCH = "user.view_branch"
USER_INVITE_BRANCH = "user.invite_branch"
USER_UPDATE_BRANCH = "user.update_branch"
USER_DEACTIVATE_BRANCH = "user.deactivate_branch"
USER_ACTIVATE_BRANCH = "user.activate_branch"

BRANCH_VIEW = "branch.view"
BRANCH_CREATE = "branch.create"
BRANCH_EDIT = "branch.edit"

COMPANY_VIEW = "company.view"
COMPANY_MANAGE = "company.manage"

# ── Audit Log Permissions (Module 5) ─────────────────────────────────────────
AUDIT_VIEW_COMPANY = "audit.view_company"
AUDIT_VIEW_BRANCH = "audit.view_branch"
AUDIT_VIEW_PLATFORM = "audit.view_platform"

# ── Multi-Factor Authentication Permissions (Module 6) ───────────────────────
MFA_MANAGE_COMPANY = "mfa.manage_company"
MFA_MANAGE_PLATFORM = "mfa.manage_platform"
MFA_MANAGE_BRANCH = "mfa.manage_branch"

# ── Platform Master Admin Permissions ─────────────────────────────────────────
PLATFORM_MANAGE = "platform.manage"

# ── AI Configuration & Usage Permissions (Module 10) ─────────────────────────
AI_SETTINGS_VIEW = "ai.settings.view"
AI_SETTINGS_MANAGE = "ai.settings.manage"
AI_USAGE_VIEW = "ai.usage.view"

# ── Extraction Template & Human Verification Permissions (Module 11) ─────────
TEMPLATE_VIEW = "template.view"
TEMPLATE_CREATE = "template.create"
TEMPLATE_UPDATE = "template.update"
TEMPLATE_PUBLISH = "template.publish"
TEMPLATE_DELETE = "template.delete"

EXTRACTION_VIEW = "extraction.view"
EXTRACTION_REVIEW = "extraction.review"
EXTRACTION_EDIT = "extraction.edit"
EXTRACTION_APPROVE = "extraction.approve"
EXTRACTION_REPROCESS = "extraction.reprocess"
EXTRACTION_OVERRIDE = "extraction.override_validation"

# ── Company-Specific Document Types (Track 1) ───────────────────────────────
DOCUMENT_TYPE_VIEW = "document_type.view"
DOCUMENT_TYPE_MANAGE = "document_type.manage"
DOCUMENT_CLASSIFY = "document.classify"

# ── Hierarchical Folder Management (Track 2 Phase 2A & 2B) ───────────────────
FOLDER_VIEW = "folder.view"
FOLDER_MANAGE = "folder.manage"
DOCUMENT_MOVE_FOLDER = "document.move_folder"
DOCUMENT_COPY = "document.copy"

# ── Dynamic Role & Permission Management (Phase 3) ───────────────────────────
ROLE_VIEW = "role.view"
ROLE_CREATE = "role.create"
ROLE_UPDATE = "role.update"
ROLE_RETIRE = "role.retire"
ROLE_ASSIGN = "role.assign"
ROLE_REVOKE = "role.revoke"
ROLE_REQUEST_CHANGE = "role.request_change"
ROLE_APPROVE_REQUEST = "role.approve_request"
PERMISSION_POLICY_MANAGE = "permission_policy.manage"


ALL_PERMISSIONS: FrozenSet[str] = frozenset({
    DOCUMENT_UPLOAD,
    DOCUMENT_UPLOAD_SUBMIT,
    DOCUMENT_APPROVE_SUBMISSION,
    DOCUMENT_VIEW_OWN,
    DOCUMENT_VIEW_BRANCH,
    DOCUMENT_VIEW_COMPANY,
    DOCUMENT_SEARCH,
    DOCUMENT_DOWNLOAD,
    DOCUMENT_DELETE,
    DOCUMENT_PERMANENT_DELETE,
    DOCUMENT_REPROCESS,
    DOCUMENT_VIEW_HISTORY,
    INVOICE_VIEW,
    INVOICE_DOWNLOAD,
    INVOICE_CREATE,
    INVOICE_SALES_CREATE,
    INVOICE_SALES_EDIT,
    INVOICE_SALES_DISCARD,
    INVOICE_SALES_MANAGE_ALL_DRAFTS,
    INVOICE_SALES_SUBMIT,
    INVOICE_SALES_APPROVE,
    INVOICE_SALES_CANCEL,
    INVOICE_SALES_VIEW,
    CUSTOMER_MANAGE,
    CUSTOMER_VIEW,
    GST_REGISTRATION_MANAGE,
    GST_REGISTRATION_VIEW,
    USER_VIEW,
    USER_INVITE,
    USER_ASSIGN_ROLE,
    USER_DEACTIVATE,
    USER_VIEW_BRANCH,
    USER_INVITE_BRANCH,
    USER_UPDATE_BRANCH,
    USER_DEACTIVATE_BRANCH,
    USER_ACTIVATE_BRANCH,
    BRANCH_VIEW,
    BRANCH_CREATE,
    BRANCH_EDIT,
    COMPANY_VIEW,
    COMPANY_MANAGE,
    AUDIT_VIEW_COMPANY,
    AUDIT_VIEW_BRANCH,
    AUDIT_VIEW_PLATFORM,
    MFA_MANAGE_COMPANY,
    MFA_MANAGE_PLATFORM,
    MFA_MANAGE_BRANCH,
    PLATFORM_MANAGE,
    AI_SETTINGS_VIEW,
    AI_SETTINGS_MANAGE,
    AI_USAGE_VIEW,
    TEMPLATE_VIEW,
    TEMPLATE_CREATE,
    TEMPLATE_UPDATE,
    TEMPLATE_PUBLISH,
    TEMPLATE_DELETE,
    EXTRACTION_VIEW,
    EXTRACTION_REVIEW,
    EXTRACTION_EDIT,
    EXTRACTION_APPROVE,
    EXTRACTION_REPROCESS,
    EXTRACTION_OVERRIDE,
    DOCUMENT_TYPE_VIEW,
    DOCUMENT_TYPE_MANAGE,
    DOCUMENT_CLASSIFY,
    FOLDER_VIEW,
    FOLDER_MANAGE,
    DOCUMENT_MOVE_FOLDER,
    DOCUMENT_COPY,
    ROLE_VIEW,
    ROLE_CREATE,
    ROLE_UPDATE,
    ROLE_RETIRE,
    ROLE_ASSIGN,
    ROLE_REVOKE,
    ROLE_REQUEST_CHANGE,
    ROLE_APPROVE_REQUEST,
    PERMISSION_POLICY_MANAGE,
})


PERMISSION_METADATA: Dict[str, Dict[str, str]] = {
    # Documents
    DOCUMENT_UPLOAD: {"category": "Documents", "description": "Upload new documents into authorized branches and folders."},
    DOCUMENT_UPLOAD_SUBMIT: {"category": "Documents", "description": "Submit files into temporary quarantine for Branch Administrator approval (Upload-only)."},
    DOCUMENT_APPROVE_SUBMISSION: {"category": "Documents", "description": "Review, preview, approve, or reject pending upload submissions in authorized branches."},
    DOCUMENT_VIEW_OWN: {"category": "Documents", "description": "View documents uploaded by the user."},
    DOCUMENT_VIEW_BRANCH: {"category": "Documents", "description": "View documents belonging to assigned branches."},
    DOCUMENT_VIEW_COMPANY: {"category": "Documents", "description": "View documents across all branches in the company."},
    DOCUMENT_SEARCH: {"category": "Documents", "description": "Search accessible documents and metadata."},
    DOCUMENT_DOWNLOAD: {"category": "Documents", "description": "Download accessible document files."},
    DOCUMENT_DELETE: {"category": "Documents", "description": "Soft-delete accessible documents to Trash."},
    DOCUMENT_PERMANENT_DELETE: {"category": "Documents", "description": "Permanently purge soft-deleted documents."},
    DOCUMENT_REPROCESS: {"category": "Documents", "description": "Re-trigger OCR/extraction processing for documents."},
    DOCUMENT_VIEW_HISTORY: {"category": "Documents", "description": "View document version and lifecycle history."},
    # Invoices
    INVOICE_VIEW: {"category": "Invoices", "description": "View standardized supplier invoices."},
    INVOICE_DOWNLOAD: {"category": "Invoices", "description": "Download generated invoice PDFs and exports."},
    INVOICE_CREATE: {"category": "Invoices", "description": "Generate standardized invoice records."},
    # Sales Invoices
    INVOICE_SALES_CREATE: {"category": "Sales Invoices", "description": "Create draft outbound sales invoices."},
    INVOICE_SALES_EDIT: {"category": "Sales Invoices", "description": "Edit draft outbound sales invoices."},
    INVOICE_SALES_DISCARD: {"category": "Sales Invoices", "description": "Discard draft outbound sales invoices."},
    INVOICE_SALES_MANAGE_ALL_DRAFTS: {"category": "Sales Invoices", "description": "Edit or discard another user's draft sales invoice within authorized branch/company scope."},
    INVOICE_SALES_SUBMIT: {"category": "Sales Invoices", "description": "Submit draft sales invoices for approval."},
    INVOICE_SALES_APPROVE: {"category": "Sales Invoices", "description": "Approve or reject submitted sales invoices."},
    INVOICE_SALES_CANCEL: {"category": "Sales Invoices", "description": "Cancel issued sales invoices."},
    INVOICE_SALES_VIEW: {"category": "Sales Invoices", "description": "View outbound sales invoices."},
    # Customers & GST
    CUSTOMER_MANAGE: {"category": "Customers & GST", "description": "Create and update customer master records."},
    CUSTOMER_VIEW: {"category": "Customers & GST", "description": "View customer master records."},
    GST_REGISTRATION_MANAGE: {"category": "Customers & GST", "description": "Manage company GST registrations."},
    GST_REGISTRATION_VIEW: {"category": "Customers & GST", "description": "View company GST registrations."},
    # Users
    USER_VIEW: {"category": "Users", "description": "View users across the company."},
    USER_INVITE: {"category": "Users", "description": "Invite new users at the company level."},
    USER_ASSIGN_ROLE: {"category": "Users", "description": "Assign legacy user roles at the company level."},
    USER_DEACTIVATE: {"category": "Users", "description": "Deactivate or reactivate company user accounts."},
    USER_VIEW_BRANCH: {"category": "Users", "description": "View users within authorized branches."},
    USER_INVITE_BRANCH: {"category": "Users", "description": "Invite STAFF or UPLOADER users into authorized branches."},
    USER_UPDATE_BRANCH: {"category": "Users", "description": "Update non-admin user profile details within authorized branches."},
    USER_DEACTIVATE_BRANCH: {"category": "Users", "description": "Deactivate non-admin users within authorized branches."},
    USER_ACTIVATE_BRANCH: {"category": "Users", "description": "Reactivate eligible non-admin users within authorized branches."},
    # Branches & Company
    BRANCH_VIEW: {"category": "Branches & Company", "description": "View company branches."},
    BRANCH_CREATE: {"category": "Branches & Company", "description": "Create new branches in the company."},
    BRANCH_EDIT: {"category": "Branches & Company", "description": "Update branch details and active status."},
    COMPANY_VIEW: {"category": "Branches & Company", "description": "View company profile and quota details."},
    COMPANY_MANAGE: {"category": "Branches & Company", "description": "Manage company profile and settings."},
    # Audit
    AUDIT_VIEW_COMPANY: {"category": "Audit", "description": "View company-wide audit logs."},
    AUDIT_VIEW_BRANCH: {"category": "Audit", "description": "View branch-scoped audit logs."},
    AUDIT_VIEW_PLATFORM: {"category": "Audit", "description": "View platform-wide Master Admin audit logs."},
    # MFA
    MFA_MANAGE_COMPANY: {"category": "MFA", "description": "Manage company-wide MFA policies and resets."},
    MFA_MANAGE_PLATFORM: {"category": "MFA", "description": "Manage platform-wide MFA policies and Master Admin resets."},
    MFA_MANAGE_BRANCH: {"category": "MFA", "description": "Manage branch-level MFA policies and resets."},
    # Platform
    PLATFORM_MANAGE: {"category": "Platform", "description": "Perform platform-level Master Admin operations."},
    # AI
    AI_SETTINGS_VIEW: {"category": "AI", "description": "View AI provider configuration."},
    AI_SETTINGS_MANAGE: {"category": "AI", "description": "Configure AI providers and API settings."},
    AI_USAGE_VIEW: {"category": "AI", "description": "View AI token and cost usage metrics."},
    # Templates & Extraction
    TEMPLATE_VIEW: {"category": "Templates & Extraction", "description": "View extraction templates."},
    TEMPLATE_CREATE: {"category": "Templates & Extraction", "description": "Create new extraction templates."},
    TEMPLATE_UPDATE: {"category": "Templates & Extraction", "description": "Update draft extraction templates."},
    TEMPLATE_PUBLISH: {"category": "Templates & Extraction", "description": "Publish extraction template versions."},
    TEMPLATE_DELETE: {"category": "Templates & Extraction", "description": "Delete draft extraction templates."},
    EXTRACTION_VIEW: {"category": "Templates & Extraction", "description": "View document extraction results."},
    EXTRACTION_REVIEW: {"category": "Templates & Extraction", "description": "Review extracted document fields."},
    EXTRACTION_EDIT: {"category": "Templates & Extraction", "description": "Edit extracted document fields."},
    EXTRACTION_APPROVE: {"category": "Templates & Extraction", "description": "Approve verified document extractions."},
    EXTRACTION_REPROCESS: {"category": "Templates & Extraction", "description": "Reprocess document extraction."},
    EXTRACTION_OVERRIDE: {"category": "Templates & Extraction", "description": "Override extraction validation warnings."},
    # Document Types
    DOCUMENT_TYPE_VIEW: {"category": "Document Types", "description": "View company document types."},
    DOCUMENT_TYPE_MANAGE: {"category": "Document Types", "description": "Create and manage company document types."},
    DOCUMENT_CLASSIFY: {"category": "Document Types", "description": "Assign or update document classifications."},
    # Folders
    FOLDER_VIEW: {"category": "Folders", "description": "View accessible folders and hierarchy."},
    FOLDER_MANAGE: {"category": "Folders", "description": "Create, rename, move, copy, and delete folders."},
    DOCUMENT_MOVE_FOLDER: {"category": "Folders", "description": "Move documents between accessible folders."},
    DOCUMENT_COPY: {"category": "Folders", "description": "Create logical document copies into accessible folders."},
    # Role & Access Control
    ROLE_VIEW: {"category": "Role & Access Control", "description": "View roles, permissions, and assignments."},
    ROLE_CREATE: {"category": "Role & Access Control", "description": "Create company-owned custom roles."},
    ROLE_UPDATE: {"category": "Role & Access Control", "description": "Update company-owned custom roles and create new versions."},
    ROLE_RETIRE: {"category": "Role & Access Control", "description": "Retire unused custom roles."},
    ROLE_ASSIGN: {"category": "Role & Access Control", "description": "Assign or replace user roles within authorized scope."},
    ROLE_REVOKE: {"category": "Role & Access Control", "description": "Revoke active user role assignments within authorized scope."},
    ROLE_REQUEST_CHANGE: {"category": "Role & Access Control", "description": "Submit role creation, update, or assignment requests."},
    ROLE_APPROVE_REQUEST: {"category": "Role & Access Control", "description": "Approve or reject pending role change requests."},
    PERMISSION_POLICY_MANAGE: {"category": "Role & Access Control", "description": "Manage Company Admin permission and delegation policies."},
}


def is_valid_permission(perm: str) -> bool:
    """Validate that a permission identifier is officially recognized."""
    return perm in ALL_PERMISSIONS

