import React from 'react';
import { renderToString } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import assert from 'assert';

const lsStore = new Map();
globalThis.localStorage = {
  getItem: (k) => (lsStore.has(k) ? lsStore.get(k) : null),
  setItem: (k, v) => lsStore.set(k, String(v)),
  removeItem: (k) => lsStore.delete(k),
  clear: () => lsStore.clear(),
};

globalThis.window = {
  location: { href: 'http://localhost:5173/documents', pathname: '/documents', origin: 'http://localhost:5173' },
  localStorage: globalThis.localStorage,
  innerWidth: 1280,
  addEventListener: () => {},
  removeEventListener: () => {},
  URL: { createObjectURL: () => 'blob:test', revokeObjectURL: () => {} },
};
globalThis.URL = globalThis.window.URL;
globalThis.document = {
  createElement: () => ({ href: '', download: '', click: () => {}, remove: () => {} }),
  body: { appendChild: () => {} },
  addEventListener: () => {},
  removeEventListener: () => {},
  visibilityState: 'visible',
};

import { AuthContext } from './src/context/AuthContext.jsx';
import { api, setAuthToken } from './src/api.js';
import {
  groupPermissionsByCategory,
  getPermissionUnavailabilityReason,
  isPermissionSelectableForScope,
  computePolicyDiff,
  formatRbacError,
} from './src/utils/rbacHelpers.js';
import MasterAdminRbacView from './src/components/MasterAdminRbacView.jsx';
import CompanyRbacView from './src/components/CompanyRbacView.jsx';
import BranchRbacPage from './src/pages/BranchRbacPage.jsx';
import Layout from './src/components/Layout.jsx';
import CompanyProtectedRoute from './src/components/CompanyProtectedRoute.jsx';
import BranchProtectedRoute from './src/components/BranchProtectedRoute.jsx';
import PlatformProtectedRoute from './src/components/PlatformProtectedRoute.jsx';

function renderWithAuth(user, node, initialEntries = ['/']) {
  const authVal = {
    user,
    portal: user?.role === 'MASTER_ADMIN' ? 'platform' : user?.role === 'GLOBAL_ADMIN' ? 'company' : 'app',
    mustChangePassword: false,
    loading: false,
    authHydrated: true,
    hasPermission: (p) => {
      if (!user) return false;
      if (user.role === 'GLOBAL_ADMIN') return true;
      if (user.role === 'ADMIN' && !p.startsWith('company:')) return true;
      return Array.isArray(user.permissions) && user.permissions.includes(p);
    },
    logout: () => {},
  };
  return renderToString(
    <AuthContext.Provider value={authVal}>
      <MemoryRouter initialEntries={initialEntries}>{node}</MemoryRouter>
    </AuthContext.Provider>
  );
}

