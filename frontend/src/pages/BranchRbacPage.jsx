import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import ConfirmModal from '../components/ConfirmModal';
import {
  ASSIGNMENT_STATUS_BADGE,
  REQUEST_STATUS_BADGE,
  formatRbacError,
  formatRequestStatus,
  formatRequestType,
  getReadablePermission,
  groupPermissionsByCategory,
} from '../utils/rbacHelpers';

export default function BranchRbacPage({ defaultTab = 'requests' }) {
  const { user } = useAuth();
  const navigate = useNavigate();
  const [activeTab, setActiveTab] = useState(defaultTab);
  const [feedback, setFeedback] = useState(null);
  const [branchesList, setBranchesList] = useState([]);

  useEffect(() => {
    let cancelled = false;
    api.listCompanyBranches()
      .then((res) => {
        if (!cancelled && Array.isArray(res)) setBranchesList(res);
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, []);

  const branchNameById = useMemo(() => {
    const map = {};
    if (user?.branch_id && user?.branch_name) {
      map[user.branch_id] = user.branch_name;
    }
    for (const b of branchesList || []) {
      if (b?.id) map[b.id] = b.name || b.code || `Branch #${b.id}`;
    }
    return map;
  }, [branchesList, user]);

  useEffect(() => {
    if (defaultTab && defaultTab !== activeTab) {
      setActiveTab(defaultTab);
    }
  }, [defaultTab]);

  const switchTab = (tab) => {
    setActiveTab(tab);
    navigate(tab === 'requests' ? '/branch/role-requests' : '/branch/uploaders');
  };

  // ── 1. BRANCH USERS & UPLOADER MANAGEMENT ─────────────────────────────────
  const [users, setUsers] = useState([]);
  const [usersTotal, setUsersTotal] = useState(0);
  const [usersPage, setUsersPage] = useState(1);
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [branchFilter, setBranchFilter] = useState('');
  const [usersLoading, setUsersLoading] = useState(false);
  const [usersError, setUsersError] = useState('');

  const [assignTarget, setAssignTarget] = useState(null);
  const [assignBranchId, setAssignBranchId] = useState('');
  const [assignExpiresAt, setAssignExpiresAt] = useState('');
  const [assignReason, setAssignReason] = useState('');
  const [assigning, setAssigning] = useState(false);

  const [revokeTarget, setRevokeTarget] = useState(null);
  const [revokeReason, setRevokeReason] = useState('');
  const [revoking, setRevoking] = useState(false);

  const loadBranchUsers = useCallback(async () => {
    setUsersLoading(true);
    setUsersError('');
    try {
      const res = await api.listBranchRbacUsers({
        page: usersPage,
        pageSize: 25,
        branchId: branchFilter,
        search,
        status: statusFilter,
      });
      setUsers(res?.items || []);
      setUsersTotal(res?.total || 0);
    } catch (err) {
      setUsersError(formatRbacError(err, 'Failed to load branch users.'));
    } finally {
      setUsersLoading(false);
    }
  }, [usersPage, branchFilter, search, statusFilter]);

  useEffect(() => {
    loadBranchUsers();
  }, [loadBranchUsers]);

  // Visible authorized branches derived from user context + returned items
  const visibleBranchOptions = useMemo(() => {
    const ids = new Set();
    if (user?.branch_id) ids.add(user.branch_id);
    for (const bid of user?.assigned_branch_ids || []) ids.add(bid);
    for (const u of users) {
      for (const bid of u.branch_ids || []) ids.add(bid);
    }
    return Array.from(ids).sort((a, b) => a - b);
  }, [user, users]);

  const handleAssignUploader = async (e) => {
    e.preventDefault();
    if (!assignTarget) return;
    setAssigning(true);
    try {
      await api.assignBranchUploader(assignTarget.user_id, {
        branch_id: Number(assignBranchId),
        expires_at: assignExpiresAt ? new Date(assignExpiresAt).toISOString() : null,
        reason: assignReason.trim(),
      });
      setAssignTarget(null);
      setFeedback({ msg: `Assigned UPLOADER role to ${assignTarget.name}.`, type: 'success' });
      loadBranchUsers();
    } catch (err) {
      setFeedback({ msg: formatRbacError(err, 'Failed to assign UPLOADER.'), type: 'error' });
    } finally {
      setAssigning(false);
    }
  };

  const handleRevokeUploader = async () => {
    if (!revokeTarget) return;
    setRevoking(true);
    try {
      await api.revokeBranchUploader(revokeTarget.user_id, { reason: revokeReason.trim() });
      setRevokeTarget(null);
      setRevokeReason('');
      setFeedback({ msg: `Revoked UPLOADER role for ${revokeTarget.name}.`, type: 'success' });
      loadBranchUsers();
    } catch (err) {
      setRevokeTarget(null);
      setFeedback({ msg: formatRbacError(err, 'Failed to revoke UPLOADER.'), type: 'error' });
    } finally {
      setRevoking(false);
    }
  };

  // ── 2. BRANCH ROLE REQUESTS ───────────────────────────────────────────────
  const [roles, setRoles] = useState([]);
  const [requests, setRequests] = useState([]);
  const [requestsTotal, setRequestsTotal] = useState(0);
  const [requestsPage, setRequestsPage] = useState(1);
  const [requestsLoading, setRequestsLoading] = useState(false);
  const [requestsError, setRequestsError] = useState('');

  const [reqForm, setReqForm] = useState({
    request_type: 'create_branch_role',
    branch_id: '',
    target_role_id: '',
    target_user_id: '',
    expected_role_version: '',
    proposed_name: '',
    proposed_description: '',
    requested_permissions: [],
    reason: '',
  });
  const [branchPerms, setBranchPerms] = useState([]);
  const [branchPermsLoading, setBranchPermsLoading] = useState(false);
  const [branchPermSearch, setBranchPermSearch] = useState('');
  const [submittingReq, setSubmittingReq] = useState(false);
  const [withdrawTarget, setWithdrawTarget] = useState(null);
  const [withdrawing, setWithdrawing] = useState(false);

  const loadRequestsAndRoles = useCallback(async () => {
    setRequestsLoading(true);
    setRequestsError('');
    setBranchPermsLoading(true);
    try {
      const [reqRes, rolesRes, permsRes] = await Promise.all([
        api.listBranchRoleRequests({ page: requestsPage, pageSize: 25 }),
        api.listCompanyRbacRoles({ includeRetired: false, page: 1, pageSize: 100 }).catch(() => ({ items: [] })),
        api.getBranchRbacPermissions(reqForm.branch_id).catch(() => ({ items: [] })),
      ]);
      setRequests(reqRes?.items || []);
      setRequestsTotal(reqRes?.total || 0);
      setRoles(rolesRes?.items || []);
      setBranchPerms(permsRes?.items || []);
    } catch (err) {
      setRequestsError(formatRbacError(err, 'Failed to load role change requests.'));
    } finally {
      setRequestsLoading(false);
      setBranchPermsLoading(false);
    }
  }, [requestsPage, reqForm.branch_id]);

  useEffect(() => {
    if (activeTab === 'requests') {
      loadRequestsAndRoles();
    }
  }, [activeTab, loadRequestsAndRoles]);

  useEffect(() => {
    if (!reqForm.branch_id && visibleBranchOptions.length > 0) {
      setReqForm((f) => ({ ...f, branch_id: String(visibleBranchOptions[0]) }));
    }
  }, [visibleBranchOptions, reqForm.branch_id]);

  const groupedBranchPerms = useMemo(
    () => groupPermissionsByCategory((branchPerms || []).filter((item) => !item.platform_prohibited), branchPermSearch),
    [branchPerms, branchPermSearch]
  );

  const toggleRequestedPermission = (code, delegatable) => {
    if (!delegatable) return;
    setReqForm((f) => {
      const exists = f.requested_permissions.includes(code);
      return {
        ...f,
        requested_permissions: exists
          ? f.requested_permissions.filter((p) => p !== code)
          : [...f.requested_permissions, code],
      };
    });
  };

  const handleSubmitRequest = async (e) => {
    e.preventDefault();
    setSubmittingReq(true);
    setFeedback(null);
    try {
      const payload = {
        request_type: reqForm.request_type,
        branch_id: reqForm.branch_id ? Number(reqForm.branch_id) : null,
        target_role_id: reqForm.target_role_id ? Number(reqForm.target_role_id) : null,
        target_user_id: reqForm.target_user_id ? Number(reqForm.target_user_id) : null,
        expected_role_version: reqForm.expected_role_version ? Number(reqForm.expected_role_version) : null,
        proposed_name: reqForm.proposed_name.trim() || null,
        proposed_description: reqForm.proposed_description.trim() || null,
        requested_permissions: reqForm.requested_permissions.length > 0 ? reqForm.requested_permissions : null,
        reason: reqForm.reason.trim(),
      };
      const created = await api.submitBranchRoleRequest(payload);
      setFeedback({
        msg: `Role request #${created.id} submitted (${formatRequestStatus(created.status)}). Pending requests do not grant permissions until approved.`,
        type: 'success',
      });
      setReqForm((f) => ({
        ...f,
        target_role_id: '',
        target_user_id: '',
        expected_role_version: '',
        proposed_name: '',
        proposed_description: '',
        requested_permissions: [],
        reason: '',
      }));
      loadRequestsAndRoles();
    } catch (err) {
      setFeedback({ msg: formatRbacError(err, 'Failed to submit role request.'), type: 'error' });
    } finally {
      setSubmittingReq(false);
    }
  };

  const handleWithdrawRequest = async () => {
    if (!withdrawTarget) return;
    setWithdrawing(true);
    try {
      await api.withdrawBranchRoleRequest(withdrawTarget.id);
      setWithdrawTarget(null);
      setFeedback({ msg: `Request #${withdrawTarget.id} withdrawn.`, type: 'success' });
      loadRequestsAndRoles();
    } catch (err) {
      setWithdrawTarget(null);
      setFeedback({ msg: formatRbacError(err, 'Failed to withdraw request.'), type: 'error' });
    } finally {
      setWithdrawing(false);
    }
  };

  return (
    <div className="page-content" style={{ maxWidth: '1320px', margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem', borderBottom: '1px solid #e2e8f0', paddingBottom: '14px' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: '20px', fontWeight: 700, color: '#0f172a', letterSpacing: '-0.01em' }}>
            Role Requests
          </h1>
          <p style={{ margin: '4px 0 0', fontSize: '13px', color: '#64748b' }}>
            Submit role creation or role-change requests within your authorized branches for Company Admin approval.
          </p>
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
          <button type="button" onClick={() => setFeedback(null)} style={{ background: 'none', border: 'none', cursor: 'pointer', fontWeight: 700, color: 'inherit' }} aria-label="Dismiss notification">×</button>
        </div>
      )}

      {activeTab === 'uploaders' ? (
        <div className="card" style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
          <div style={{ display: 'flex', gap: '0.65rem', flexWrap: 'wrap', alignItems: 'center' }}>
            <input
              type="search"
              value={search}
              onChange={(e) => { setSearch(e.target.value); setUsersPage(1); }}
              placeholder="Search name or email..."
              aria-label="Search branch users"
              style={{ padding: '0.45rem 0.7rem', border: '1px solid #cbd5e1', borderRadius: '6px', flex: '1 1 200px', minWidth: 0, width: '100%', boxSizing: 'border-box' }}
            />
            <select value={branchFilter} onChange={(e) => { setBranchFilter(e.target.value); setUsersPage(1); }} aria-label="Filter by authorized branch" style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}>
              <option value="">All Authorized Branches</option>
              {visibleBranchOptions.map((bid) => (
                <option key={bid} value={bid}>{branchNameById[bid] || `Branch #${bid}`}</option>
              ))}
            </select>
            <select value={statusFilter} onChange={(e) => { setStatusFilter(e.target.value); setUsersPage(1); }} aria-label="Filter by user status" style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}>
              <option value="">All Statuses</option>
              <option value="active">Active</option>
              <option value="inactive">Inactive</option>
            </select>
          </div>

          {usersLoading ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>Loading branch users...</div>
          ) : usersError ? (
            <div style={{ padding: '1rem', color: '#991b1b' }}>
              {usersError} <button type="button" className="btn btn-secondary" onClick={loadBranchUsers}>Retry</button>
            </div>
          ) : users.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No users found in your authorized branches.</div>
          ) : (
            <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
              <table style={{ width: '100%', minWidth: '640px', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                <thead>
                  <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b', whiteSpace: 'nowrap' }}>
                    <th style={{ padding: '0.55rem 0.75rem' }}>User</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Current Role</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Assignment Status</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>Authorized Branch</th>
                    <th style={{ padding: '0.55rem 0.75rem' }}>UPLOADER Eligibility</th>
                    <th style={{ padding: '0.55rem 0.75rem', textAlign: 'right' }}>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {users.map((u) => {
                    const badge = ASSIGNMENT_STATUS_BADGE[u.assignment_status] || ASSIGNMENT_STATUS_BADGE.missing;
                    const isUploader = u.role_code === 'UPLOADER' && u.assignment_status === 'active';
                    const canAssignUploader = Boolean(u.uploader_eligible) && !isUploader;
                    let ineligibleReason = '';
                    if (!u.uploader_eligible) {
                      if (u.has_other_branch_memberships) {
                        ineligibleReason = 'Multi-branch user — Company Admin must resolve branch membership.';
                      } else if (u.role_code === 'ADMIN' || u.role_code === 'GLOBAL_ADMIN') {
                        ineligibleReason = 'Administrator accounts cannot be downgraded here.';
                      } else {
                        ineligibleReason = 'Not eligible for direct UPLOADER assignment.';
                      }
                    }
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
                        <td style={{ padding: '0.6rem 0.75rem', fontSize: '0.75rem' }}>
                          {(u.branch_ids || []).map((bid) => branchNameById[bid] || `Branch #${bid}`).join(', ') || '—'}
                          {u.has_other_branch_memberships && (
                            <div style={{ color: '#b45309', fontSize: '0.72rem' }}>Has additional branch membership</div>
                          )}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', fontSize: '0.75rem' }}>
                          {isUploader ? (
                            <span style={{ color: '#166534', fontWeight: 600 }}>Currently UPLOADER</span>
                          ) : u.uploader_eligible ? (
                            <span style={{ color: '#0369a1', fontWeight: 600 }}>Eligible</span>
                          ) : (
                            <span style={{ color: '#64748b' }}>{ineligibleReason}</span>
                          )}
                        </td>
                        <td style={{ padding: '0.6rem 0.75rem', textAlign: 'right' }}>
                          {isUploader ? (
                            <button
                              type="button"
                              className="btn btn-secondary"
                              style={{ color: '#b91c1c', borderColor: '#fecaca' }}
                              onClick={() => { setRevokeTarget(u); setRevokeReason(''); }}
                            >
                              Revoke UPLOADER
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="btn btn-primary"
                              disabled={!canAssignUploader}
                              title={ineligibleReason || 'Assign UPLOADER role'}
                              onClick={() => {
                                setAssignTarget(u);
                                setAssignBranchId(String(u.primary_branch_id || u.branch_ids?.[0] || ''));
                                setAssignExpiresAt('');
                                setAssignReason('');
                              }}
                            >
                              Assign UPLOADER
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

          {usersTotal > 25 && (
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem', alignItems: 'center' }}>
              <button type="button" className="btn btn-secondary" disabled={usersPage <= 1} onClick={() => setUsersPage((p) => p - 1)}>Previous</button>
              <span style={{ fontSize: '0.8rem', color: '#64748b' }}>Page {usersPage}</span>
              <button type="button" className="btn btn-secondary" disabled={usersPage * 25 >= usersTotal} onClick={() => setUsersPage((p) => p + 1)}>Next</button>
            </div>
          )}
        </div>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(360px, 100%), 1fr))', gap: '1.25rem', alignItems: 'start' }}>
          {/* Submit Role Change Request */}
          <div className="storage-card-body" style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)', minWidth: 0, boxSizing: 'border-box' }}>
            <div style={{ marginBottom: '1.1rem', paddingBottom: '0.85rem', borderBottom: '1px solid #f1f5f9' }}>
              <h2 style={{ margin: 0, fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>Submit Role Change Request</h2>
              <p style={{ margin: '4px 0 0', fontSize: '12.5px', color: '#64748b' }}>
                Requests require Company Admin approval. Pending requests do not grant permissions until approved.
              </p>
            </div>
            <form onSubmit={handleSubmitRequest} style={{ display: 'flex', flexDirection: 'column', gap: '0.95rem' }}>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '0.85rem' }}>
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                  Request Type *
                  <select
                    value={reqForm.request_type}
                    onChange={(e) => setReqForm((f) => ({ ...f, request_type: e.target.value }))}
                    style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a' }}
                  >
                    <option value="create_branch_role">Create Branch Role</option>
                    <option value="update_branch_role">Update Branch Role</option>
                    <option value="assign_user_role">Assign User Role</option>
                    <option value="grant_global_admin">Grant Company Admin (GLOBAL_ADMIN)</option>
                  </select>
                </label>

                {reqForm.request_type !== 'grant_global_admin' && (
                  <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                    Authorized Branch *
                    <select
                      value={reqForm.branch_id}
                      onChange={(e) => setReqForm((f) => ({ ...f, branch_id: e.target.value }))}
                      style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a' }}
                    >
                      <option value="">-- Select branch --</option>
                      {visibleBranchOptions.map((bid) => (
                        <option key={bid} value={bid}>{branchNameById[bid] || `Branch #${bid}`}</option>
                      ))}
                    </select>
                  </label>
                )}
              </div>

              {(reqForm.request_type === 'update_branch_role' || reqForm.request_type === 'assign_user_role') && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                  Target Role *
                  <select
                    value={reqForm.target_role_id}
                    onChange={(e) => {
                      const rid = e.target.value;
                      const found = roles.find((r) => String(r.id) === String(rid));
                      setReqForm((f) => ({
                        ...f,
                        target_role_id: rid,
                        expected_role_version: found ? String(found.version) : '',
                      }));
                    }}
                    style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a' }}
                  >
                    <option value="">-- Select role --</option>
                    {roles.map((r) => (
                      <option key={r.id} value={r.id}>{r.name} ({r.code}) — v{r.version}</option>
                    ))}
                  </select>
                </label>
              )}

              {(reqForm.request_type === 'assign_user_role' || reqForm.request_type === 'grant_global_admin') && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                  Target User *
                  <select
                    value={reqForm.target_user_id}
                    onChange={(e) => setReqForm((f) => ({ ...f, target_user_id: e.target.value }))}
                    style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a' }}
                  >
                    <option value="">-- Select user --</option>
                    {users.map((u) => (
                      <option key={u.user_id} value={u.user_id}>{u.name} ({u.email})</option>
                    ))}
                  </select>
                </label>
              )}

              {(reqForm.request_type === 'create_branch_role' || reqForm.request_type === 'update_branch_role') && (
                <>
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '0.85rem' }}>
                    <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                      Proposed Role Name {reqForm.request_type === 'create_branch_role' ? '*' : '(optional)'}
                      <input
                        type="text"
                        maxLength={120}
                        placeholder="e.g., Branch Reviewer"
                        required={reqForm.request_type === 'create_branch_role'}
                        value={reqForm.proposed_name}
                        onChange={(e) => setReqForm((f) => ({ ...f, proposed_name: e.target.value }))}
                        style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a' }}
                      />
                    </label>
                    <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                      Proposed Description
                      <input
                        type="text"
                        maxLength={500}
                        placeholder="Short summary of role purpose"
                        value={reqForm.proposed_description}
                        onChange={(e) => setReqForm((f) => ({ ...f, proposed_description: e.target.value }))}
                        style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a' }}
                      />
                    </label>
                  </div>

                  <div style={{ border: '1px solid #e2e8f0', borderRadius: '10px', overflow: 'hidden', backgroundColor: '#ffffff' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '0.65rem 0.85rem', backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', gap: '0.5rem', flexWrap: 'wrap' }}>
                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '0.5rem', width: '100%' }}>
                        <span style={{ fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                          Requested Branch Permissions
                        </span>
                        <span style={{
                          padding: '2px 8px',
                          borderRadius: '999px',
                          fontSize: '11px',
                          fontWeight: 700,
                          whiteSpace: 'nowrap',
                          flexShrink: 0,
                          backgroundColor: reqForm.requested_permissions.length >= 3 ? '#dcfce7' : '#fef3c7',
                          color: reqForm.requested_permissions.length >= 3 ? '#166534' : '#92400e',
                        }}>
                          {reqForm.requested_permissions.length} selected
                        </span>
                      </div>
                      <input
                        type="search"
                        value={branchPermSearch}
                        onChange={(e) => setBranchPermSearch(e.target.value)}
                        placeholder="Search permissions..."
                        aria-label="Search branch permission catalogue"
                        style={{ padding: '0.35rem 0.65rem', border: '1px solid #cbd5e1', borderRadius: '6px', fontSize: '12px', backgroundColor: '#ffffff', flex: '1 1 180px', minWidth: 0, width: '100%', boxSizing: 'border-box' }}
                      />
                    </div>
                    {branchPermsLoading ? (
                      <div style={{ padding: '1rem', color: '#64748b', fontSize: '13px', textAlign: 'center' }}>Loading permission catalogue...</div>
                    ) : (
                      <div style={{ maxHeight: '240px', overflowY: 'auto', padding: '0.65rem 0.85rem' }}>
                        {groupedBranchPerms.map(({ category, perms }) => (
                          <div key={category} style={{ marginBottom: '0.75rem' }}>
                            <div style={{ fontWeight: 700, fontSize: '11px', textTransform: 'uppercase', letterSpacing: '0.4px', color: '#64748b', marginBottom: '0.3rem' }}>{category}</div>
                            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.2rem' }}>
                              {perms.map((item) => {
                                const checked = reqForm.requested_permissions.includes(item.code);
                                const allowed = Boolean(item.delegatable_for_branch_role);
                                return (
                                  <label
                                    key={item.code}
                                    style={{
                                      display: 'flex',
                                      alignItems: 'flex-start',
                                      gap: '0.5rem',
                                      padding: '0.35rem 0.5rem',
                                      borderRadius: '6px',
                                      backgroundColor: checked ? '#eff6ff' : 'transparent',
                                      fontSize: '12.5px',
                                      opacity: allowed ? 1 : 0.55,
                                      cursor: allowed ? 'pointer' : 'not-allowed',
                                    }}
                                  >
                                    <input
                                      type="checkbox"
                                      checked={checked}
                                      disabled={!allowed}
                                      onChange={() => toggleRequestedPermission(item.code, allowed)}
                                      style={{ marginTop: '2px' }}
                                    />
                                    <div>
                                      <span style={{ fontWeight: 500, color: '#0f172a' }}>{item.description || getReadablePermission(item.code).label}</span>
                                      {!allowed && <div style={{ fontSize: '11px', color: '#b91c1c' }}>Not delegatable for branch roles</div>}
                                    </div>
                                  </label>
                                );
                              })}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </>
              )}

              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
                Business Reason * (min 3 characters)
                <textarea
                  rows={2}
                  required
                  minLength={3}
                  maxLength={500}
                  placeholder="Explain why this role or change is needed..."
                  value={reqForm.reason}
                  onChange={(e) => setReqForm((f) => ({ ...f, reason: e.target.value }))}
                  style={{ padding: '0.55rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', color: '#0f172a', resize: 'vertical' }}
                />
              </label>

              {(reqForm.request_type === 'create_branch_role' || reqForm.request_type === 'update_branch_role') && reqForm.requested_permissions.length < 3 && (
                <div style={{ fontSize: '12px', color: '#b45309', backgroundColor: '#fffbeb', border: '1px solid #fde68a', borderRadius: '8px', padding: '0.5rem 0.75rem' }}>
                  Select at least 3 permissions ({reqForm.requested_permissions.length}/3 selected) to submit this request.
                </div>
              )}

              <div style={{ display: 'flex', justifyContent: 'flex-end', paddingTop: '0.25rem' }}>
                <button
                  type="submit"
                  className="btn btn-primary mobile-full-btn"
                  style={{ padding: '0.6rem 1.35rem', borderRadius: '8px', fontWeight: 600, fontSize: '13px' }}
                  disabled={
                    submittingReq ||
                    reqForm.reason.trim().length < 3 ||
                    ((reqForm.request_type === 'create_branch_role' || reqForm.request_type === 'update_branch_role') && reqForm.requested_permissions.length < 3)
                  }
                >
                  {submittingReq ? 'Submitting...' : 'Submit Request'}
                </button>
              </div>
            </form>
          </div>

          {/* My Submitted Requests History */}
          <div className="storage-card-body" style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '12px', padding: '1.25rem', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)', display: 'flex', flexDirection: 'column', gap: '1rem', minWidth: 0, boxSizing: 'border-box' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', paddingBottom: '0.85rem', borderBottom: '1px solid #f1f5f9' }}>
              <h2 style={{ margin: 0, fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>My Submitted Requests</h2>
              <span style={{ padding: '2px 10px', borderRadius: '999px', backgroundColor: '#f1f5f9', color: '#334155', fontSize: '12px', fontWeight: 700 }}>
                {requestsTotal}
              </span>
            </div>
            {requestsLoading ? (
              <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>Loading requests...</div>
            ) : requestsError ? (
              <div style={{ color: '#991b1b', fontSize: '13px' }}>
                {requestsError} <button type="button" className="btn btn-secondary" onClick={loadRequestsAndRoles}>Retry</button>
              </div>
            ) : requests.length === 0 ? (
              <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b', fontSize: '13px', backgroundColor: '#f8fafc', borderRadius: '8px', border: '1px dashed #cbd5e1' }}>
                You have not submitted any role requests yet.
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', maxHeight: '640px', overflowY: 'auto', paddingRight: '2px' }}>
                {requests.map((r) => {
                  const badge = REQUEST_STATUS_BADGE[r.status] || REQUEST_STATUS_BADGE.pending_review;
                  return (
                    <div key={r.id} style={{ padding: '0.9rem 1rem', border: '1px solid #e2e8f0', borderRadius: '10px', backgroundColor: '#f8fafc', fontSize: '13px' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem' }}>
                        <strong style={{ color: '#0f172a' }}>#{r.id} · {formatRequestType(r.request_type)}</strong>
                        <span style={{ padding: '3px 10px', borderRadius: '999px', backgroundColor: badge.bg, color: badge.color, fontSize: '11.5px', fontWeight: 700 }}>
                          {badge.label}
                        </span>
                      </div>
                      <div style={{ color: '#475569', marginTop: '0.4rem', fontSize: '12.5px' }}>
                        {r.branch_id ? <span style={{ fontWeight: 600, color: '#334155' }}>{branchNameById[r.branch_id] || `Branch #${r.branch_id}`}</span> : null}
                        {r.branch_id && r.reason ? ' · ' : ''}
                        {r.reason}
                      </div>
                      {r.decision_reason && (
                        <div style={{ color: '#334155', marginTop: '0.45rem', padding: '0.45rem 0.65rem', backgroundColor: '#ffffff', border: '1px solid #e2e8f0', borderRadius: '6px', fontSize: '12px' }}>
                          <strong>Decision:</strong> {r.decision_reason}
                        </div>
                      )}
                      {r.status === 'pending_review' && (
                        <div style={{ marginTop: '0.65rem', display: 'flex', justifyContent: 'flex-end' }}>
                          <button
                            type="button"
                            className="btn btn-secondary"
                            style={{ color: '#b91c1c', borderColor: '#fecaca', backgroundColor: '#ffffff', fontSize: '12px', padding: '0.35rem 0.75rem', borderRadius: '6px' }}
                            onClick={() => setWithdrawTarget(r)}
                          >
                            Withdraw Request
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      )}

      {/* ── ASSIGN UPLOADER MODAL ───────────────────────────────────────── */}
      {assignTarget && (
        <div className="modal-backdrop" role="dialog" aria-modal="true" aria-label="Assign UPLOADER Role">
          <div className="modal" style={{ maxWidth: '460px', width: '95%' }}>
            <div className="modal-header">
              <h3>Assign UPLOADER: {assignTarget.name}</h3>
              <button type="button" className="modal-close" onClick={() => setAssignTarget(null)} aria-label="Close">×</button>
            </div>
            <form onSubmit={handleAssignUploader} style={{ padding: '1rem 1.25rem', display: 'flex', flexDirection: 'column', gap: '0.8rem' }}>
              <div style={{ padding: '0.6rem 0.8rem', borderRadius: '6px', backgroundColor: '#fef3c7', color: '#92400e', fontSize: '0.8rem' }}>
                Assigning UPLOADER replaces any existing active role for this user and restricts them to a single authorized branch.
              </div>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Branch *
                <select value={assignBranchId} onChange={(e) => setAssignBranchId(e.target.value)} required style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}>
                  {(assignTarget.branch_ids || []).map((bid) => (
                    <option key={bid} value={bid}>{branchNameById[bid] || `Branch #${bid}`}</option>
                  ))}
                </select>
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Optional Expiry
                <input type="datetime-local" value={assignExpiresAt} onChange={(e) => setAssignExpiresAt(e.target.value)} style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }} />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Reason * (min 3 characters)
                <input type="text" required minLength={3} maxLength={500} value={assignReason} onChange={(e) => setAssignReason(e.target.value)} style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }} />
              </label>
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
                <button type="button" className="btn btn-secondary" onClick={() => setAssignTarget(null)}>Cancel</button>
                <button type="submit" className="btn btn-primary" disabled={assigning || assignReason.trim().length < 3}>
                  {assigning ? 'Assigning...' : 'Confirm UPLOADER Assignment'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* ── REVOKE UPLOADER CONFIRMATION ────────────────────────────────── */}
      <ConfirmModal
        isOpen={Boolean(revokeTarget)}
        title={`Revoke UPLOADER for ${revokeTarget?.name || ''}`}
        message="Revoking the UPLOADER assignment removes upload permissions immediately without deactivating the user account."
        details={
          <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
            Revocation Reason * (min 3 characters)
            <input type="text" value={revokeReason} onChange={(e) => setRevokeReason(e.target.value)} style={{ padding: '0.45rem 0.6rem', border: '1px solid #cbd5e1', borderRadius: '6px' }} />
          </label>
        }
        confirmText={revoking ? 'Revoking...' : 'Revoke UPLOADER'}
        variant="danger"
        loading={revoking || revokeReason.trim().length < 3}
        onConfirm={handleRevokeUploader}
        onCancel={() => setRevokeTarget(null)}
      />

      {/* ── WITHDRAW REQUEST CONFIRMATION ───────────────────────────────── */}
      <ConfirmModal
        isOpen={Boolean(withdrawTarget)}
        title={`Withdraw Request #${withdrawTarget?.id || ''}`}
        message="Withdrawing this pending request cancels it permanently. It will no longer be eligible for approval."
        confirmText={withdrawing ? 'Withdrawing...' : 'Withdraw Request'}
        variant="warning"
        loading={withdrawing}
        onConfirm={handleWithdrawRequest}
        onCancel={() => setWithdrawTarget(null)}
      />
    </div>
  );
}
