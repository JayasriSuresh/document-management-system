import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { api } from '../api';
import ConfirmModal from './ConfirmModal';
import {
  REQUEST_STATUS_BADGE,
  groupPermissionsByCategory,
  computePolicyDiff,
  formatRbacError,
} from '../utils/rbacHelpers';

export default function MasterAdminRbacView({ companies: propCompanies = null, onToast = null }) {
  const [subTab, setSubTab] = useState('create_role'); // 'create_role' | 'catalogue' | 'policy' | 'approvals'
  const [companies, setCompanies] = useState(Array.isArray(propCompanies) ? propCompanies : []);
  const [companySearch, setCompanySearch] = useState('');
  const [selectedCompanyId, setSelectedCompanyId] = useState('');

  // Role Creator state
  const [roleTarget, setRoleTarget] = useState('specific_company'); // 'all_companies' | 'specific_company' | 'all_branches' | 'specific_branch'
  const [allBranchesTargetAllCompanies, setAllBranchesTargetAllCompanies] = useState(false);
  const [roleCompanyId, setRoleCompanyId] = useState('');
  const [roleBranchId, setRoleBranchId] = useState('');
  const [roleName, setRoleName] = useState('');
  const [roleCode, setRoleCode] = useState('');
  const [roleCodeDirty, setRoleCodeDirty] = useState(false);
  const [roleDescription, setRoleDescription] = useState('');
  const [requiresSingleBranch, setRequiresSingleBranch] = useState(false);
  const [roleSelectedPerms, setRoleSelectedPerms] = useState([]);
  const [rolePermSearch, setRolePermSearch] = useState('');
  const [creatingRole, setCreatingRole] = useState(false);
  const [companyRolesData, setCompanyRolesData] = useState({ branches: [], roles: [] });
  const [loadingCompanyRoles, setLoadingCompanyRoles] = useState(false);

  const [catalogue, setCatalogue] = useState([]);
  const [catalogueLoading, setCatalogueLoading] = useState(true);
  const [catalogueError, setCatalogueError] = useState('');
  const [permSearch, setPermSearch] = useState('');

  const [policyData, setPolicyData] = useState(null);
  const [draftMap, setDraftMap] = useState({});
  const [policyLoading, setPolicyLoading] = useState(false);
  const [policyError, setPolicyError] = useState('');
  const [policyConflict, setPolicyConflict] = useState(false);

  const [reason, setReason] = useState('');
  const [saving, setSaving] = useState(false);
  const [confirmSaveOpen, setConfirmSaveOpen] = useState(false);
  const [feedback, setFeedback] = useState(null);

  // Master Admin escalated role-request review queue (grant_global_admin)
  const [adminRequests, setAdminRequests] = useState([]);
  const [adminReqTotal, setAdminReqTotal] = useState(0);
  const [adminReqPage, setAdminReqPage] = useState(1);
  const [adminReqCompanyFilter, setAdminReqCompanyFilter] = useState('');
  const [adminReqStatusFilter, setAdminReqStatusFilter] = useState('pending_review');
  const [adminReqLoading, setAdminReqLoading] = useState(false);
  const [adminReqError, setAdminReqError] = useState('');
  const [approveTarget, setApproveTarget] = useState(null);
  const [approvalReason, setApprovalReason] = useState('');
  const [approving, setApproving] = useState(false);

  const loadAdminRequests = useCallback(async () => {
    setAdminReqLoading(true);
    setAdminReqError('');
    try {
      const res = await api.listAdminRoleRequests({
        companyId: adminReqCompanyFilter,
        status: adminReqStatusFilter,
        page: adminReqPage,
        pageSize: 25,
      });
      setAdminRequests(res?.items || []);
      setAdminReqTotal(res?.total || 0);
    } catch (err) {
      setAdminReqError(formatRbacError(err, 'Failed to load escalated role requests.'));
    } finally {
      setAdminReqLoading(false);
    }
  }, [adminReqCompanyFilter, adminReqStatusFilter, adminReqPage]);

  useEffect(() => {
    if (subTab === 'approvals') {
      loadAdminRequests();
    }
  }, [subTab, loadAdminRequests]);

  useEffect(() => {
    if (!roleCompanyId && companies.length > 0) {
      setRoleCompanyId(String(companies[0].id));
    }
  }, [companies, roleCompanyId]);

  const loadCompanyRolesForCreator = useCallback(async (cid) => {
    if (!cid) return;
    setLoadingCompanyRoles(true);
    try {
      const data = await api.getAdminCompanyRoles(cid);
      setCompanyRolesData({
        branches: Array.isArray(data?.branches) ? data.branches : [],
        roles: Array.isArray(data?.roles) ? data.roles : [],
      });
      if (data?.branches?.length > 0) {
        setRoleBranchId((prev) => (prev && data.branches.some((b) => String(b.id) === String(prev)) ? prev : String(data.branches[0].id)));
      } else {
        setRoleBranchId('');
      }
    } catch {
      setCompanyRolesData({ branches: [], roles: [] });
    } finally {
      setLoadingCompanyRoles(false);
    }
  }, []);

  useEffect(() => {
    if (subTab === 'create_role' && roleCompanyId) {
      loadCompanyRolesForCreator(roleCompanyId);
    }
  }, [subTab, roleCompanyId, loadCompanyRolesForCreator]);

  const roleScopeType = roleTarget === 'all_branches' || roleTarget === 'specific_branch' ? 'branch' : 'company';
  const roleAppliesToAllCompanies =
    roleTarget === 'all_companies' || (roleTarget === 'all_branches' && allBranchesTargetAllCompanies);

  const creatorPermissionsGrouped = useMemo(() => {
    const q = rolePermSearch.trim().toLowerCase();
    const eligible = catalogue.filter((c) => {
      if (c.platform_prohibited) return false;
      if (roleScopeType === 'branch' && c.company_only) return false;
      if (!q) return true;
      return (
        c.code.toLowerCase().includes(q)
        || (c.description || '').toLowerCase().includes(q)
        || (c.category || '').toLowerCase().includes(q)
      );
    });
    return groupPermissionsByCategory(eligible);
  }, [catalogue, roleScopeType, rolePermSearch]);

  const handleRoleNameChange = (val) => {
    setRoleName(val);
    if (!roleCodeDirty) {
      const generated = val
        .trim()
        .toUpperCase()
        .replace(/[^A-Z0-9]+/g, '_')
        .replace(/^_+|_+$/g, '')
        .slice(0, 48);
      setRoleCode(generated);
    }
  };

  const handleCreatePlatformRole = async (e) => {
    e.preventDefault();
    if (!roleName.trim() || !roleCode.trim()) {
      notify('Role name and code are required.', 'error');
      return;
    }
    if (roleSelectedPerms.length === 0) {
      notify('Select at least one permission for the new role.', 'error');
      return;
    }
    if (!roleAppliesToAllCompanies && !roleCompanyId) {
      notify('Select a target company.', 'error');
      return;
    }
    if (roleTarget === 'specific_branch' && !roleBranchId) {
      notify('Select a target branch.', 'error');
      return;
    }

    setCreatingRole(true);
    try {
      const payload = {
        code: roleCode.trim().toUpperCase(),
        name: roleName.trim(),
        description: roleDescription.trim() || null,
        scope_type: roleScopeType,
        apply_to_all_companies: roleAppliesToAllCompanies,
        company_id: roleAppliesToAllCompanies ? null : Number(roleCompanyId),
        branch_id: roleTarget === 'specific_branch' ? Number(roleBranchId) : null,
        requires_single_branch: roleScopeType === 'branch' ? requiresSingleBranch : false,
        permissions: roleSelectedPerms,
      };
      const res = await api.createAdminRbacRole(payload);
      const count = res?.created_companies?.length || 1;
      const skipped = res?.skipped_companies?.length || 0;
      notify(
        `Created role "${res.name}" (${res.code}) across ${count} compan${count === 1 ? 'y' : 'ies'}`
        + (skipped > 0 ? ` (${skipped} skipped because code already existed).` : '.')
      );
      setRoleName('');
      setRoleCode('');
      setRoleCodeDirty(false);
      setRoleDescription('');
      setRoleSelectedPerms([]);
      if (roleCompanyId) loadCompanyRolesForCreator(roleCompanyId);
    } catch (err) {
      notify(formatRbacError(err, 'Failed to create role.'), 'error');
    } finally {
      setCreatingRole(false);
    }
  };

  const notify = useCallback((msg, type = 'success') => {
    setFeedback({ msg, type });
    onToast?.(msg, type);
  }, [onToast]);

  const loadInitialData = useCallback(async () => {
    setCatalogueLoading(true);
    setCatalogueError('');
    try {
      const [permRes, compRes] = await Promise.all([
        api.getAdminRbacPermissions(),
        Array.isArray(propCompanies) && propCompanies.length > 0
          ? Promise.resolve(propCompanies)
          : api.listAdminCompanies().catch(() => []),
      ]);
      setCatalogue(Array.isArray(permRes?.items) ? permRes.items : []);
      const compList = Array.isArray(compRes) ? compRes : (compRes?.items || []);
      setCompanies(compList);
      if (!selectedCompanyId && compList.length > 0) {
        setSelectedCompanyId(String(compList[0].id));
      }
    } catch (err) {
      setCatalogueError(formatRbacError(err, 'Failed to load permission catalogue.'));
    } finally {
      setCatalogueLoading(false);
    }
  }, [propCompanies, selectedCompanyId]);

  useEffect(() => {
    loadInitialData();
  }, [loadInitialData]);

  useEffect(() => {
    if (Array.isArray(propCompanies) && propCompanies.length > 0) {
      setCompanies(propCompanies);
      if (!selectedCompanyId) {
        setSelectedCompanyId(String(propCompanies[0].id));
      }
    }
  }, [propCompanies, selectedCompanyId]);

  const loadCompanyPolicy = useCallback(async (cid) => {
    if (!cid) return;
    setPolicyLoading(true);
    setPolicyError('');
    setPolicyConflict(false);
    try {
      const res = await api.getCompanyAdminPolicy(Number(cid));
      setPolicyData(res);
      const nextDraft = {};
      for (const p of res?.policies || []) {
        nextDraft[p.permission_code] = {
          permission_code: p.permission_code,
          can_exercise: Boolean(p.can_exercise),
          can_delegate: Boolean(p.can_delegate),
          max_delegatable_scope: p.max_delegatable_scope || 'branch',
        };
      }
      setDraftMap(nextDraft);
    } catch (err) {
      setPolicyData(null);
      setPolicyError(formatRbacError(err, 'Failed to load Company Admin policy.'));
    } finally {
      setPolicyLoading(false);
    }
  }, []);

  useEffect(() => {
    if (selectedCompanyId) {
      loadCompanyPolicy(selectedCompanyId);
    }
  }, [selectedCompanyId, loadCompanyPolicy]);

  const catalogueByCode = useMemo(() => {
    const m = {};
    for (const item of catalogue) m[item.code] = item;
    return m;
  }, [catalogue]);

  const filteredCompanies = useMemo(() => {
    const q = companySearch.trim().toLowerCase();
    if (!q) return companies;
    return companies.filter((c) =>
      `${c.name || ''} ${c.code || ''} ${c.id || ''}`.toLowerCase().includes(q)
    );
  }, [companies, companySearch]);

  const selectedCompany = useMemo(
    () => companies.find((c) => String(c.id) === String(selectedCompanyId)) || null,
    [companies, selectedCompanyId]
  );

  const policyChanges = useMemo(
    () => computePolicyDiff(policyData?.policies || [], draftMap),
    [policyData, draftMap]
  );

  const policySummary = useMemo(() => {
    const list = Object.values(draftMap);
    return {
      total: list.length,
      exercisable: list.filter((p) => p.can_exercise && !catalogueByCode[p.permission_code]?.platform_prohibited).length,
      delegatable: list.filter((p) => p.can_delegate && !catalogueByCode[p.permission_code]?.platform_prohibited).length,
      companyScope: list.filter((p) => p.can_delegate && p.max_delegatable_scope === 'company' && !catalogueByCode[p.permission_code]?.platform_prohibited).length,
    };
  }, [draftMap, catalogueByCode]);

  const groupedCatalogue = useMemo(
    () => groupPermissionsByCategory(catalogue, permSearch),
    [catalogue, permSearch]
  );

  const readOnlyTenantCatalogue = useMemo(
    () => groupPermissionsByCategory(catalogue.filter((c) => !c.platform_prohibited), permSearch),
    [catalogue, permSearch]
  );

  const updateDraftField = (code, field, value) => {
    if (catalogueByCode[code]?.platform_prohibited) return;
    setDraftMap((prev) => ({
      ...prev,
      [code]: {
        ...(prev[code] || { permission_code: code, can_exercise: false, can_delegate: false, max_delegatable_scope: 'branch' }),
        [field]: value,
      },
    }));
  };

  const handleSavePolicy = async () => {
    if (!policyData || policyChanges.length === 0) return;
    setSaving(true);
    setPolicyError('');
    setPolicyConflict(false);
    try {
      const updates = policyChanges.map((ch) => ({
        permission_code: ch.permission_code,
        can_exercise: ch.after.can_exercise,
        can_delegate: ch.after.can_delegate,
        max_delegatable_scope: ch.after.max_delegatable_scope,
      }));
      const updated = await api.updateCompanyAdminPolicy(Number(selectedCompanyId), {
        expected_version: policyData.admin_policy_version,
        reason: reason.trim(),
        updates,
      });
      setPolicyData(updated);
      const nextDraft = {};
      for (const p of updated?.policies || []) {
        nextDraft[p.permission_code] = { ...p };
      }
      setDraftMap(nextDraft);
      setReason('');
      setConfirmSaveOpen(false);
      notify(`Company Admin policy updated to v${updated.admin_policy_version}.`, 'success');
    } catch (err) {
      setConfirmSaveOpen(false);
      if (err?.status === 409) {
        setPolicyConflict(true);
      }
      setPolicyError(formatRbacError(err, 'Failed to save Company Admin policy.'));
    } finally {
      setSaving(false);
    }
  };

  const handleMasterApproveRequest = async () => {
    if (!approveTarget) return;
    setApproving(true);
    setFeedback(null);
    try {
      const res = await api.masterAdminApproveRoleRequest(
        approveTarget.company_id,
        approveTarget.id,
        { decision_reason: approvalReason.trim() }
      );
      setApproveTarget(null);
      setApprovalReason('');
      notify(`Role request #${res.id} approved (${res.status}).`, 'success');
      loadAdminRequests();
    } catch (err) {
      setApproveTarget(null);
      notify(formatRbacError(err, 'Failed to approve role request.'), 'error');
      loadAdminRequests();
    } finally {
      setApproving(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem', borderBottom: '1px solid #e2e8f0', paddingBottom: '14px' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.25rem', fontWeight: 700, color: '#0f172a' }}>
            Access Control &amp; Role Management
          </h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.875rem', color: '#64748b' }}>
            Create roles for companies or branches, browse the read-only permission list, and manage Company Admin policies.
          </p>
        </div>
        <div className="subnav-mobile-select" style={{ width: '100%' }}>
          <select
            aria-label="Master Admin RBAC sections"
            value={subTab}
            onChange={(e) => setSubTab(e.target.value)}
            style={{
              width: '100%',
              padding: '0.6rem 0.85rem',
              borderRadius: '10px',
              border: '1.5px solid #cbd5e1',
              backgroundColor: '#ffffff',
              color: '#0f172a',
              fontSize: '0.875rem',
              fontWeight: 600,
              boxSizing: 'border-box',
            }}
          >
            {[
              { id: 'create_role', label: 'Role Creator' },
              { id: 'catalogue', label: `Permissions List (${catalogue.filter((c) => !c.platform_prohibited).length})` },
              { id: 'policy', label: 'Company Admin Policies' },
              { id: 'approvals', label: 'Platform Request Approval' },
            ].map((t) => (
              <option key={t.id} value={t.id}>{t.label}</option>
            ))}
          </select>
        </div>
        <div className="subnav-desktop-tabs" style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }} role="tablist" aria-label="Master Admin RBAC sections">
          {[
            { id: 'create_role', label: 'Role Creator' },
            { id: 'catalogue', label: `Permissions List (${catalogue.filter((c) => !c.platform_prohibited).length})` },
            { id: 'policy', label: 'Company Admin Policies' },
            { id: 'approvals', label: 'Platform Request Approval' },
          ].map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={subTab === t.id}
              onClick={() => setSubTab(t.id)}
              style={{
                padding: '0.45rem 0.9rem',
                borderRadius: '8px',
                border: subTab === t.id ? '1px solid #dc2626' : '1px solid #cbd5e1',
                backgroundColor: subTab === t.id ? '#fef2f2' : '#ffffff',
                color: subTab === t.id ? '#b91c1c' : '#334155',
                fontWeight: 600,
                fontSize: '0.8125rem',
                cursor: 'pointer',
              }}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      {feedback && (
        <div
          role="status"
          style={{
            padding: '0.75rem 1rem',
            borderRadius: '8px',
            border: `1px solid ${feedback.type === 'error' ? '#fecaca' : '#bbf7d0'}`,
            backgroundColor: feedback.type === 'error' ? '#fef2f2' : '#f0fdf4',
            color: feedback.type === 'error' ? '#991b1b' : '#166534',
            fontSize: '0.875rem',
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
          }}
        >
          <span>{feedback.msg}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            style={{ background: 'none', border: 'none', cursor: 'pointer', fontWeight: 700, color: 'inherit' }}
            aria-label="Dismiss notification"
          >
            ×
          </button>
        </div>
      )}

      {catalogueLoading ? (
        <div className="card" style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>
          Loading code-owned permission catalogue...
        </div>
      ) : catalogueError ? (
        <div className="card" style={{ padding: '1.5rem', borderColor: '#fecaca', backgroundColor: '#fef2f2', color: '#991b1b' }}>
          <div style={{ fontWeight: 600, marginBottom: '0.5rem' }}>{catalogueError}</div>
          <button type="button" className="btn btn-secondary" onClick={loadInitialData}>
            Retry
          </button>
        </div>
      ) : subTab === 'create_role' ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
          <form
            onSubmit={handleCreatePlatformRole}
            style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)', display: 'flex', flexDirection: 'column', gap: '1rem' }}
          >
            <div>
              <h3 style={{ margin: 0, fontSize: '1rem', fontWeight: 700, color: '#0f172a' }}>Create Custom Role</h3>
              <p style={{ margin: '0.2rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
                Choose whether this role applies to all companies, a specific company, all branches, or a single branch.
              </p>
            </div>

            {/* Target Scope Selector */}
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(145px, 1fr))', gap: '0.5rem' }}>
              {[
                { id: 'all_companies', title: 'All Companies', desc: 'Company-wide across all companies' },
                { id: 'specific_company', title: 'Specific Company', desc: 'Company-wide for one company' },
                { id: 'all_branches', title: 'All Branches', desc: 'Branch-scoped for all branches' },
                { id: 'specific_branch', title: 'Specific Branch', desc: 'Branch-scoped for one branch' },
              ].map((opt) => {
                const active = roleTarget === opt.id;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    onClick={() => {
                      setRoleTarget(opt.id);
                      if (opt.id === 'all_branches' || opt.id === 'specific_branch') {
                        setRoleSelectedPerms((prev) =>
                          prev.filter((code) => {
                            const m = catalogue.find((c) => c.code === code);
                            return m && !m.company_only;
                          })
                        );
                      }
                    }}
                    style={{
                      textAlign: 'left',
                      padding: '0.55rem 0.65rem',
                      borderRadius: '8px',
                      border: active ? '2px solid #dc2626' : '1px solid #cbd5e1',
                      backgroundColor: active ? '#fef2f2' : '#ffffff',
                      cursor: 'pointer',
                    }}
                  >
                    <div style={{ fontWeight: 700, fontSize: '12.5px', color: active ? '#b91c1c' : '#0f172a' }}>{opt.title}</div>
                    <div style={{ fontSize: '11px', color: '#64748b', marginTop: '2px', lineHeight: 1.3 }}>{opt.desc}</div>
                  </button>
                );
              })}
            </div>

            {roleTarget === 'all_branches' && (
              <div style={{ display: 'flex', gap: '1rem', alignItems: 'center', flexWrap: 'wrap', padding: '0.6rem 0.85rem', borderRadius: '8px', backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', fontSize: '12.5px' }}>
                <span style={{ fontWeight: 600, color: '#334155' }}>Apply to:</span>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', cursor: 'pointer' }}>
                  <input type="radio" name="allBranchesScope" checked={!allBranchesTargetAllCompanies} onChange={() => setAllBranchesTargetAllCompanies(false)} />
                  All branches in selected company
                </label>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', cursor: 'pointer' }}>
                  <input type="radio" name="allBranchesScope" checked={allBranchesTargetAllCompanies} onChange={() => setAllBranchesTargetAllCompanies(true)} />
                  All branches across all active companies
                </label>
              </div>
            )}

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: '0.75rem' }}>
              {!roleAppliesToAllCompanies && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                  Target Company *
                  <select
                    value={roleCompanyId}
                    onChange={(e) => setRoleCompanyId(e.target.value)}
                    style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff' }}
                  >
                    {companies.map((c) => (
                      <option key={c.id} value={c.id}>{c.name} ({c.code})</option>
                    ))}
                  </select>
                </label>
              )}

              {roleTarget === 'specific_branch' && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                  Target Branch *
                  <select
                    value={roleBranchId}
                    onChange={(e) => setRoleBranchId(e.target.value)}
                    style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff' }}
                  >
                    {companyRolesData.branches.length === 0 ? (
                      <option value="">No branches found</option>
                    ) : (
                      companyRolesData.branches.map((b) => (
                        <option key={b.id} value={b.id}>{b.name} ({b.code})</option>
                      ))
                    )}
                  </select>
                </label>
              )}

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                Role Name *
                <input
                  type="text"
                  required
                  placeholder="e.g. Branch Auditor"
                  value={roleName}
                  onChange={(e) => handleRoleNameChange(e.target.value)}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '8px' }}
                />
              </label>

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                Role Code *
                <input
                  type="text"
                  required
                  placeholder="e.g. BRANCH_AUDITOR"
                  value={roleCode}
                  onChange={(e) => { setRoleCodeDirty(true); setRoleCode(e.target.value.toUpperCase().replace(/[^A-Z0-9_]/g, '')); }}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '8px', fontFamily: 'ui-monospace, monospace' }}
                />
              </label>
            </div>

            <div style={{ display: 'flex', gap: '1rem', flexWrap: 'wrap', alignItems: 'center' }}>
              <input
                type="text"
                placeholder="Optional description..."
                value={roleDescription}
                onChange={(e) => setRoleDescription(e.target.value)}
                style={{ flex: '1 1 200px', minWidth: 0, width: '100%', padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '8px', fontSize: '13px', boxSizing: 'border-box' }}
              />
              {roleScopeType === 'branch' && (
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.4rem', fontSize: '12.5px', fontWeight: 600, color: '#334155', cursor: 'pointer' }}>
                  <input type="checkbox" checked={requiresSingleBranch} onChange={(e) => setRequiresSingleBranch(e.target.checked)} />
                  Restrict users to a single branch
                </label>
              )}
            </div>

            {/* Permission Checkboxes */}
            <div style={{ border: '1px solid #e2e8f0', borderRadius: '10px', padding: '0.75rem', backgroundColor: '#f8fafc', minWidth: 0, overflow: 'hidden' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap', marginBottom: '0.75rem' }}>
                <div style={{ fontWeight: 700, fontSize: '13px', color: '#0f172a' }}>
                  Select Permissions ({roleSelectedPerms.length} selected)
                </div>
                <input
                  type="search"
                  placeholder="Filter permissions..."
                  value={rolePermSearch}
                  onChange={(e) => setRolePermSearch(e.target.value)}
                  style={{ padding: '0.35rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px', fontSize: '12.5px', flex: '1 1 180px', minWidth: 0, maxWidth: '260px', width: '100%', boxSizing: 'border-box' }}
                />
              </div>
              <div style={{ maxHeight: '380px', overflowY: 'auto', overflowX: 'hidden', paddingRight: '2px' }}>
                {creatorPermissionsGrouped.map(({ category, perms }) => (
                  <div key={category} style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '8px', marginBottom: '0.65rem', overflow: 'hidden' }}>
                    <div style={{ padding: '0.4rem 0.75rem', backgroundColor: '#f1f5f9', fontWeight: 700, fontSize: '12px', color: '#334155' }}>
                      {category}
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(220px, 100%), 1fr))', gap: '0.25rem', padding: '0.5rem 0.75rem' }}>
                      {perms.map((p) => {
                        const checked = roleSelectedPerms.includes(p.code);
                        return (
                          <label key={p.code} style={{ display: 'flex', alignItems: 'flex-start', gap: '0.45rem', fontSize: '12.5px', cursor: 'pointer', padding: '0.25rem 0', minWidth: 0 }}>
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={(e) => {
                                setRoleSelectedPerms((prev) =>
                                  e.target.checked ? [...prev, p.code] : prev.filter((x) => x !== p.code)
                                );
                              }}
                              style={{ marginTop: '2px', flexShrink: 0 }}
                            />
                            <span style={{ color: '#0f172a', overflowWrap: 'anywhere' }}>{p.description || p.code}</span>
                          </label>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
              <button type="submit" className="btn btn-primary" disabled={creatingRole}>
                {creatingRole ? 'Creating Role...' : 'Create Role'}
              </button>
            </div>
          </form>

          {/* Existing Roles in Selected Company */}
          {!roleAppliesToAllCompanies && roleCompanyId && (
            <div style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.15rem 1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)' }}>
              <div style={{ fontWeight: 700, fontSize: '14px', color: '#0f172a', marginBottom: '0.75rem' }}>
                Existing Roles in Selected Company ({companyRolesData.roles.length})
              </div>
              {loadingCompanyRoles ? (
                <div style={{ fontSize: '13px', color: '#64748b' }}>Loading roles...</div>
              ) : (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(220px, 100%), 1fr))', gap: '0.65rem' }}>
                  {companyRolesData.roles.map((r) => (
                    <div key={r.id} style={{ border: '1px solid #e2e8f0', borderRadius: '8px', padding: '0.65rem 0.8rem', backgroundColor: '#f8fafc' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem' }}>
                        <span style={{ fontWeight: 700, fontSize: '13px', color: '#0f172a' }}>{r.name}</span>
                        <span style={{ fontSize: '10.5px', fontWeight: 700, padding: '1px 7px', borderRadius: '999px', backgroundColor: r.scope_type === 'company' ? '#fee2e2' : '#dbeafe', color: r.scope_type === 'company' ? '#991b1b' : '#1e40af' }}>
                          {r.owner_branch_name ? r.owner_branch_name : (r.scope_type === 'company' ? 'Company-Wide' : 'All Branches')}
                        </span>
                      </div>
                      <div style={{ fontSize: '11.5px', color: '#64748b', marginTop: '3px' }}>
                        {r.permissions?.length || 0} permission(s) &middot; {r.owner_type === 'system' ? 'System' : 'Custom'}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      ) : subTab === 'catalogue' ? (
        <div style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '1rem', marginBottom: '1rem', flexWrap: 'wrap' }}>
            <div>
              <h3 style={{ margin: 0, fontSize: '1rem', fontWeight: 700 }}>Company &amp; Branch Permissions (Read-Only)</h3>
              <p style={{ margin: '0.2rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
                Non-editable reference list of all permissions available for Company-Wide and Branch-Scoped roles.
              </p>
            </div>
            <input
              type="search"
              value={permSearch}
              onChange={(e) => setPermSearch(e.target.value)}
              placeholder="Search permissions or descriptions..."
              aria-label="Search permission catalogue"
              style={{ padding: '0.45rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '6px', minWidth: '260px' }}
            />
          </div>

          {readOnlyTenantCatalogue.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No permissions match your search.</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
              {readOnlyTenantCatalogue.map(({ category, perms }) => (
                <div key={category} style={{ border: '1px solid #e2e8f0', borderRadius: '8px', overflow: 'hidden' }}>
                  <div style={{ padding: '0.5rem 0.9rem', backgroundColor: '#f8fafc', fontWeight: 700, fontSize: '0.8125rem', color: '#334155', borderBottom: '1px solid #e2e8f0' }}>
                    {category} ({perms.length})
                  </div>
                  <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
                    <table style={{ width: '100%', minWidth: '460px', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Permission</th>
                          <th style={{ padding: '0.5rem 0.75rem', width: '180px' }}>Available Scope</th>
                        </tr>
                      </thead>
                      <tbody>
                        {perms.map((p) => (
                          <tr key={p.code} style={{ borderBottom: '1px solid #f1f5f9' }}>
                            <td style={{ padding: '0.55rem 0.75rem', color: '#0f172a', fontWeight: 500 }}>{p.description}</td>
                            <td style={{ padding: '0.55rem 0.75rem' }}>
                              {p.company_only ? (
                                <span style={{ padding: '2px 8px', borderRadius: '999px', backgroundColor: '#e0f2fe', color: '#075985', fontSize: '0.72rem', fontWeight: 600 }}>
                                  Company-Wide Only
                                </span>
                              ) : (
                                <span style={{ padding: '2px 8px', borderRadius: '999px', backgroundColor: '#f1f5f9', color: '#334155', fontSize: '0.72rem', fontWeight: 600 }}>
                                  Company &amp; Branch
                                </span>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : subTab === 'approvals' ? (
        <div className="card" style={{ padding: '1.25rem', display: 'flex', flexDirection: 'column', gap: '1rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '0.75rem' }}>
            <div>
              <h3 style={{ margin: 0, fontSize: '1rem', fontWeight: 700 }}>Platform Role Request Queue (GLOBAL_ADMIN Grants)</h3>
              <p style={{ margin: '0.25rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
                Review escalated <code>grant_global_admin</code> requests when no independent Company Admin approver is available.
              </p>
            </div>
            <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
              <select
                value={adminReqCompanyFilter}
                onChange={(e) => { setAdminReqCompanyFilter(e.target.value); setAdminReqPage(1); }}
                aria-label="Filter requests by company"
                style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
              >
                <option value="">All Companies</option>
                {companies.map((c) => (
                  <option key={c.id} value={c.id}>{c.name} ({c.code})</option>
                ))}
              </select>
              <select
                value={adminReqStatusFilter}
                onChange={(e) => { setAdminReqStatusFilter(e.target.value); setAdminReqPage(1); }}
                aria-label="Filter requests by status"
                style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
              >
                <option value="pending_review">Pending Review</option>
                <option value="approved">Approved</option>
                <option value="rejected">Rejected</option>
                <option value="withdrawn">Withdrawn</option>
                <option value="">All Statuses</option>
              </select>
              <button type="button" className="btn btn-secondary" onClick={loadAdminRequests}>
                Refresh
              </button>
            </div>
          </div>

          {adminReqLoading ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>Loading escalated role requests...</div>
          ) : adminReqError ? (
            <div style={{ padding: '1rem', color: '#991b1b' }}>
              {adminReqError} <button type="button" className="btn btn-secondary" onClick={loadAdminRequests}>Retry</button>
            </div>
          ) : adminRequests.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No escalated role requests found.</div>
          ) : (
            <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
              <table style={{ width: '100%', minWidth: '640px', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                <thead>
                  <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                    <th style={{ padding: '0.5rem 0.75rem' }}>Request</th>
                    <th style={{ padding: '0.5rem 0.75rem' }}>Company</th>
                    <th style={{ padding: '0.5rem 0.75rem' }}>Target User</th>
                    <th style={{ padding: '0.5rem 0.75rem' }}>Reason</th>
                    <th style={{ padding: '0.5rem 0.75rem' }}>Status</th>
                    <th style={{ padding: '0.5rem 0.75rem', textAlign: 'right' }}>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {adminRequests.map((req) => {
                    const badge = REQUEST_STATUS_BADGE[req.status] || REQUEST_STATUS_BADGE.pending_review;
                    return (
                      <tr key={req.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                        <td style={{ padding: '0.55rem 0.75rem', fontWeight: 700 }}>
                          #{req.id} · {req.request_type}
                        </td>
                        <td style={{ padding: '0.55rem 0.75rem' }}>
                          {req.company_name || `Company #${req.company_id}`} {req.company_code ? `(${req.company_code})` : ''}
                        </td>
                        <td style={{ padding: '0.55rem 0.75rem' }}>
                          {req.target_user_id ? `User #${req.target_user_id}` : '—'}
                        </td>
                        <td style={{ padding: '0.55rem 0.75rem' }}>
                          <div>{req.reason}</div>
                          {req.decision_reason && <div style={{ fontSize: '0.75rem', color: '#64748b' }}>Decision: {req.decision_reason}</div>}
                        </td>
                        <td style={{ padding: '0.55rem 0.75rem' }}>
                          <span style={{ padding: '2px 8px', borderRadius: '999px', backgroundColor: badge.bg, color: badge.color, fontSize: '0.72rem', fontWeight: 600 }}>
                            {badge.label}
                          </span>
                        </td>
                        <td style={{ padding: '0.55rem 0.75rem', textAlign: 'right' }}>
                          {req.status === 'pending_review' && (
                            <button
                              type="button"
                              className="btn btn-primary"
                              onClick={() => { setApproveTarget(req); setApprovalReason(''); }}
                            >
                              Approve
                            </button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {adminReqTotal > 25 && (
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem', alignItems: 'center' }}>
              <button type="button" className="btn btn-secondary" disabled={adminReqPage <= 1} onClick={() => setAdminReqPage((p) => p - 1)}>Previous</button>
              <span style={{ fontSize: '0.8rem', color: '#64748b' }}>Page {adminReqPage}</span>
              <button type="button" className="btn btn-secondary" disabled={adminReqPage * 25 >= adminReqTotal} onClick={() => setAdminReqPage((p) => p + 1)}>Next</button>
            </div>
          )}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
          {/* Company Selector & Policy Summary */}
          <div style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.15rem 1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)', display: 'flex', flexWrap: 'wrap', gap: '1rem', alignItems: 'flex-end', justifyContent: 'space-between' }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', alignItems: 'flex-end' }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                Filter Companies
                <input
                  type="search"
                  value={companySearch}
                  onChange={(e) => setCompanySearch(e.target.value)}
                  placeholder="Search name or code..."
                  style={{ padding: '0.5rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', width: '210px' }}
                />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                Select Company
                <select
                  value={selectedCompanyId}
                  onChange={(e) => setSelectedCompanyId(e.target.value)}
                  aria-label="Select Company"
                  style={{ padding: '0.5rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', minWidth: '250px' }}
                >
                  <option value="">-- Choose a company --</option>
                  {filteredCompanies.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name} ({c.code}) — {c.status}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="btn btn-secondary"
                style={{ padding: '0.5rem 0.9rem', borderRadius: '8px', fontSize: '13px' }}
                disabled={!selectedCompanyId || policyLoading}
                onClick={() => loadCompanyPolicy(selectedCompanyId)}
              >
                Refresh Policy
              </button>
            </div>

            {policyData && (
              <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', fontSize: '12px' }}>
                <span style={{ padding: '4px 10px', borderRadius: '999px', backgroundColor: '#f1f5f9', color: '#334155', fontWeight: 700 }}>
                  Policy v{policyData.admin_policy_version}
                </span>
                <span style={{ padding: '4px 10px', borderRadius: '999px', backgroundColor: '#dcfce7', color: '#166534', fontWeight: 600 }}>
                  Exercisable: {policySummary.exercisable}
                </span>
                <span style={{ padding: '4px 10px', borderRadius: '999px', backgroundColor: '#dbeafe', color: '#1e40af', fontWeight: 600 }}>
                  Delegatable: {policySummary.delegatable}
                </span>
                <span style={{ padding: '4px 10px', borderRadius: '999px', backgroundColor: '#fef3c7', color: '#92400e', fontWeight: 600 }}>
                  Company-Scope: {policySummary.companyScope}
                </span>
                {selectedCompany && (
                  <span style={{ padding: '4px 10px', borderRadius: '999px', backgroundColor: selectedCompany.status === 'active' ? '#ecfdf5' : '#fef2f2', color: selectedCompany.status === 'active' ? '#047857' : '#b91c1c', fontWeight: 600 }}>
                    Status: {(selectedCompany.status || '').replace(/^\w/, (c) => c.toUpperCase())}
                  </span>
                )}
              </div>
            )}
          </div>

          {policyError && (
            <div className="card" style={{ padding: '1rem 1.25rem', borderColor: '#fecaca', backgroundColor: '#fef2f2', color: '#991b1b', display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '1rem', flexWrap: 'wrap' }}>
              <span>{policyError}</span>
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => loadCompanyPolicy(selectedCompanyId)}
              >
                {policyConflict ? 'Reload Latest Policy' : 'Retry'}
              </button>
            </div>
          )}

          {!selectedCompanyId ? (
            <div className="card" style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>
              Select a company to inspect and configure its Company Admin permission policy.
            </div>
          ) : policyLoading ? (
            <div className="card" style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>
              Loading Company Admin policy...
            </div>
          ) : policyData ? (
            <div style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)', display: 'flex', flexDirection: 'column', gap: '1rem' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', paddingBottom: '0.75rem', borderBottom: '1px solid #f1f5f9' }}>
                <input
                  type="search"
                  value={permSearch}
                  onChange={(e) => setPermSearch(e.target.value)}
                  placeholder="Filter permissions by description, category, or code..."
                  aria-label="Filter policy permissions"
                  style={{ padding: '0.5rem 0.85rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', flex: '1 1 200px', minWidth: 0, maxWidth: '380px', boxSizing: 'border-box' }}
                />
                <div style={{ display: 'flex', gap: '0.65rem', alignItems: 'center', flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                  <button
                    type="button"
                    className="btn btn-primary"
                    style={{ padding: '0.5rem 1rem', borderRadius: '8px', fontSize: '13px', fontWeight: 600 }}
                    disabled={policyChanges.length === 0 || saving}
                    onClick={() => { setReason(''); setConfirmSaveOpen(true); }}
                  >
                    {saving ? 'Saving...' : `Save Changes (${policyChanges.length})`}
                  </button>
                </div>
              </div>

              {groupedCatalogue.map(({ category, perms }) => (
                <div key={category} style={{ border: '1px solid #e2e8f0', borderRadius: '8px', overflow: 'hidden' }}>
                  <div style={{ padding: '0.5rem 0.9rem', backgroundColor: '#f8fafc', fontWeight: 700, fontSize: '0.8125rem', color: '#334155', borderBottom: '1px solid #e2e8f0' }}>
                    {category}
                  </div>
                  <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
                    <table style={{ width: '100%', minWidth: '680px', borderCollapse: 'collapse', fontSize: '0.8125rem', tableLayout: 'fixed' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Permission</th>
                          <th style={{ padding: '0.5rem 0.4rem', textAlign: 'center', width: '125px', fontSize: '12px' }}>Company Admin Can Use</th>
                          <th style={{ padding: '0.5rem 0.4rem', textAlign: 'center', width: '135px', fontSize: '12px' }}>Can Assign to Other Roles</th>
                          <th style={{ padding: '0.5rem 1.5rem 0.5rem 0.75rem', width: '195px', fontSize: '12px' }}>Reach for Other Roles</th>
                        </tr>
                      </thead>
                      <tbody>
                        {perms.map((meta) => {
                          const entry = draftMap[meta.code] || {
                            permission_code: meta.code,
                            can_exercise: false,
                            can_delegate: false,
                            max_delegatable_scope: 'branch',
                          };
                          const prohibited = Boolean(meta.platform_prohibited);
                          return (
                            <tr
                              key={meta.code}
                              style={{
                                borderBottom: '1px solid #f1f5f9',
                                backgroundColor: prohibited ? '#fafafa' : '#ffffff',
                              }}
                            >
                              <td style={{ padding: '0.65rem 0.85rem' }}>
                                <div style={{ fontWeight: 600, fontSize: '13px', color: prohibited ? '#94a3b8' : '#0f172a' }}>
                                  {meta.description || meta.code}
                                </div>
                                <div style={{ fontFamily: 'ui-monospace, monospace', fontSize: '11px', color: '#64748b', marginTop: '2px' }}>{meta.code}</div>
                                {prohibited && (
                                  <span style={{ display: 'inline-block', marginTop: '3px', padding: '1px 6px', borderRadius: '999px', backgroundColor: '#fee2e2', color: '#991b1b', fontSize: '10.5px', fontWeight: 600 }}>
                                    Platform Prohibited — Locked
                                  </span>
                                )}
                              </td>
                              <td style={{ padding: '0.55rem 0.75rem', textAlign: 'center' }}>
                                <input
                                  type="checkbox"
                                  aria-label={`Can exercise ${meta.code}`}
                                  checked={prohibited ? false : Boolean(entry.can_exercise)}
                                  disabled={prohibited}
                                  onChange={(e) => updateDraftField(meta.code, 'can_exercise', e.target.checked)}
                                />
                              </td>
                              <td style={{ padding: '0.55rem 0.75rem', textAlign: 'center' }}>
                                <input
                                  type="checkbox"
                                  aria-label={`Can delegate ${meta.code}`}
                                  checked={prohibited ? false : Boolean(entry.can_delegate)}
                                  disabled={prohibited}
                                  onChange={(e) => updateDraftField(meta.code, 'can_delegate', e.target.checked)}
                                />
                              </td>
                              <td style={{ padding: '0.55rem 1.5rem 0.55rem 0.6rem' }}>
                                {prohibited || !entry.can_delegate ? (
                                  <span style={{ color: '#94a3b8', fontSize: '12px' }}>—</span>
                                ) : (
                                  <select
                                    aria-label={`Reach for other roles for ${meta.code}`}
                                    value={entry.max_delegatable_scope || 'branch'}
                                    onChange={(e) => updateDraftField(meta.code, 'max_delegatable_scope', e.target.value)}
                                    style={{ width: '100%', maxWidth: '100%', boxSizing: 'border-box', padding: '0.3rem 0.4rem', border: '1px solid #cbd5e1', borderRadius: '6px', fontSize: '12px', backgroundColor: '#ffffff' }}
                                  >
                                    <option value="branch">Branch Only</option>
                                    <option value="company">All Branches (Company)</option>
                                  </select>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              ))}
            </div>
          ) : null}
        </div>
      )}

      <ConfirmModal
        isOpen={confirmSaveOpen}
        title="Confirm Company Admin Policy Update"
        message={`Apply ${policyChanges.length} permission policy change(s) to ${selectedCompany?.name || 'this company'} (expected version v${policyData?.admin_policy_version})?`}
        details={
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
            <div style={{ maxHeight: '210px', overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: '0.5rem', paddingRight: '2px' }}>
              {policyChanges.map((ch) => {
                const meta = catalogue.find((c) => c.code === ch.permission_code);
                const diffs = [];
                if (Boolean(ch.before.can_exercise) !== Boolean(ch.after.can_exercise)) {
                  diffs.push({
                    label: 'Company Admin Can Use',
                    from: ch.before.can_exercise ? 'Allowed' : 'Disabled',
                    to: ch.after.can_exercise ? 'Allowed' : 'Disabled',
                    enabled: Boolean(ch.after.can_exercise),
                  });
                }
                if (Boolean(ch.before.can_delegate) !== Boolean(ch.after.can_delegate)) {
                  diffs.push({
                    label: 'Can Assign to Other Roles',
                    from: ch.before.can_delegate ? 'Allowed' : 'Disabled',
                    to: ch.after.can_delegate ? 'Allowed' : 'Disabled',
                    enabled: Boolean(ch.after.can_delegate),
                  });
                }
                if (ch.before.max_delegatable_scope !== ch.after.max_delegatable_scope) {
                  const fmt = (s) => (s === 'company' ? 'All Branches (Company-Wide)' : 'Assigned Branch Only');
                  diffs.push({
                    label: 'Reach for Other Roles',
                    from: fmt(ch.before.max_delegatable_scope),
                    to: fmt(ch.after.max_delegatable_scope),
                    enabled: ch.after.max_delegatable_scope === 'company',
                  });
                }
                return (
                  <div
                    key={ch.permission_code}
                    style={{
                      padding: '0.55rem 0.7rem',
                      borderRadius: '8px',
                      backgroundColor: '#ffffff',
                      border: '1px solid #e2e8f0',
                      fontSize: '12px',
                    }}
                  >
                    <div style={{ fontWeight: 600, color: '#0f172a', marginBottom: '4px' }}>
                      {meta?.description || ch.permission_code}
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                      {diffs.map((d) => (
                        <span
                          key={d.label}
                          style={{
                            padding: '2px 7px',
                            borderRadius: '6px',
                            fontSize: '11px',
                            fontWeight: 600,
                            backgroundColor: d.enabled ? '#ecfdf5' : '#fef2f2',
                            color: d.enabled ? '#047857' : '#b91c1c',
                            border: `1px solid ${d.enabled ? '#a7f3d0' : '#fecaca'}`,
                          }}
                        >
                          {d.label}: {d.from} → {d.to}
                        </span>
                      ))}
                    </div>
                  </div>
                );
              })}
            </div>
            <label style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', fontSize: '0.8rem', fontWeight: 600, color: '#334155' }}>
              Reason for Policy Change * (min 3 characters)
              <input
                type="text"
                required
                autoFocus
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder="Explain why these policy changes are being made..."
                aria-label="Reason for policy change"
                style={{ padding: '0.5rem 0.7rem', border: '1px solid #cbd5e1', borderRadius: '6px', fontSize: '13px' }}
              />
            </label>
          </div>
        }
        confirmText={saving ? 'Saving...' : 'Confirm Update'}
        variant="warning"
        loading={saving}
        disabled={reason.trim().length < 3}
        onConfirm={handleSavePolicy}
        onCancel={() => setConfirmSaveOpen(false)}
      />

      <ConfirmModal
        isOpen={Boolean(approveTarget)}
        title="Confirm Master Admin Role Request Approval"
        message={`Approve role change request #${approveTarget?.id || ''} (${approveTarget?.request_type || ''}) for ${approveTarget?.company_name || `company #${approveTarget?.company_id || ''}`}?`}
        details={
          <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
            Decision Reason * (min 3 characters)
            <input
              type="text"
              value={approvalReason}
              onChange={(e) => setApprovalReason(e.target.value)}
              placeholder="Document governance verification for granting GLOBAL_ADMIN..."
              style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
            />
          </label>
        }
        confirmText={approving ? 'Approving...' : 'Approve Request'}
        variant="primary"
        loading={approving || approvalReason.trim().length < 3}
        onConfirm={handleMasterApproveRequest}
        onCancel={() => setApproveTarget(null)}
      />
    </div>
  );
}