// 1. Pure helpers: permission grouping, delegation ceilings, diffing, errors
async function main() {
{
  const items = [
    { code: 'platform.manage', category: 'Platform', description: 'Platform', platform_prohibited: true, company_only: false, can_delegate: false, max_delegatable_scope: 'none', available_for_company_role: false, available_for_branch_role: false },
    { code: 'document.view_company', category: 'Documents', description: 'View co', platform_prohibited: false, company_only: true, can_delegate: true, max_delegatable_scope: 'company', available_for_company_role: true, available_for_branch_role: false },
    { code: 'document.search', category: 'Documents', description: 'Search', platform_prohibited: false, company_only: false, can_delegate: true, max_delegatable_scope: 'branch', available_for_company_role: false, available_for_branch_role: true },
    { code: 'document.upload', category: 'Documents', description: 'Upload', platform_prohibited: false, company_only: false, can_delegate: false, max_delegatable_scope: 'none', available_for_company_role: false, available_for_branch_role: false },
  ];

  const grouped = groupPermissionsByCategory(items, 'doc');
  assert.strictEqual(grouped.length, 1);
  assert.strictEqual(grouped[0].category, 'Documents');
  assert.strictEqual(grouped[0].perms.length, 3);

  assert.strictEqual(isPermissionSelectableForScope(items[0], 'company'), false);
  assert.strictEqual(isPermissionSelectableForScope(items[0], 'branch'), false);
  assert.ok(getPermissionUnavailabilityReason(items[0], 'company').includes('Platform-only'));

  assert.strictEqual(isPermissionSelectableForScope(items[1], 'company'), true);
  assert.strictEqual(isPermissionSelectableForScope(items[1], 'branch'), false);
  assert.ok(getPermissionUnavailabilityReason(items[1], 'branch').includes('Company-wide'));

  assert.strictEqual(isPermissionSelectableForScope(items[2], 'branch'), true);
  assert.strictEqual(isPermissionSelectableForScope(items[2], 'company'), false);
  assert.ok(getPermissionUnavailabilityReason(items[2], 'company').includes('branch scope'));

  assert.strictEqual(isPermissionSelectableForScope(items[3], 'branch'), false);

  const diff = computePolicyDiff(
    [{ permission_code: 'document.upload', can_exercise: true, can_delegate: false, max_delegatable_scope: 'branch' }],
    { 'document.upload': { permission_code: 'document.upload', can_exercise: true, can_delegate: true, max_delegatable_scope: 'company' } }
  );
  assert.strictEqual(diff.length, 1);
  assert.strictEqual(diff[0].after.can_delegate, true);

  assert.ok(formatRbacError({ status: 409, message: 'Version mismatch' }).includes('Conflict (409)'));
  assert.ok(formatRbacError({ status: 403, message: 'Forbidden' }).includes('Access Denied (403)'));
}

// 2. API client contract checks (exact endpoints, methods, query params, error handling)
{
  const calls = [];
  setAuthToken('test-jwt');
  globalThis.fetch = async (url, opts = {}) => {
    calls.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
    return {
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: async () => ({ ok: true }),
    };
  };

  await api.getAdminRbacPermissions();
  await api.getCompanyAdminPolicy(12);
  await api.updateCompanyAdminPolicy(12, { expected_version: 1, reason: 'Enable upload', updates: [] });
  await api.masterAdminApproveRoleRequest(12, 99, { decision_reason: 'Approved by MA' });
  await api.listAdminRoleRequests({ companyId: 12, status: 'pending_review', page: 1, pageSize: 25 });

  await api.getCompanyRbacPermissions();
  await api.listCompanyRbacRoles({ includeRetired: true, page: 2, pageSize: 25 });
  await api.getCompanyRbacRoleDetail(7);
  await api.createCompanyRbacRole({ code: 'AUDITOR', name: 'Auditor', scope_type: 'branch', requires_single_branch: false, permissions: ['document.search'] });
  await api.updateCompanyRbacRole(7, { expected_version: 1, name: 'Auditor 2', permissions: ['document.search'], reason: 'Update' });
  await api.retireCompanyRbacRole(7, { expected_version: 2, reason: 'Retire' });
  await api.listCompanyRbacUsers({ page: 1, pageSize: 25, missingAssignmentOnly: true });
  await api.assignCompanyUserRole(5, { role_id: 7, branch_ids: [1], primary_branch_id: 1, reason: 'Assign' });
  await api.revokeCompanyUserRole(5, { reason: 'Revoke' });
  await api.listCompanyRoleRequests({ status: 'pending_review' });
  await api.approveCompanyRoleRequest(8, { decision_reason: 'Approve' });
  await api.rejectCompanyRoleRequest(8, { decision_reason: 'Reject' });

  await api.listBranchRbacUsers({ branchId: 3, search: 'alice' });
  await api.getBranchRbacPermissions(3);
  await api.listBranchUploaders();
  await api.assignBranchUploader(5, { branch_id: 3, reason: 'Assign uploader' });
  await api.revokeBranchUploader(5, { reason: 'Revoke uploader' });
  await api.submitBranchRoleRequest({ request_type: 'create_branch_role', branch_id: 3, proposed_name: 'Reviewer', requested_permissions: ['document.search'], reason: 'Need reviewer' });
  await api.listBranchRoleRequests();
  await api.withdrawBranchRoleRequest(11);

  assert.strictEqual(calls.length, 25);
  assert.strictEqual(calls[0].url, '/api/admin/rbac/permissions');
  assert.strictEqual(calls[1].url, '/api/admin/rbac/companies/12/admin-policy');
  assert.strictEqual(calls[2].method, 'PUT');
  assert.strictEqual(calls[4].url, '/api/admin/rbac/role-requests?company_id=12&status=pending_review&page=1&page_size=25');
  assert.strictEqual(calls[5].url, '/api/company/rbac/permissions');
  assert.ok(calls[6].url.includes('/api/company/rbac/roles?include_retired=true&page=2&page_size=25'));
  assert.ok(calls[11].url.includes('/api/company/rbac/users?') && calls[11].url.includes('missing_assignment_only=true'));
  assert.strictEqual(calls[12].method, 'PUT');
  assert.strictEqual(calls[17].url, '/api/branch/rbac/users?page=1&page_size=25&branch_id=3&search=alice');
  assert.strictEqual(calls[18].url, '/api/branch/rbac/permissions?branch_id=3');
  assert.strictEqual(calls[20].url, '/api/branch/rbac/users/5/uploader');
  assert.strictEqual(calls[24].url, '/api/branch/rbac/role-requests/11/withdraw');

  // Verify 403 / 409 ApiError propagation
  globalThis.fetch = async () => ({
    ok: false,
    status: 409,
    headers: { get: () => 'application/json' },
    json: async () => ({ detail: 'Policy version conflict' }),
  });
  let caught = null;
  try {
    await api.updateCompanyAdminPolicy(12, { expected_version: 1, reason: 'test', updates: [] });
  } catch (e) {
    caught = e;
  }
  assert.ok(caught && caught.status === 409 && caught.message.includes('Policy version conflict'));
}

// 3. Portal & Role Visibility + Route Guards SSR Checks
{
  const staffUser = { id: 10, name: 'Staff', role: 'STAFF', permissions: ['document.upload'] };
  const branchAdmin = { id: 11, name: 'BranchAdmin', role: 'ADMIN', branch_id: 1, assigned_branch_ids: [1], permissions: ['role.view', 'role.assign', 'role.revoke', 'role.request_change', 'user.view_branch'] };
  const companyAdmin = { id: 12, name: 'CompanyAdmin', role: 'GLOBAL_ADMIN', permissions: [] };
  const masterAdmin = { id: 13, name: 'MasterAdmin', role: 'MASTER_ADMIN', identity_type: 'master_admin' };

  const staffNav = renderWithAuth(staffUser, <Layout />);
  assert.ok(!staffNav.includes('/branch/uploaders'));
  assert.ok(!staffNav.includes('/branch/role-requests'));
  assert.ok(!staffNav.includes('/company/roles'));

  const baNav = renderWithAuth(branchAdmin, <Layout />);
  assert.ok(baNav.includes('/branch/uploaders'));
  assert.ok(baNav.includes('/branch/role-requests'));
  assert.ok(!baNav.includes('/company/roles'));
  assert.ok(!baNav.includes('/company/role-assignments'));

  const gaNav = renderWithAuth(companyAdmin, <Layout />);
  assert.ok(gaNav.includes('/company/roles'));
  assert.ok(gaNav.includes('/company/role-assignments'));
  assert.ok(gaNav.includes('/company/role-requests'));
  assert.ok(!gaNav.includes('/branch/uploaders'));

  // Route guards block unauthorized users
  const staffInCompany = renderWithAuth(staffUser, <CompanyProtectedRoute><div>SECRET_COMPANY</div></CompanyProtectedRoute>);
  assert.ok(!staffInCompany.includes('SECRET_COMPANY'));

  const baInCompany = renderWithAuth(branchAdmin, <CompanyProtectedRoute><div>SECRET_COMPANY</div></CompanyProtectedRoute>);
  assert.ok(!baInCompany.includes('SECRET_COMPANY'));

  const staffInBranch = renderWithAuth(staffUser, <BranchProtectedRoute><div>SECRET_BRANCH</div></BranchProtectedRoute>);
  assert.ok(!staffInBranch.includes('SECRET_BRANCH'));

  const gaInPlatform = renderWithAuth(companyAdmin, <PlatformProtectedRoute><div>SECRET_PLATFORM</div></PlatformProtectedRoute>);
  assert.ok(!gaInPlatform.includes('SECRET_PLATFORM'));

  // Render RBAC views cleanly
  const maHtml = renderWithAuth(masterAdmin, <MasterAdminRbacView companies={[{ id: 1, name: 'Acme', code: 'ACME', status: 'active' }]} />);
  assert.ok(maHtml.includes('Access Control &amp; Company Admin Policies'));

  const coRolesHtml = renderWithAuth(companyAdmin, <CompanyRbacView section="roles" branchesList={[{ id: 1, name: 'HQ' }]} />);
  assert.ok(coRolesHtml.includes('Company Roles &amp; Permissions'));
  assert.ok(coRolesHtml.includes('Create Custom Role'));

  const coAssignHtml = renderWithAuth(companyAdmin, <CompanyRbacView section="assignments" branchesList={[{ id: 1, name: 'HQ' }]} />);
  assert.ok(coAssignHtml.includes('User Role Assignments'));

  const coReqHtml = renderWithAuth(companyAdmin, <CompanyRbacView section="requests" branchesList={[{ id: 1, name: 'HQ' }]} />);
  assert.ok(coReqHtml.includes('Role Change Request Queue'));

  const baUploadersHtml = renderWithAuth(branchAdmin, <BranchRbacPage defaultTab="uploaders" />);
  assert.ok(baUploadersHtml.includes('Branch Access Control'));
  assert.ok(baUploadersHtml.includes('UPLOADER Management'));
  assert.ok(!baUploadersHtml.includes('Create Custom Role'));

  const baReqHtml = renderWithAuth(branchAdmin, <BranchRbacPage defaultTab="requests" />);
  assert.ok(baReqHtml.includes('Submit Role Change Request'));
}

console.log('ALL PHASE 4 RBAC FRONTEND TESTS PASSED');
}
main().catch((e) => { console.error(e); process.exit(1); });
