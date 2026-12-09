/**
 * Pure UI helpers for Dynamic RBAC Access Control screens.
 * Never hardcodes permission availability or authorization decisions;
 * operates strictly on backend-returned permission metadata and policies.
 */

export function groupPermissionsByCategory(items = [], search = '') {
  const q = (search || '').trim().toLowerCase();
  const grouped = new Map();
  for (const item of items) {
    if (q) {
      const hay = `${item.code || ''} ${item.category || ''} ${item.description || ''}`.toLowerCase();
      if (!hay.includes(q)) continue;
    }
    const cat = item.category || 'General';
    if (!grouped.has(cat)) grouped.set(cat, []);
    grouped.get(cat).push(item);
  }
  return Array.from(grouped.entries()).map(([category, perms]) => ({ category, perms }));
}

export function getPermissionUnavailabilityReason(item, scopeType = 'branch') {
  if (!item) return 'Unavailable';
  if (item.platform_prohibited) {
    return 'Platform-only permission — prohibited for all tenant roles.';
  }
  if (!item.can_delegate) {
    return 'Not delegatable under current Company Admin delegation policy.';
  }
  if (scopeType === 'company' && !item.available_for_company_role) {
    return `Restricted to branch scope (max delegatable scope: ${item.max_delegatable_scope || 'branch'}).`;
  }
  if (scopeType === 'branch' && !item.available_for_branch_role) {
    return item.company_only
      ? 'Company-wide permission — cannot be assigned to branch-scoped roles.'
      : 'Unavailable for branch-scoped roles.';
  }
  return null;
}

export function isPermissionSelectableForScope(item, scopeType = 'branch') {
  if (!item || item.platform_prohibited) return false;
  if (scopeType === 'company') return Boolean(item.available_for_company_role);
  return Boolean(item.available_for_branch_role);
}

export function computePolicyDiff(originalPolicies = [], draftMap = {}) {
  const changes = [];
  for (const orig of originalPolicies) {
    const draft = draftMap[orig.permission_code];
    if (!draft) continue;
    if (
      Boolean(orig.can_exercise) !== Boolean(draft.can_exercise) ||
      Boolean(orig.can_delegate) !== Boolean(draft.can_delegate) ||
      (orig.max_delegatable_scope || 'branch') !== (draft.max_delegatable_scope || 'branch')
    ) {
      changes.push({
        permission_code: orig.permission_code,
        before: {
          can_exercise: Boolean(orig.can_exercise),
          can_delegate: Boolean(orig.can_delegate),
          max_delegatable_scope: orig.max_delegatable_scope || 'branch',
        },
        after: {
          can_exercise: Boolean(draft.can_exercise),
          can_delegate: Boolean(draft.can_delegate),
          max_delegatable_scope: draft.max_delegatable_scope || 'branch',
        },
      });
    }
  }
  return changes;
}

export function formatRbacError(err, fallback = 'Operation failed.') {
  if (!err) return fallback;
  const status = err.status;
  const msg = err.message || fallback;
  if (status === 409) {
    return `Conflict (409): ${msg} Please refresh to load the latest version.`;
  }
  if (status === 403) {
    return `Access Denied (403): ${msg}`;
  }
  if (status === 404) {
    return `Not Found (404): ${msg}`;
  }
  if (status === 422 || status === 400) {
    return msg;
  }
  if (status === 429) {
    return 'Too many requests (429). Please wait a moment and try again.';
  }
  return msg;
}

export const ASSIGNMENT_STATUS_BADGE = {
  active: { label: 'Active', bg: '#dcfce7', color: '#166534' },
  revoked: { label: 'Revoked', bg: '#fee2e2', color: '#991b1b' },
  expired: { label: 'Expired', bg: '#fef3c7', color: '#92400e' },
  missing: { label: 'Missing Assignment', bg: '#f1f5f9', color: '#475569' },
};

export const REQUEST_STATUS_BADGE = {
  pending_review: { label: 'Pending Review', bg: '#fef3c7', color: '#92400e' },
  approved: { label: 'Approved', bg: '#dcfce7', color: '#166534' },
  rejected: { label: 'Rejected', bg: '#fee2e2', color: '#991b1b' },
  withdrawn: { label: 'Withdrawn', bg: '#f1f5f9', color: '#475569' },
};
