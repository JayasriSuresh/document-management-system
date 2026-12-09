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
  const [subTab, setSubTab] = useState('policy'); // 'policy' | 'catalogue' | 'approvals'
  const [companies, setCompanies] = useState(Array.isArray(propCompanies) ? propCompanies : []);
  const [companySearch, setCompanySearch] = useState('');
  const [selectedCompanyId, setSelectedCompanyId] = useState('');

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
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.25rem', fontWeight: 700, color: '#0f172a' }}>
            Access Control & Company Admin Policies
          </h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.875rem', color: '#64748b' }}>
            Inspect code-owned permissions and manage Company Admin exercise and delegation ceilings per tenant.
          </p>
        </div>
        <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }} role="tablist" aria-label="Master Admin RBAC sections">
          {[
            { id: 'policy', label: 'Company Admin Policies' },
            { id: 'catalogue', label: `Permission Catalogue (${catalogue.length})` },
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
      ) : subTab === 'catalogue' ? (
        <div className="card" style={{ padding: '1.25rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '1rem', marginBottom: '1rem', flexWrap: 'wrap' }}>
            <div>
              <h3 style={{ margin: 0, fontSize: '1rem', fontWeight: 700 }}>Code-Owned Permission Catalogue</h3>
              <p style={{ margin: '0.2rem 0 0', fontSize: '0.8125rem', color: '#64748b' }}>
                Read-only registry defined in backend code. Platform-prohibited permissions can never be delegated to tenant roles.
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

          {groupedCatalogue.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: '#64748b' }}>No permissions match your search.</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
              {groupedCatalogue.map(({ category, perms }) => (
                <div key={category} style={{ border: '1px solid #e2e8f0', borderRadius: '8px', overflow: 'hidden' }}>
                  <div style={{ padding: '0.5rem 0.9rem', backgroundColor: '#f8fafc', fontWeight: 700, fontSize: '0.8125rem', color: '#334155', borderBottom: '1px solid #e2e8f0' }}>
                    {category} ({perms.length})
                  </div>
                  <div style={{ overflowX: 'auto' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Code</th>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Description</th>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Restrictions</th>
                        </tr>
                      </thead>
                      <tbody>
                        {perms.map((p) => (
                          <tr key={p.code} style={{ borderBottom: '1px solid #f1f5f9' }}>
                            <td style={{ padding: '0.5rem 0.75rem', fontFamily: 'monospace', fontWeight: 600 }}>{p.code}</td>
                            <td style={{ padding: '0.5rem 0.75rem', color: '#334155' }}>{p.description}</td>
                            <td style={{ padding: '0.5rem 0.75rem' }}>
                              <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
                                {p.platform_prohibited && (
                                  <span style={{ padding: '2px 7px', borderRadius: '999px', backgroundColor: '#fee2e2', color: '#991b1b', fontSize: '0.72rem', fontWeight: 600 }}>
                                    Platform Prohibited
                                  </span>
                                )}
                                {p.company_only && (
                                  <span style={{ padding: '2px 7px', borderRadius: '999px', backgroundColor: '#e0f2fe', color: '#075985', fontSize: '0.72rem', fontWeight: 600 }}>
                                    Company-Only
                                  </span>
                                )}
                                {!p.platform_prohibited && !p.company_only && (
                                  <span style={{ color: '#64748b', fontSize: '0.75rem' }}>Tenant / Branch Eligible</span>
                                )}
                              </div>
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
            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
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
          <div className="card" style={{ padding: '1rem 1.25rem', display: 'flex', flexWrap: 'wrap', gap: '1rem', alignItems: 'flex-end', justifyContent: 'space-between' }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', alignItems: 'flex-end' }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Filter Companies
                <input
                  type="search"
                  value={companySearch}
                  onChange={(e) => setCompanySearch(e.target.value)}
                  placeholder="Search name or code..."
                  style={{ padding: '0.45rem 0.7rem', border: '1px solid #cbd5e1', borderRadius: '6px', width: '200px' }}
                />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8rem', fontWeight: 600 }}>
                Select Company
                <select
                  value={selectedCompanyId}
                  onChange={(e) => setSelectedCompanyId(e.target.value)}
                  aria-label="Select Company"
                  style={{ padding: '0.45rem 0.7rem', border: '1px solid #cbd5e1', borderRadius: '6px', minWidth: '240px' }}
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
                disabled={!selectedCompanyId || policyLoading}
                onClick={() => loadCompanyPolicy(selectedCompanyId)}
              >
                Refresh Policy
              </button>
            </div>

            {policyData && (
              <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap', fontSize: '0.8rem' }}>
                <span style={{ padding: '4px 10px', borderRadius: '6px', backgroundColor: '#f1f5f9', fontWeight: 700 }}>
                  Policy v{policyData.admin_policy_version}
                </span>
                <span style={{ padding: '4px 10px', borderRadius: '6px', backgroundColor: '#dcfce7', color: '#166534', fontWeight: 600 }}>
                  Exercisable: {policySummary.exercisable}
                </span>
                <span style={{ padding: '4px 10px', borderRadius: '6px', backgroundColor: '#dbeafe', color: '#1e40af', fontWeight: 600 }}>
                  Delegatable: {policySummary.delegatable}
                </span>
                <span style={{ padding: '4px 10px', borderRadius: '6px', backgroundColor: '#fef3c7', color: '#92400e', fontWeight: 600 }}>
                  Company-Scope Delegation: {policySummary.companyScope}
                </span>
                {selectedCompany && (
                  <span style={{ padding: '4px 10px', borderRadius: '6px', backgroundColor: '#f8fafc', color: '#475569' }}>
                    Status: {selectedCompany.status}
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
            <div className="card" style={{ padding: '1.25rem', display: 'flex', flexDirection: 'column', gap: '1rem' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
                <input
                  type="search"
                  value={permSearch}
                  onChange={(e) => setPermSearch(e.target.value)}
                  placeholder="Filter permissions by code, category, or description..."
                  aria-label="Filter policy permissions"
                  style={{ padding: '0.45rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '6px', minWidth: '280px' }}
                />
                <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'center', flexWrap: 'wrap' }}>
                  <input
                    type="text"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                    placeholder="Reason for policy change (min 3 chars)..."
                    aria-label="Reason for policy change"
                    style={{ padding: '0.45rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '6px', minWidth: '250px' }}
                  />
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={policyChanges.length === 0 || reason.trim().length < 3 || saving}
                    onClick={() => setConfirmSaveOpen(true)}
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
                  <div style={{ overflowX: 'auto' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid #e2e8f0', color: '#64748b' }}>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Permission</th>
                          <th style={{ padding: '0.5rem 0.75rem', textAlign: 'center' }}>Can Exercise</th>
                          <th style={{ padding: '0.5rem 0.75rem', textAlign: 'center' }}>Can Delegate</th>
                          <th style={{ padding: '0.5rem 0.75rem' }}>Max Delegatable Scope</th>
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
                              <td style={{ padding: '0.55rem 0.75rem' }}>
                                <div style={{ fontFamily: 'monospace', fontWeight: 600, color: prohibited ? '#94a3b8' : '#0f172a' }}>
                                  {meta.code}
                                </div>
                                <div style={{ fontSize: '0.75rem', color: '#64748b' }}>{meta.description}</div>
                                {prohibited && (
                                  <span style={{ display: 'inline-block', marginTop: '2px', padding: '1px 6px', borderRadius: '999px', backgroundColor: '#fee2e2', color: '#991b1b', fontSize: '0.7rem', fontWeight: 600 }}>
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
                              <td style={{ padding: '0.55rem 0.75rem' }}>
                                <select
                                  aria-label={`Max delegatable scope for ${meta.code}`}
                                  value={entry.max_delegatable_scope || 'branch'}
                                  disabled={prohibited || !entry.can_delegate}
                                  onChange={(e) => updateDraftField(meta.code, 'max_delegatable_scope', e.target.value)}
                                  style={{ padding: '0.3rem 0.5rem', border: '1px solid #cbd5e1', borderRadius: '6px' }}
                                >
                                  <option value="branch">Branch</option>
                                  <option value="company" disabled={false}>Company</option>
                                </select>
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
          <ul style={{ margin: 0, paddingLeft: '1.1rem', maxHeight: '180px', overflowY: 'auto', fontSize: '0.8rem' }}>
            {policyChanges.map((ch) => (
              <li key={ch.permission_code}>
                <code>{ch.permission_code}</code>: exercise {String(ch.before.can_exercise)} → {String(ch.after.can_exercise)}, delegate {String(ch.before.can_delegate)} → {String(ch.after.can_delegate)}, scope {ch.before.max_delegatable_scope} → {ch.after.max_delegatable_scope}
              </li>
            ))}
          </ul>
        }
        confirmText={saving ? 'Saving...' : 'Confirm Update'}
        variant="warning"
        loading={saving}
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
