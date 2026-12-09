import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import ConfirmModal from './ConfirmModal';
import {
  ASSIGNMENT_STATUS_BADGE,
  REQUEST_STATUS_BADGE,
  formatRbacError,
  getPermissionUnavailabilityReason,
  groupPermissionsByCategory,
  isPermissionSelectableForScope,
} from '../utils/rbacHelpers';

export default function CompanyRbacView({ section = 'roles', branchesList = [], onToast = null }) {
  const { user } = useAuth();
  const [feedback, setFeedback] = useState(null);

  const notify = useCallback((msg, type = 'success') => {
    setFeedback({ msg, type });
    onToast?.(msg, type);
  }, [onToast]);

  const branchNameById = useMemo(() => {
    const m = {};
    for (const b of branchesList || []) m[b.id] = b.name || `Branch #${b.id}`;
    return m;
  }, [branchesList]);

  // ── Shared Permissions & Delegation Policy ────────────────────────────────
  const [permPolicy, setPermPolicy] = useState(null);
  const [permError, setPermError] = useState('');

  const loadPermissions = useCallback(async () => {
    try {
      const res = await api.getCompanyRbacPermissions();
      setPermPolicy(res);
      setPermError('');
    } catch (err) {
      setPermError(formatRbacError(err, 'Failed to load permission catalogue and delegation policy.'));
    }
  }, []);

  useEffect(() => {
    loadPermissions();
  }, [loadPermissions]);

  // ── 1. ROLES STATE ────────────────────────────────────────────────────────
  const [roles, setRoles] = useState([]);
  const [rolesTotal, setRolesTotal] = useState(0);
  const [rolesPage, setRolesPage] = useState(1);
  const [includeRetired, setIncludeRetired] = useState(false);
  const [roleSearch, setRoleSearch] = useState('');
  const [rolesLoading, setRolesLoading] = useState(false);
  const [rolesError, setRolesError] = useState('');

  const [selectedRoleDetail, setSelectedRoleDetail] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);

  // Create / Edit Role Modal
  const [roleModalMode, setRoleModalMode] = useState(null); // 'create' | 'edit' | null
  const [editingRole, setEditingRole] = useState(null);
  const [roleForm, setRoleForm] = useState({
    code: '',
    name: '',
    description: '',
    scope_type: 'branch',
    requires_single_branch: false,
    permissions: [],
    reason: '',
  });
  const [rolePermSearch, setRolePermSearch] = useState('');
  const [roleSaving, setRoleSaving] = useState(false);

  // Retire Role Modal
  const [retireTarget, setRetireTarget] = useState(null);
  const [retireReason, setRetireReason] = useState('');
  const [retiring, setRetiring] = useState(false);

  const loadRoles = useCallback(async () => {
    setRolesLoading(true);
    setRolesError('');
    try {
      const res = await api.listCompanyRbacRoles({ includeRetired, page: rolesPage, pageSize: 25 });
      setRoles(res?.items || []);
      setRolesTotal(res?.total || 0);
    } catch (err) {
      setRolesError(formatRbacError(err, 'Failed to load company roles.'));
    } finally {
      setRolesLoading(false);
    }
  }, [includeRetired, rolesPage]);

  useEffect(() => {
    if (section === 'roles' || section === 'assignments') {
      loadRoles();
    }
  }, [section, loadRoles]);

  const openRoleDetail = async (roleId) => {
    setDetailLoading(true);
    try {
      const res = await api.getCompanyRbacRoleDetail(roleId);
      setSelectedRoleDetail(res);
    } catch (err) {
      notify(formatRbacError(err, 'Failed to load role details.'), 'error');
    } finally {
      setDetailLoading(false);
    }
  };

  const openCreateRoleModal = () => {
    setEditingRole(null);
    setRoleForm({
      code: '',
      name: '',
      description: '',
      scope_type: 'branch',
      requires_single_branch: false,
      permissions: [],
      reason: '',
    });
    setRolePermSearch('');
    setRoleModalMode('create');
  };

  const openEditRoleModal = (role) => {
    setEditingRole(role);
    setRoleForm({
      code: role.code,
      name: role.name,
      description: role.description || '',
      scope_type: role.scope_type,
      requires_single_branch: Boolean(role.requires_single_branch),
      permissions: Array.isArray(role.permissions) ? [...role.permissions] : [],
      reason: '',
    });
    setRolePermSearch('');
    setRoleModalMode('edit');
  };

  const toggleRolePermission = (code, item) => {
    if (!isPermissionSelectableForScope(item, roleForm.scope_type)) return;
    setRoleForm((prev) => {
      const exists = prev.permissions.includes(code);
      return {
        ...prev,
        permissions: exists ? prev.permissions.filter((p) => p !== code) : [...prev.permissions, code],
      };
    });
  };

  const handleSaveRole = async (e) => {
    e.preventDefault();
    setRoleSaving(true);
    try {
      if (roleModalMode === 'create') {
        const created = await api.createCompanyRbacRole({
          code: roleForm.code.trim().toUpperCase(),
          name: roleForm.name.trim(),
          description: roleForm.description.trim() || null,
          scope_type: roleForm.scope_type,
          requires_single_branch: roleForm.scope_type === 'branch' ? Boolean(roleForm.requires_single_branch) : false,
          permissions: roleForm.permissions,
        });
        setRoleModalMode(null);
        notify(`Created custom role ${created.code} (v${created.version}).`, 'success');
        loadRoles();
      } else if (roleModalMode === 'edit' && editingRole) {
        const updated = await api.updateCompanyRbacRole(editingRole.id, {
          expected_version: editingRole.version,
          name: roleForm.name.trim(),
          description: roleForm.description.trim() || null,
          permissions: roleForm.permissions,
          reason: roleForm.reason.trim(),
        });
        setRoleModalMode(null);
        notify(`Updated role ${updated.code} to v${updated.version}.`, 'success');
        loadRoles();
        if (selectedRoleDetail?.role?.id === updated.id) {
          openRoleDetail(updated.id);
        }
      }
    } catch (err) {
      notify(formatRbacError(err, 'Failed to save role.'), 'error');
      if (err?.status === 409) loadRoles();
    } finally {
      setRoleSaving(false);
    }
  };

  const handleRetireRole = async () => {
    if (!retireTarget) return;
    setRetiring(true);
    try {
      const res = await api.retireCompanyRbacRole(retireTarget.id, {
        expected_version: retireTarget.version,
        reason: retireReason.trim(),
      });
      setRetireTarget(null);
      setRetireReason('');
      notify(`Role ${res.code} retired.`, 'success');
      loadRoles();
      if (selectedRoleDetail?.role?.id === res.id) {
        openRoleDetail(res.id);
      }
    } catch (err) {
      setRetireTarget(null);
      notify(formatRbacError(err, 'Failed to retire role.'), 'error');
      if (err?.status === 409) loadRoles();
    } finally {
      setRetiring(false);
    }
  };

  // ── 2. USER ASSIGNMENTS STATE ─────────────────────────────────────────────
  const [users, setUsers] = useState([]);
  const [usersTotal, setUsersTotal] = useState(0);
  const [usersPage, setUsersPage] = useState(1);
  const [userSearch, setUserSearch] = useState('');
  const [userStatusFilter, setUserStatusFilter] = useState('');
  const [userBranchFilter, setUserBranchFilter] = useState('');
  const [userRoleFilter, setUserRoleFilter] = useState('');
  const [missingOnly, setMissingOnly] = useState(false);
  const [usersLoading, setUsersLoading] = useState(false);
  const [usersError, setUsersError] = useState('');

  const [assignTarget, setAssignTarget] = useState(null);
  const [assignForm, setAssignForm] = useState({
    role_id: '',
    branch_ids: [],
    primary_branch_id: '',
    expires_at: '',
    reason: '',
  });
  const [assigning, setAssigning] = useState(false);

  const [revokeTarget, setRevokeTarget] = useState(null);
  const [revokeReason, setRevokeReason] = useState('');
  const [revoking, setRevoking] = useState(false);

  const loadUsers = useCallback(async () => {
    setUsersLoading(true);
    setUsersError('');
    try {
      const res = await api.listCompanyRbacUsers({
        page: usersPage,
        pageSize: 25,
        search: userSearch,
        status: userStatusFilter,
        branchId: userBranchFilter,
        roleId: userRoleFilter,
        missingAssignmentOnly: missingOnly,
      });
      setUsers(res?.items || []);
      setUsersTotal(res?.total || 0);
    } catch (err) {
      setUsersError(formatRbacError(err, 'Failed to load company user assignments.'));
    } finally {
      setUsersLoading(false);
    }
  }, [usersPage, userSearch, userStatusFilter, userBranchFilter, userRoleFilter, missingOnly]);

  useEffect(() => {
    if (section === 'assignments') {
      loadUsers();
    }
  }, [section, loadUsers]);

  const activeAssignableRoles = useMemo(
    () => roles.filter((r) => r.is_active && r.code !== 'GLOBAL_ADMIN'),
    [roles]
  );

  const selectedAssignRole = useMemo(
    () => roles.find((r) => String(r.id) === String(assignForm.role_id)) || null,
    [roles, assignForm.role_id]
  );

  const openAssignModal = (u) => {
    const initialBranches = Array.isArray(u.branch_ids) && u.branch_ids.length > 0
      ? u.branch_ids
      : (u.primary_branch_id ? [u.primary_branch_id] : (branchesList[0] ? [branchesList[0].id] : []));
    setAssignTarget(u);
    setAssignForm({
      role_id: u.role_id && u.role_code !== 'GLOBAL_ADMIN' ? String(u.role_id) : '',
      branch_ids: initialBranches,
      primary_branch_id: String(u.primary_branch_id || initialBranches[0] || ''),
      expires_at: '',
      reason: '',
    });
  };

  const toggleAssignBranch = (bid) => {
    setAssignForm((prev) => {
      if (selectedAssignRole?.requires_single_branch) {
        return { ...prev, branch_ids: [bid], primary_branch_id: String(bid) };
      }
      const has = prev.branch_ids.includes(bid);
      const next = has ? prev.branch_ids.filter((x) => x !== bid) : [...prev.branch_ids, bid];
      const nextPrimary = next.includes(Number(prev.primary_branch_id))
        ? prev.primary_branch_id
        : String(next[0] || '');
      return { ...prev, branch_ids: next, primary_branch_id: nextPrimary };
    });
  };

  const handleAssignRole = async (e) => {
    e.preventDefault();
    if (!assignTarget || !assignForm.role_id) return;
    setAssigning(true);
    try {
      const payload = {
        role_id: Number(assignForm.role_id),
        branch_ids: assignForm.branch_ids.map(Number),
        primary_branch_id: Number(assignForm.primary_branch_id),
        expires_at: assignForm.expires_at ? new Date(assignForm.expires_at).toISOString() : null,
        reason: assignForm.reason.trim(),
      };
      const res = await api.assignCompanyUserRole(assignTarget.user_id, payload);
      setAssignTarget(null);
      notify(`Assigned role ${res.role} to ${assignTarget.name}.`, 'success');
      loadUsers();
      loadRoles();
    } catch (err) {
      notify(formatRbacError(err, 'Failed to assign user role.'), 'error');
    } finally {
      setAssigning(false);
    }
  };

  const handleRevokeRole = async () => {
    if (!revokeTarget) return;
    setRevoking(true);
    try {
      await api.revokeCompanyUserRole(revokeTarget.user_id, { reason: revokeReason.trim() });
      setRevokeTarget(null);
      setRevokeReason('');
      notify(`Revoked active role for ${revokeTarget.name}.`, 'success');
      loadUsers();
      loadRoles();
    } catch (err) {
      setRevokeTarget(null);
      notify(formatRbacError(err, 'Failed to revoke role.'), 'error');
    } finally {
      setRevoking(false);
    }
  };

  // ── 3. ROLE REQUESTS REVIEW STATE ─────────────────────────────────────────
  const [requests, setRequests] = useState([]);
  const [requestsTotal, setRequestsTotal] = useState(0);
  const [requestsPage, setRequestsPage] = useState(1);
  const [requestStatusFilter, setRequestStatusFilter] = useState('pending_review');
  const [requestsLoading, setRequestsLoading] = useState(false);
  const [requestsError, setRequestsError] = useState('');

  const [decisionModal, setDecisionModal] = useState(null); // { mode: 'approve' | 'reject', req }
  const [decisionReason, setDecisionReason] = useState('');
  const [decisionTotp, setDecisionTotp] = useState('');
  const [deciding, setDeciding] = useState(false);

  const loadRequests = useCallback(async () => {
    setRequestsLoading(true);
    setRequestsError('');
    try {
      const res = await api.listCompanyRoleRequests({
        status: requestStatusFilter,
        page: requestsPage,
        pageSize: 25,
      });
      setRequests(res?.items || []);
      setRequestsTotal(res?.total || 0);
    } catch (err) {
      setRequestsError(formatRbacError(err, 'Failed to load role change requests.'));
    } finally {
      setRequestsLoading(false);
    }
  }, [requestStatusFilter, requestsPage]);

  useEffect(() => {
    if (section === 'requests') {
      loadRequests();
    }
  }, [section, loadRequests]);

  const handleRequestDecision = async () => {
    if (!decisionModal) return;
    setDeciding(true);
    try {
      const { mode, req } = decisionModal;
      const payload = {
        decision_reason: decisionReason.trim(),
        ...(mode === 'approve' && decisionTotp.trim() ? { totp_code: decisionTotp.trim() } : {}),
      };
      if (mode === 'approve') {
        await api.approveCompanyRoleRequest(req.id, payload);
        notify(`Request #${req.id} approved.`, 'success');
      } else {
        await api.rejectCompanyRoleRequest(req.id, payload);
        notify(`Request #${req.id} rejected.`, 'success');
      }
      setDecisionModal(null);
      setDecisionReason('');
      setDecisionTotp('');
      loadRequests();
    } catch (err) {
      setDecisionModal(null);
      notify(formatRbacError(err, 'Failed to process request decision.'), 'error');
      loadRequests();
    } finally {
      setDeciding(false);
    }
  };

  // Filtered roles for display
  const filteredRoles = useMemo(() => {
    const q = roleSearch.trim().toLowerCase();
    if (!q) return roles;
    return roles.filter((r) =>
      `${r.name || ''} ${r.code || ''} ${r.description || ''}`.toLowerCase().includes(q)
    );
  }, [roles, roleSearch]);

  const groupedRolePerms = useMemo(
    () => groupPermissionsByCategory(permPolicy?.items || [], rolePermSearch),
    [permPolicy, rolePermSearch]
  );

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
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

      {permError && (
        <div className="card" style={{ padding: '0.9rem 1.1rem', borderColor: '#fecaca', backgroundColor: '#fef2f2', color: '#991b1b' }}>
          {permError}
        </div>
      )}

      {/* ── SECTION: ROLES ──────────────────────────────────────────────── */}
      {section === 'roles' && (
        <>
          <div className="card" style={{ padding: '1rem 1.25rem', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
            <div>
              <h2 style={{ margin: 0, fontSize: '1.125rem', fontWeight: 700 }}>Company Roles & Permissions</h2>
              <p style={{ margin: '0.2rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
                Manage custom roles within your company delegation policy (Policy v{permPolicy?.admin_policy_version || 1}).
              </p>
            </div>
            <button type="button" className="btn btn-primary" onClick={openCreateRoleModal}>
              + Create Custom Role
            </button>
          </div>

          <div className="card" style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
              <input
                type="search"
                value={roleSearch}
                onChange={(e) => setRoleSearch(e.target.value)}
                placeholder="Search role name, code, or description..."
                aria-label="Search roles"
                style={{ padding: '0.45rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '6px', minWidth: '240px' }}
              />
              <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', fontSize: '0.8125rem', color: '#334155', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={includeRetired}
                  onChange={(e) => { setIncludeRetired(e.target.checked); setRolesPage(1); }}
                />
                Include retired roles
              </label>
            </div>

            {rolesLoading ? (
              <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>Loading roles...</div>
            ) : rolesError ? (
              <div style={{ padding: '1rem', color: '#991b1b' }}>
                {rolesError} <button type="button" className="btn btn-secondary" onClick={loadRoles}>Retry</button>
              </div>
            ) : filteredRoles.length === 0 ? (
              <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No roles found.</div>
            ) : (
              <div style={{ overflowX: 'auto' }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                  <thead>
                    <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                      <th style={{ padding: '0.55rem 0.75rem' }}>Role</th>
                      <th style={{ padding: '0.55rem 0.75rem' }}>Scope / Owner</th>
                      <th style={{ padding: '0.55rem 0.75rem' }}>Status</th>
                      <th style={{ padding: '0.55rem 0.75rem' }}>Version</th>
                      <th style={{ padding: '0.55rem 0.75rem' }}>Active Users</th>
                      <th style={{ padding: '0.55rem 0.75rem', textAlign: 'right' }}>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredRoles.map((r) => {
                      const isSystem = r.owner_type === 'system';
                      return (
                        <tr key={r.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                          <td style={{ padding: '0.6rem 0.75rem' }}>
                            <div style={{ fontWeight: 700, color: '#0f172a' }}>{r.name}</div>
                            <div style={{ fontFamily: 'monospace', fontSize: '0.75rem', color: '#64748b' }}>{r.code}</div>
                            {r.description && <div style={{ fontSize: '0.75rem', color: '#64748b', marginTop: '2px' }}>{r.description}</div>}
                          </td>
                          <td style={{ padding: '0.6rem 0.75rem' }}>
                            <span style={{ padding: '2px 7px', borderRadius: '999px', backgroundColor: '#f1f5f9', fontSize: '0.72rem', fontWeight: 600 }}>
                              {r.scope_type} · {r.owner_type}
                            </span>
                            {r.owner_branch_id && (
                              <div style={{ fontSize: '0.72rem', color: '#64748b', marginTop: '2px' }}>
                                {branchNameById[r.owner_branch_id] || `Branch #${r.owner_branch_id}`}
                              </div>
                            )}
                          </td>
                          <td style={{ padding: '0.6rem 0.75rem' }}>
                            <span style={{
                              padding: '2px 8px',
                              borderRadius: '999px',
                              backgroundColor: r.is_active ? '#dcfce7' : '#f1f5f9',
                              color: r.is_active ? '#166534' : '#475569',
                              fontSize: '0.72rem',
                              fontWeight: 600,
                            }}>
                              {r.is_active ? 'Active' : 'Retired'}
                            </span>
                          </td>
                          <td style={{ padding: '0.6rem 0.75rem', fontWeight: 600 }}>v{r.version}</td>
                          <td style={{ padding: '0.6rem 0.75rem' }}>{r.assigned_user_count}</td>
                          <td style={{ padding: '0.6rem 0.75rem', textAlign: 'right' }}>
                            <div style={{ display: 'inline-flex', gap: '0.4rem' }}>
                              <button type="button" className="btn btn-secondary" onClick={() => openRoleDetail(r.id)}>
                                Details
                              </button>
                              {!isSystem && r.is_active && (
                                <>
                                  <button type="button" className="btn btn-secondary" onClick={() => openEditRoleModal(r)}>
                                    Edit
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn-secondary"
                                    style={{ color: '#b91c1c', borderColor: '#fecaca' }}
                                    onClick={() => { setRetireTarget(r); setRetireReason(''); }}
                                  >
                                    Retire
                                  </button>
                                </>
                              )}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}

            {rolesTotal > 25 && (
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem', alignItems: 'center' }}>
                <button type="button" className="btn btn-secondary" disabled={rolesPage <= 1} onClick={() => setRolesPage((p) => p - 1)}>Previous</button>
                <span style={{ fontSize: '0.8rem', color: '#64748b' }}>Page {rolesPage}</span>
                <button type="button" className="btn btn-secondary" disabled={rolesPage * 25 >= rolesTotal} onClick={() => setRolesPage((p) => p + 1)}>Next</button>
              </div>
            )}
          </div>

          {/* Role Detail & Version History Drawer/Card */}
          {(detailLoading || selectedRoleDetail) && (
            <div className="card" style={{ padding: '1.25rem', borderColor: '#cbd5e1' }}>
              {detailLoading ? (
                <div style={{ color: '#64748b' }}>Loading role details...</div>
              ) : selectedRoleDetail && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <div>
                      <h3 style={{ margin: 0, fontSize: '1rem', fontWeight: 700 }}>
                        {selectedRoleDetail.role.name} (<code>{selectedRoleDetail.role.code}</code>) — v{selectedRoleDetail.role.version}
                      </h3>
                      <p style={{ margin: '0.2rem 0 0', fontSize: '0.8rem', color: '#64748b' }}>
                        Scope: {selectedRoleDetail.role.scope_type} · Owner: {selectedRoleDetail.role.owner_type} · Status: {selectedRoleDetail.role.is_active ? 'Active' : 'Retired'}
                      </p>
                    </div>
                    <button type="button" className="btn btn-secondary" onClick={() => setSelectedRoleDetail(null)}>
                      Close Details
                    </button>
                  </div>

                  <div>
                    <h4 style={{ margin: '0 0 0.4rem', fontSize: '0.85rem', fontWeight: 700 }}>
                      Current Permissions ({selectedRoleDetail.role.permissions?.length || 0})
                    </h4>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.35rem' }}>
                      {(selectedRoleDetail.role.permissions || []).map((p) => (
                        <span key={p} style={{ padding: '2px 8px', borderRadius: '6px', backgroundColor: '#f1f5f9', fontFamily: 'monospace', fontSize: '0.75rem' }}>
                          {p}
                        </span>
                      ))}
                    </div>
                  </div>

                  <div>
                    <h4 style={{ margin: '0 0 0.4rem', fontSize: '0.85rem', fontWeight: 700 }}>
                      Immutable Version History ({selectedRoleDetail.versions?.length || 0})
                    </h4>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
                      {(selectedRoleDetail.versions || []).map((v) => (
                        <div key={v.version} style={{ padding: '0.6rem 0.8rem', border: '1px solid #e2e8f0', borderRadius: '6px', backgroundColor: '#f8fafc', fontSize: '0.8rem' }}>
                          <div style={{ fontWeight: 700 }}>
                            Version v{v.version} — {v.change_reason || 'Snapshot'}
                          </div>
                          <div style={{ fontSize: '0.75rem', color: '#64748b', marginTop: '2px' }}>
                            Permissions ({v.permissions?.length || 0}): {(v.permissions || []).join(', ')}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}
        </>
      )}

      {/* ── SECTION: USER ROLE ASSIGNMENTS ──────────────────────────────── */}
      {section === 'assignments' && (
        <div className="card" style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
          <div>
            <h2 style={{ margin: 0, fontSize: '1.125rem', fontWeight: 700 }}>User Role Assignments</h2>
            <p style={{ margin: '0.2rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
              Each user holds at most one active Dynamic RBAC role. Missing, expired, or revoked states are shown explicitly.
            </p>
          </div>

          <div style={{ display: 'flex', gap: '0.65rem', flexWrap: 'wrap', alignItems: 'center' }}>
            <input
              type="search"
              value={userSearch}
              onChange={(e) => { setUserSearch(e.target.value); setUsersPage(1); }}
              placeholder="Search name or email..."
              aria-label="Search company users"
              style={{ padding: '0.45rem 0.7rem', border: '1px solid #cbd5e1', borderRadius: '6px', minWidth: '200px' }}
            />
            <select value={userStatusFilter} onChange={(e) => { setUserStatusFilter(e.target.value); setUsersPage(1); }} aria-label="Filter by user status" style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}>
              <option value="">All User Statuses</option>
              <option value="active">Active</option>
              <option value="inactive">Inactive</option>
            </select>
            <select value={userBranchFilter} onChange={(e) => { setUserBranchFilter(e.target.value); setUsersPage(1); }} aria-label="Filter by branch" style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}>
              <option value="">All Branches</option>
              {(branchesList || []).map((b) => (
                <option key={b.id} value={b.id}>{b.name}</option>
              ))}
            </select>
            <select value={userRoleFilter} onChange={(e) => { setUserRoleFilter(e.target.value); setUsersPage(1); }} aria-label="Filter by role" style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}>
              <option value="">All Roles</option>
              {roles.map((r) => (
                <option key={r.id} value={r.id}>{r.name} ({r.code})</option>
              ))}
            </select>
            <label style={{ display: 'flex', alignItems: 'center', gap: '0.35rem', fontSize: '0.8rem', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={missingOnly}
                onChange={(e) => { setMissingOnly(e.target.checked); setUsersPage(1); }}
              />
              Missing assignment only
            </label>
          </div>

          {usersLoading ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>Loading company users...</div>
          ) : usersError ? (
            <div style={{ padding: '1rem', color: '#991b1b' }}>
              {usersError} <button type="button" className="btn btn-secondary" onClick={loadUsers}>Retry</button>
            </div>
          ) : users.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No users match your filters.</div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                <thead>
                  <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                    <th style={{ padding: '0.55rem 0.75rem' }}>User</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Dynamic RBAC Role</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Assignment Status</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Branch Memberships</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Expiry</th>
                    <th style={{ padding: '0.55rem 0.75rem', textAlign: 'right' }}>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {users.map((u) => {
                    const badge = ASSIGNMENT_STATUS_BADGE[u.assignment_status] || ASSIGNMENT_STATUS_BADGE.missing;
                    const isSelf = u.user_id === user?.id;
                    const isGa = u.role_code === 'GLOBAL_ADMIN' && u.assignment_status === 'active';
                    return (
                      <tr key={u.user_id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                        <td style={{ padding: '0.6rem 0.75rem' }}>
                          <div style={{ fontWeight: 700 }}>{u.name}</div>
                          <div style={{ fontSize: '0.75rem', color: '#64748b' }}>{u.email} · {u.status}</div>
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem' }}>
                          {u.role_code ? (
                            <>
                              <div style={{ fontWeight: 600 }}>{u.role_name}</div>
                              <div style={{ fontFamily: 'monospace', fontSize: '0.72rem', color: '#64748b' }}>{u.role_code}</div>
                            </>
                          ) : (
                            <span style={{ color: '#94a3b8', fontStyle: 'italic' }}>No role assigned</span>
                          )}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem' }}>
                          <span style={{ padding: '2px 8px', borderRadius: '999px', backgroundColor: badge.bg, color: badge.color, fontSize: '0.72rem', fontWeight: 600 }}>
                            {badge.label}
                          </span>
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', fontSize: '0.75rem', color: '#334155' }}>
                          {(u.branch_ids || []).map((bid) => (
                            <span key={bid} style={{ display: 'inline-block', marginRight: '0.35rem', padding: '1px 6px', borderRadius: '4px', backgroundColor: bid === u.primary_branch_id ? '#e0f2fe' : '#f1f5f9' }}>
                              {branchNameById[bid] || `Branch #${bid}`}{bid === u.primary_branch_id ? ' (Primary)' : ''}
                            </span>
                          ))}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', fontSize: '0.75rem', color: '#64748b' }}>
                          {u.expires_at ? new Date(u.expires_at).toLocaleString() : 'Permanent'}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', textAlign: 'right' }}>
                          <div style={{ display: 'inline-flex', gap: '0.4rem' }}>
                            <button
                              type="button"
                              className="btn btn-secondary"
                              disabled={isSelf || isGa}
                              title={isGa ? 'GLOBAL_ADMIN changes require a 4-eyes role request.' : 'Assign or replace role'}
                              onClick={() => openAssignModal(u)}
                            >
                              {u.assignment_status === 'active' ? 'Replace Role' : 'Assign Role'}
                            </button>
                            {u.assignment_status === 'active' && (
                              <button
                                type="button"
                                className="btn btn-secondary"
                                disabled={isSelf}
                                style={{ color: '#b91c1c', borderColor: '#fecaca' }}
                                onClick={() => { setRevokeTarget(u); setRevokeReason(''); }}
                              >
                                Revoke
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {usersTotal > 25 && (
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem', alignItems: 'center' }}>
              <button type="button" className="btn btn-secondary" disabled={usersPage <= 1} onClick={() => setUsersPage((p) => p - 1)}>Previous</button>
              <span style={{ fontSize: '0.8rem', color: '#64748b' }}>Page {usersPage}</span>
              <button type="button" className="btn btn-secondary" disabled={usersPage * 25 >= usersTotal} onClick={() => setUsersPage((p) => p + 1)}>Next</button>
            </div>
          )}
        </div>
      )}

      {/* ── SECTION: ROLE CHANGE REQUESTS ───────────────────────────────── */}
      {section === 'requests' && (
        <div className="card" style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
            <div>
              <h2 style={{ margin: 0, fontSize: '1.125rem', fontWeight: 700 }}>Role Change Request Queue</h2>
              <p style={{ margin: '0.2rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
                Review, approve, or reject Branch Admin role proposals and four-eyes requests. Pending requests do not grant permissions.
              </p>
            </div>
            <select
              value={requestStatusFilter}
              onChange={(e) => { setRequestStatusFilter(e.target.value); setRequestsPage(1); }}
              aria-label="Filter requests by status"
              style={{ padding: '0.45rem 0.7rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
            >
              <option value="pending_review">Pending Review</option>
              <option value="approved">Approved</option>
              <option value="rejected">Rejected</option>
              <option value="withdrawn">Withdrawn</option>
              <option value="">All Statuses</option>
            </select>
          </div>

          {requestsLoading ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>Loading requests...</div>
          ) : requestsError ? (
            <div style={{ padding: '1rem', color: '#991b1b' }}>
              {requestsError} <button type="button" className="btn btn-secondary" onClick={loadRequests}>Retry</button>
            </div>
          ) : requests.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No role change requests in this status.</div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                <thead>
                  <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Request</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Scope / Target</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Proposed Permissions & Reason</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Status</th>
                    <th style={{ padding: '0.55rem 0.75rem', textAlign: 'right' }}>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {requests.map((req) => {
                    const badge = REQUEST_STATUS_BADGE[req.status] || REQUEST_STATUS_BADGE.pending_review;
                    const isSelfRequest = req.requester_id === user?.id;
                    const isPending = req.status === 'pending_review';
                    return (
                      <tr key={req.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                        <td style={{ padding: '0.6rem 0.75rem' }}>
                          <div style={{ fontWeight: 700 }}>#{req.id} · {req.request_type}</div>
                          <div style={{ fontSize: '0.75rem', color: '#64748b' }}>
                            Requester #{req.requester_id} · {req.created_at ? new Date(req.created_at).toLocaleString() : ''}
                          </div>
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', fontSize: '0.75rem' }}>
                          {req.branch_id && <div>Branch: {branchNameById[req.branch_id] || `#${req.branch_id}`}</div>}
                          {req.target_role_id && <div>Target Role ID: #{req.target_role_id} (v{req.expected_role_version || '?'})</div>}
                          {req.target_user_id && <div>Target User ID: #{req.target_user_id}</div>}
                          {req.proposed_name && <div>Proposed Name: <strong>{req.proposed_name}</strong></div>}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', fontSize: '0.75rem' }}>
                          <div><strong>Reason:</strong> {req.reason}</div>
                          {Array.isArray(req.requested_permissions) && req.requested_permissions.length > 0 && (
                            <div style={{ marginTop: '3px', color: '#475569' }}>
                              <strong>Permissions:</strong> {req.requested_permissions.join(', ')}
                            </div>
                          )}
                          {req.decision_reason && (
                            <div style={{ marginTop: '3px', color: '#334155' }}>
                              <strong>Decision:</strong> {req.decision_reason}
                            </div>
                          )}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem' }}>
                          <span style={{ padding: '2px 8px', borderRadius: '999px', backgroundColor: badge.bg, color: badge.color, fontSize: '0.72rem', fontWeight: 600 }}>
                            {badge.label}
                          </span>
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', textAlign: 'right' }}>
                          {isPending && (
                            <div style={{ display: 'inline-flex', gap: '0.4rem' }}>
                              <button
                                type="button"
                                className="btn btn-primary"
                                disabled={isSelfRequest}
                                title={isSelfRequest ? 'Four-eyes rule: you cannot approve your own request.' : 'Approve request'}
                                onClick={() => { setDecisionModal({ mode: 'approve', req }); setDecisionReason(''); setDecisionTotp(''); }}
                              >
                                Approve
                              </button>
                              <button
                                type="button"
                                className="btn btn-secondary"
                                style={{ color: '#b91c1c', borderColor: '#fecaca' }}
                                onClick={() => { setDecisionModal({ mode: 'reject', req }); setDecisionReason(''); setDecisionTotp(''); }}
                              >
                                Reject
                              </button>
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* ── CREATE / EDIT ROLE MODAL ────────────────────────────────────── */}
      {roleModalMode && (
        <div className="modal-backdrop" role="dialog" aria-modal="true" aria-label={roleModalMode === 'create' ? 'Create Custom Role' : 'Edit Custom Role'}>
          <div className="modal" style={{ maxWidth: '720px', width: '95%', maxHeight: '90vh', overflowY: 'auto' }}>
            <div className="modal-header">
              <h3>{roleModalMode === 'create' ? 'Create Company Custom Role' : `Edit Role ${editingRole?.code} (v${editingRole?.version})`}</h3>
              <button type="button" className="modal-close" onClick={() => setRoleModalMode(null)} aria-label="Close">×</button>
            </div>
            <form onSubmit={handleSaveRole} style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
              {roleModalMode === 'edit' && (
                <div style={{ padding: '0.65rem 0.85rem', borderRadius: '6px', backgroundColor: '#fef3c7', color: '#92400e', fontSize: '0.8rem' }}>
                  Updating this role creates a new immutable version (v{(editingRole?.version || 1) + 1}) and updates effective permissions for all active holders.
                </div>
              )}

              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '0.75rem' }}>
                {roleModalMode === 'create' && (
                  <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                    Role Code *
                    <input
                      type="text"
                      required
                      minLength={2}
                      maxLength={64}
                      value={roleForm.code}
                      onChange={(e) => setRoleForm((f) => ({ ...f, code: e.target.value }))}
                      placeholder="e.g. SENIOR_AUDITOR"
                      style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                    />
                  </label>
                )}
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                  Role Name *
                  <input
                    type="text"
                    required
                    minLength={2}
                    maxLength={120}
                    value={roleForm.name}
                    onChange={(e) => setRoleForm((f) => ({ ...f, name: e.target.value }))}
                    style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                  />
                </label>
                {roleModalMode === 'create' && (
                  <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                    Scope Type *
                    <select
                      value={roleForm.scope_type}
                      onChange={(e) => {
                        const nextScope = e.target.value;
                        const byCode = Object.fromEntries((permPolicy?.items || []).map((i) => [i.code, i]));
                        setRoleForm((f) => ({
                          ...f,
                          scope_type: nextScope,
                          permissions: f.permissions.filter((p) => isPermissionSelectableForScope(byCode[p], nextScope)),
                        }));
                      }}
                      style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                    >
                      <option value="branch">Branch Scope</option>
                      <option value="company">Company Scope</option>
                    </select>
                  </label>
                )}
              </div>

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Description
                <input
                  type="text"
                  maxLength={500}
                  value={roleForm.description}
                  onChange={(e) => setRoleForm((f) => ({ ...f, description: e.target.value }))}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                />
              </label>

              {roleModalMode === 'create' && roleForm.scope_type === 'branch' && (
                <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', fontSize: '0.8rem', cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={roleForm.requires_single_branch}
                    onChange={(e) => setRoleForm((f) => ({ ...f, requires_single_branch: e.target.checked }))}
                  />
                  Require single-branch membership (like STAFF / UPLOADER)
                </label>
              )}

              {roleModalMode === 'edit' && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                  Change Reason * (min 3 characters)
                  <input
                    type="text"
                    required
                    minLength={3}
                    maxLength={500}
                    value={roleForm.reason}
                    onChange={(e) => setRoleForm((f) => ({ ...f, reason: e.target.value }))}
                    style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                  />
                </label>
              )}

              <div>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.4rem' }}>
                  <span style={{ fontSize: '0.8rem', fontWeight: 700 }}>
                    Permissions ({roleForm.permissions.length} selected)
                  </span>
                  <input
                    type="search"
                    value={rolePermSearch}
                    onChange={(e) => setRolePermSearch(e.target.value)}
                    placeholder="Filter permissions..."
                    style={{ padding: '0.35rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px', fontSize: '0.8rem' }}
                  />
                </div>
                <div style={{ maxHeight: '260px', overflowY: 'auto', border: '1px solid #e2e8f0', borderRadius: '6px', padding: '0.5rem' }}>
                  {groupedRolePerms.map(({ category, perms }) => (
                    <div key={category} style={{ marginBottom: '0.6rem' }}>
                      <div style={{ fontWeight: 700, fontSize: '0.75rem', color: '#475569', marginBottom: '0.25rem' }}>{category}</div>
                      {perms.map((item) => {
                        const selectable = isPermissionSelectableForScope(item, roleForm.scope_type);
                        const unavailReason = getPermissionUnavailabilityReason(item, roleForm.scope_type);
                        const checked = roleForm.permissions.includes(item.code);
                        return (
                          <label
                            key={item.code}
                            title={unavailReason || item.description}
                            style={{
                              display: 'flex',
                              alignItems: 'flex-start',
                              gap: '0.45rem',
                              padding: '0.25rem 0.35rem',
                              fontSize: '0.78rem',
                              opacity: selectable ? 1 : 0.55,
                              cursor: selectable ? 'pointer' : 'not-allowed',
                            }}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={!selectable}
                              onChange={() => toggleRolePermission(item.code, item)}
                            />
                            <div>
                              <span style={{ fontFamily: 'monospace', fontWeight: 600 }}>{item.code}</span>
                              <span style={{ color: '#64748b' }}> — {item.description}</span>
                              {unavailReason && <div style={{ fontSize: '0.72rem', color: '#b91c1c' }}>{unavailReason}</div>}
                            </div>
                          </label>
                        );
                      })}
                    </div>
                  ))}
                </div>
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
                <button type="button" className="btn btn-secondary" onClick={() => setRoleModalMode(null)}>Cancel</button>
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={roleSaving || roleForm.permissions.length === 0 || (roleModalMode === 'edit' && roleForm.reason.trim().length < 3)}
                >
                  {roleSaving ? 'Saving...' : roleModalMode === 'create' ? 'Create Role' : 'Save New Version'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* ── ASSIGN / REPLACE USER ROLE MODAL ────────────────────────────── */}
      {assignTarget && (
        <div className="modal-backdrop" role="dialog" aria-modal="true" aria-label="Assign User Role">
          <div className="modal" style={{ maxWidth: '560px', width: '95%' }}>
            <div className="modal-header">
              <h3>{assignTarget.assignment_status === 'active' ? 'Replace Role' : 'Assign Role'}: {assignTarget.name}</h3>
              <button type="button" className="modal-close" onClick={() => setAssignTarget(null)} aria-label="Close">×</button>
            </div>
            <form onSubmit={handleAssignRole} style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
              {assignTarget.assignment_status === 'active' && (
                <div style={{ padding: '0.65rem 0.85rem', borderRadius: '6px', backgroundColor: '#fef3c7', color: '#92400e', fontSize: '0.8rem' }}>
                  Current active role: <strong>{assignTarget.role_name} ({assignTarget.role_code})</strong>. Assigning a new role atomically revokes the current assignment and updates effective permissions immediately.
                </div>
              )}

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Role *
                <select
                  required
                  value={assignForm.role_id}
                  onChange={(e) => {
                    const nextId = e.target.value;
                    const nextRole = roles.find((r) => String(r.id) === String(nextId));
                    setAssignForm((prev) => {
                      const nextBranches = nextRole?.requires_single_branch && prev.branch_ids.length > 1
                        ? [Number(prev.primary_branch_id || prev.branch_ids[0])]
                        : prev.branch_ids;
                      return {
                        ...prev,
                        role_id: nextId,
                        branch_ids: nextBranches,
                        primary_branch_id: String(nextBranches[0] || prev.primary_branch_id || ''),
                      };
                    });
                  }}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                >
                  <option value="">-- Select active role --</option>
                  {activeAssignableRoles.map((r) => (
                    <option key={r.id} value={r.id}>
                      {r.name} ({r.code}) — {r.scope_type}{r.requires_single_branch ? ' · single-branch' : ''}
                    </option>
                  ))}
                </select>
              </label>

              <div>
                <div style={{ fontSize: '0.8rem', fontWeight: 600, marginBottom: '0.3rem' }}>
                  Branch Memberships * {selectedAssignRole?.requires_single_branch ? '(Single branch required for this role)' : ''}
                </div>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem' }}>
                  {(branchesList || []).map((b) => (
                    <label key={b.id} style={{ display: 'flex', alignItems: 'center', gap: '0.3rem', fontSize: '0.8rem' }}>
                      <input
                        type={selectedAssignRole?.requires_single_branch ? 'radio' : 'checkbox'}
                        checked={assignForm.branch_ids.includes(b.id)}
                        onChange={() => toggleAssignBranch(b.id)}
                      />
                      {b.name}
                    </label>
                  ))}
                </div>
              </div>

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Primary Branch *
                <select
                  required
                  value={assignForm.primary_branch_id}
                  onChange={(e) => setAssignForm((f) => ({ ...f, primary_branch_id: e.target.value }))}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                >
                  {assignForm.branch_ids.map((bid) => (
                    <option key={bid} value={bid}>{branchNameById[bid] || `Branch #${bid}`}</option>
                  ))}
                </select>
              </label>

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Optional Expiry (leave blank for permanent assignment)
                <input
                  type="datetime-local"
                  value={assignForm.expires_at}
                  onChange={(e) => setAssignForm((f) => ({ ...f, expires_at: e.target.value }))}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                />
              </label>

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Reason * (min 3 characters)
                <input
                  type="text"
                  required
                  minLength={3}
                  maxLength={500}
                  value={assignForm.reason}
                  onChange={(e) => setAssignForm((f) => ({ ...f, reason: e.target.value }))}
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                />
              </label>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
                <button type="button" className="btn btn-secondary" onClick={() => setAssignTarget(null)}>Cancel</button>
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={assigning || !assignForm.role_id || assignForm.branch_ids.length === 0 || assignForm.reason.trim().length < 3}
                >
                  {assigning ? 'Assigning...' : 'Confirm Assignment'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* ── RETIRE ROLE CONFIRMATION ────────────────────────────────────── */}
      <ConfirmModal
        isOpen={Boolean(retireTarget)}
        title={`Retire Role ${retireTarget?.code || ''}`}
        message="Retiring a role marks it inactive so it can no longer be assigned. Existing users are NOT automatically reassigned; if active users still hold this role, retirement will be blocked."
        details={
          <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
            Retirement Reason * (min 3 characters)
            <input
              type="text"
              value={retireReason}
              onChange={(e) => setRetireReason(e.target.value)}
              placeholder="Reason for retiring role..."
              style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
            />
          </label>
        }
        confirmText={retiring ? 'Retiring...' : 'Retire Role'}
        variant="danger"
        loading={retiring || retireReason.trim().length < 3}
        onConfirm={handleRetireRole}
        onCancel={() => setRetireTarget(null)}
      />

      {/* ── REVOKE USER ROLE CONFIRMATION ───────────────────────────────── */}
      <ConfirmModal
        isOpen={Boolean(revokeTarget)}
        title={`Revoke Role for ${revokeTarget?.name || ''}`}
        message={`Revoking ${revokeTarget?.role_name || 'the active role'} removes the user's Dynamic RBAC permissions immediately without deactivating their user account.`}
        details={
          <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
            Revocation Reason * (min 3 characters)
            <input
              type="text"
              value={revokeReason}
              onChange={(e) => setRevokeReason(e.target.value)}
              placeholder="Reason for revoking role..."
              style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
            />
          </label>
        }
        confirmText={revoking ? 'Revoking...' : 'Revoke Role'}
        variant="danger"
        loading={revoking || revokeReason.trim().length < 3}
        onConfirm={handleRevokeRole}
        onCancel={() => setRevokeTarget(null)}
      />

      {/* ── APPROVE / REJECT REQUEST CONFIRMATION ───────────────────────── */}
      <ConfirmModal
        isOpen={Boolean(decisionModal)}
        title={`${decisionModal?.mode === 'approve' ? 'Approve' : 'Reject'} Request #${decisionModal?.req?.id || ''}`}
        message={`Type: ${decisionModal?.req?.request_type || ''}. Reason: ${decisionModal?.req?.reason || ''}`}
        details={
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
            <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
              Decision Reason * (min 3 characters)
              <input
                type="text"
                value={decisionReason}
                onChange={(e) => setDecisionReason(e.target.value)}
                placeholder="Enter approval or rejection rationale..."
                style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
              />
            </label>
            {decisionModal?.mode === 'approve' && decisionModal?.req?.request_type === 'grant_global_admin' && (
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                MFA TOTP Code (required for GLOBAL_ADMIN grants)
                <input
                  type="text"
                  value={decisionTotp}
                  onChange={(e) => setDecisionTotp(e.target.value)}
                  placeholder="6-digit authenticator code"
                  style={{ padding: '0.45rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                />
              </label>
            )}
          </div>
        }
        confirmText={deciding ? 'Submitting...' : decisionModal?.mode === 'approve' ? 'Confirm Approval' : 'Confirm Rejection'}
        variant={decisionModal?.mode === 'approve' ? 'primary' : 'danger'}
        loading={deciding || decisionReason.trim().length < 3}
        onConfirm={handleRequestDecision}
        onCancel={() => setDecisionModal(null)}
      />
    </div>
  );
}
