import React, { useState, useEffect, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';

const STATUS_BADGES = {
  PENDING: { bg: '#fef3c7', color: '#b45309', border: '#fde68a', label: 'PENDING' },
  APPROVED: { bg: '#dbeafe', color: '#1d4ed8', border: '#bfdbfe', label: 'APPROVED (AWAITING EMAIL)' },
  EMAIL_VERIFIED: { bg: '#e0e7ff', color: '#4338ca', border: '#c7d2fe', label: 'EMAIL VERIFIED' },
  RESET_COMPLETED: { bg: '#dcfce7', color: '#15803d', border: '#bbf7d0', label: 'RESET COMPLETED' },
  DENIED: { bg: '#fee2e2', color: '#b91c1c', border: '#fecaca', label: 'DENIED' },
  EXPIRED: { bg: '#f1f5f9', color: '#475569', border: '#cbd5e1', label: 'EXPIRED' },
  RESET_FAILED: { bg: '#fef2f2', color: '#991b1b', border: '#fecaca', label: 'RESET FAILED' },
};

function StatusBadge({ status }) {
  const s = STATUS_BADGES[status] || { bg: '#f1f5f9', color: '#475569', border: '#cbd5e1', label: status };
  return (
    <span style={{
      display: 'inline-block',
      padding: '3px 9px',
      borderRadius: '10px',
      fontSize: '11px',
      fontWeight: 700,
      backgroundColor: s.bg,
      color: s.color,
      border: `1px solid ${s.border}`,
      whiteSpace: 'nowrap',
    }}>
      {s.label}
    </span>
  );
}

export default function MfaResetRequestsView({ portalType = 'company', onToast, securityPath = '/security', onNavigateSecurity, onPendingCountChange, refreshTrigger }) {
  const [viewMode, setViewMode] = useState('PENDING'); // 'PENDING' | 'HISTORY'
  const [items, setItems] = useState([]);
  const [pendingCount, setPendingCount] = useState(null);
  const [callerMfaEnrolled, setCallerMfaEnrolled] = useState(true);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  // Detail & decision modal state
  const [selectedId, setSelectedId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  // Approve / Deny action states
  const [actionMode, setActionMode] = useState('approve'); // 'approve' | 'deny'
  const [totpCode, setTotpCode] = useState('');
  const [identityVerified, setIdentityVerified] = useState(false);
  const [adminNote, setAdminNote] = useState('');
  const [denialNote, setDenialNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState('');

  const notify = (msg, type = 'success') => {
    if (onToast) onToast(msg, type);
  };

  const loadList = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const data = await api.listMfaResetRequests(portalType, viewMode);
      const list = data.items || [];
      setItems(list);
      setCallerMfaEnrolled(data.caller_mfa_enrolled !== false);
      if (viewMode === 'PENDING') {
        const count = list.filter((item) => item.can_decide !== false).length;
        setPendingCount(count);
        if (onPendingCountChange) onPendingCountChange(count);
      } else {
        try {
          const pendingData = await api.listMfaResetRequests(portalType, 'PENDING');
          const count = (pendingData.items || []).filter((item) => item.can_decide !== false).length;
          setPendingCount(count);
          if (onPendingCountChange) onPendingCountChange(count);
        } catch {
          // Keep previous count if background pending count refresh fails
        }
      }
      window.dispatchEvent(new CustomEvent('mfa-reset-requests-updated'));
    } catch (err) {
      setError(err.message || 'Failed to load MFA reset requests.');
    } finally {
      setLoading(false);
    }
  }, [portalType, viewMode, onPendingCountChange]);

  useEffect(() => {
    loadList();
  }, [loadList]);

  useEffect(() => {
    if (refreshTrigger > 0) {
      loadList();
    }
  }, [refreshTrigger, loadList]);

  const openDetail = async (id) => {
    setSelectedId(id);
    setDetail(null);
    setLoadingDetail(true);
    setActionMode('approve');
    setTotpCode('');
    setIdentityVerified(false);
    setAdminNote('');
    setDenialNote('');
    setActionError('');
    try {
      const d = await api.getMfaResetRequestDetail(portalType, id);
      setDetail(d);
      setCallerMfaEnrolled(d.caller_mfa_enrolled !== false);
    } catch (err) {
      setActionError(err.message || 'Failed to load request details.');
    } finally {
      setLoadingDetail(false);
    }
  };

  const closeDetail = () => {
    setSelectedId(null);
    setDetail(null);
    setActionError('');
  };

  const handleApprove = async (e) => {
    e.preventDefault();
    setActionError('');
    if (!callerMfaEnrolled) {
      setActionError('You must enroll MFA on your administrator account before approving MFA resets.');
      return;
    }
    if (!identityVerified) {
      setActionError('Confirm that you have independently verified this user\'s identity.');
      return;
    }
    if (!totpCode.trim() || totpCode.trim().length !== 6) {
      setActionError('Enter a fresh 6-digit code from your authenticator app.');
      return;
    }
    setSubmitting(true);
    try {
      const res = await api.approveMfaResetRequest(portalType, selectedId, {
        totpCode: totpCode.trim(),
        identityVerifiedConfirmed: true,
        adminNote: adminNote.trim(),
      });
      notify(res.message || 'MFA reset approved and verification email queued.', 'success');
      closeDetail();
      loadList();
    } catch (err) {
      setActionError(err.message || 'Approval failed.');
    } finally {
      setSubmitting(false);
    }
  };

  const handleDeny = async (e) => {
    e.preventDefault();
    setActionError('');
    setSubmitting(true);
    try {
      const res = await api.denyMfaResetRequest(portalType, selectedId, denialNote.trim());
      notify(res.message || 'MFA reset request denied.', 'success');
      closeDetail();
      loadList();
    } catch (err) {
      setActionError(err.message || 'Denial failed.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
      {/* Security Verification Warning Banner */}
      <div style={{
        backgroundColor: '#fffbeb',
        border: '1px solid #fde68a',
        borderRadius: '10px',
        padding: '10px 12px',
        fontSize: '11.5px',
        color: '#92400e',
        lineHeight: 1.4,
      }}>
        <strong>Out-of-Band Identity Verification Required:</strong> Approving an MFA reset clears a user&apos;s enrolled authenticator and opens a 24-hour registered-email verification window. Always verify the requester&apos;s identity independently (e.g., known phone number or in-person confirmation) before clicking <strong>Approve and Reset MFA</strong>.
      </div>

      {/* Enrolled Admin Prerequisite Warning */}
      {!callerMfaEnrolled && (
        <div style={{
          backgroundColor: '#fef2f2',
          border: '1px solid #fecaca',
          borderRadius: '10px',
          padding: '14px 18px',
          fontSize: '13px',
          color: '#991b1b',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '12px',
          flexWrap: 'wrap',
        }}>
          <div>
            <strong>Administrator MFA Enrollment Required:</strong> You must enroll an authenticator app on your own account before approving MFA reset requests.
          </div>
          {onNavigateSecurity ? (
            <button
              type="button"
              onClick={onNavigateSecurity}
              style={{ padding: '7px 14px', borderRadius: '6px', backgroundColor: '#dc2626', color: '#fff', border: 'none', fontWeight: 600, fontSize: '12.5px', cursor: 'pointer' }}
            >
              Set Up My MFA
            </button>
          ) : (
            <Link
              to={securityPath}
              style={{ padding: '7px 14px', borderRadius: '6px', backgroundColor: '#dc2626', color: '#fff', textDecoration: 'none', fontWeight: 600, fontSize: '12.5px' }}
            >
              Set Up My MFA
            </Link>
          )}
        </div>
      )}

      {/* Filter Header */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap' }}>
          <button
            type="button"
            onClick={() => setViewMode('PENDING')}
            style={{
              padding: '6px 10px',
              borderRadius: '8px',
              border: viewMode === 'PENDING' ? '1px solid #2563eb' : '1px solid #cbd5e1',
              backgroundColor: viewMode === 'PENDING' ? '#eff6ff' : '#ffffff',
              color: viewMode === 'PENDING' ? '#1d4ed8' : '#475569',
              fontSize: '11.5px',
              fontWeight: 600,
              cursor: 'pointer',
              whiteSpace: 'nowrap',
            }}
          >
            Pending Review{pendingCount !== null ? ` (${pendingCount})` : ''}
          </button>
          <button
            type="button"
            onClick={() => setViewMode('HISTORY')}
            style={{
              padding: '6px 10px',
              borderRadius: '8px',
              border: viewMode === 'HISTORY' ? '1px solid #2563eb' : '1px solid #cbd5e1',
              backgroundColor: viewMode === 'HISTORY' ? '#eff6ff' : '#ffffff',
              color: viewMode === 'HISTORY' ? '#1d4ed8' : '#475569',
              fontSize: '11.5px',
              fontWeight: 600,
              cursor: 'pointer',
              whiteSpace: 'nowrap',
            }}
          >
            Decision History
          </button>
        </div>

        {refreshTrigger === undefined && (
          <button
            type="button"
            onClick={loadList}
            title="Refresh"
            aria-label="Refresh"
            style={{
              width: '32px',
              height: '32px',
              padding: 0,
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              borderRadius: '8px',
              border: '1px solid #cbd5e1',
              backgroundColor: '#ffffff',
              color: '#475569',
              cursor: 'pointer',
              flexShrink: 0,
            }}
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <polyline points="23 4 23 10 17 10" />
              <polyline points="1 20 1 14 7 14" />
              <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />
            </svg>
          </button>
        )}
      </div>

      {error && (
        <div style={{ padding: '12px 16px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '13px' }}>
          {error}
        </div>
      )}

      {/* Requests Table */}
      <div style={{ backgroundColor: '#ffffff', borderRadius: '12px', border: '1px solid #e2e8f0', overflowX: 'auto' }}>
        {loading ? (
          <div style={{ padding: '36px', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>Loading MFA reset requests...</div>
        ) : items.length === 0 ? (
          <div style={{ padding: '36px', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>
            {viewMode === 'PENDING' ? 'No pending MFA reset requests in your scope.' : 'No historical MFA reset decisions in your scope.'}
          </div>
        ) : (
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px', textAlign: 'left' }}>
            <thead>
              <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', color: '#475569', fontSize: '11.5px', textTransform: 'uppercase' }}>
                <th style={{ padding: '12px 14px' }}>Requester</th>
                <th style={{ padding: '12px 14px' }}>Role &amp; Scope</th>
                <th style={{ padding: '12px 14px' }}>Escalation</th>
                <th style={{ padding: '12px 14px' }}>Status</th>
                <th style={{ padding: '12px 14px' }}>Requested</th>
                <th style={{ padding: '12px 14px', textAlign: 'right' }}>Action</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                  <td style={{ padding: '12px 14px' }}>
                    <div style={{ fontWeight: 600, color: '#0f172a' }}>{item.requester_name}</div>
                    <div style={{ fontSize: '12px', color: '#64748b' }}>{item.requester_email}</div>
                  </td>
                  <td style={{ padding: '12px 14px' }}>
                    <div style={{ fontWeight: 600, color: '#334155' }}>{item.requester_highest_tier}</div>
                    <div style={{ fontSize: '12px', color: '#64748b' }}>
                      {item.company_name || 'Platform'}{item.branch_name ? ` · ${item.branch_name}` : ''}
                    </div>
                  </td>
                  <td style={{ padding: '12px 14px' }}>
                    <div style={{ fontSize: '12px', fontWeight: 600, color: item.escalation_level_count > 0 ? '#b45309' : '#334155' }}>
                      {item.current_escalation_tier.replace('_', ' ')}
                    </div>
                    {item.escalation_level_count > 0 && (
                      <div style={{ fontSize: '11px', color: '#d97706' }}>
                        Escalated (Level {item.escalation_level_count})
                      </div>
                    )}
                  </td>
                  <td style={{ padding: '12px 14px' }}>
                    <StatusBadge status={item.status} />
                  </td>
                  <td style={{ padding: '12px 14px', color: '#64748b', fontSize: '12px' }}>
                    {item.created_at ? new Date(item.created_at).toLocaleString() : '—'}
                  </td>
                  <td style={{ padding: '12px 14px', textAlign: 'right' }}>
                    <button
                      type="button"
                      onClick={() => openDetail(item.id)}
                      style={{
                        padding: '6px 12px',
                        borderRadius: '6px',
                        border: item.can_decide ? '1px solid #0284c7' : '1px solid #cbd5e1',
                        backgroundColor: item.can_decide ? '#e0f2fe' : '#ffffff',
                        color: item.can_decide ? '#0369a1' : '#334155',
                        fontSize: '12px',
                        fontWeight: 600,
                        cursor: 'pointer',
                      }}
                    >
                      {item.can_decide ? 'Review & Decide' : 'View Details'}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {/* Request Detail & Decision Modal */}
      {selectedId && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            backgroundColor: 'rgba(15, 23, 42, 0.65)',
            backdropFilter: 'blur(3px)',
            zIndex: 9500,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: '16px',
          }}
          onClick={(e) => { if (e.target === e.currentTarget && !submitting) closeDetail(); }}
        >
          <div style={{
            backgroundColor: '#ffffff',
            borderRadius: '14px',
            maxWidth: '680px',
            width: '100%',
            maxHeight: '90vh',
            overflowY: 'auto',
            padding: '24px 28px',
            boxShadow: '0 25px 50px -12px rgba(0,0,0,0.35)',
          }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', borderBottom: '1px solid #e2e8f0', paddingBottom: '12px', marginBottom: '16px' }}>
              <h3 style={{ margin: 0, fontSize: '17px', fontWeight: 700, color: '#0f172a' }}>
                MFA Reset Request #{selectedId}
              </h3>
              <button type="button" onClick={closeDetail} style={{ background: 'none', border: 'none', fontSize: '20px', cursor: 'pointer', color: '#64748b' }}>&times;</button>
            </div>

            {loadingDetail ? (
              <div style={{ padding: '24px', textAlign: 'center', color: '#64748b' }}>Loading request details...</div>
            ) : detail ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
                {/* Identity & Telemetry Grid */}
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px', backgroundColor: '#f8fafc', padding: '14px', borderRadius: '10px', border: '1px solid #e2e8f0', fontSize: '12.5px' }}>
                  <div><strong>Requester:</strong> {detail.requester_name} ({detail.requester_email})</div>
                  <div><strong>Role:</strong> {detail.requester_highest_tier}</div>
                  <div><strong>Company:</strong> {detail.company_name || 'Platform'}</div>
                  <div><strong>Branch:</strong> {detail.branch_name || 'N/A'}</div>
                  <div><strong>Status:</strong> <StatusBadge status={detail.status} /></div>
                  <div><strong>Escalation Tier:</strong> {detail.current_escalation_tier.replace('_', ' ')}</div>
                  <div><strong>Submitted At:</strong> {new Date(detail.created_at).toLocaleString()}</div>
                  <div><strong>Request Expires:</strong> {new Date(detail.expires_at).toLocaleString()}</div>
                  <div><strong>Request IP:</strong> <code>{detail.request_ip || 'Unknown'}</code></div>
                  <div><strong>Derived Device:</strong> {detail.request_device_info || 'Unknown'}</div>
                  <div><strong>Approx. Location:</strong> {detail.approximate_location}</div>
                  <div>
                    <strong>Last Login:</strong>{' '}
                    {detail.last_login_info?.last_login_at
                      ? `${new Date(detail.last_login_info.last_login_at).toLocaleString()} (${detail.last_login_info.last_login_ip || 'no IP'})`
                      : 'Unavailable'}
                  </div>
                </div>

                {/* User-supplied Reason */}
                <div style={{ padding: '12px 14px', borderRadius: '8px', border: '1px solid #e2e8f0', backgroundColor: '#ffffff' }}>
                  <div style={{ fontSize: '11px', fontWeight: 700, color: '#64748b', textTransform: 'uppercase', marginBottom: '4px' }}>Requester Reason</div>
                  <div style={{ fontSize: '13.5px', color: '#0f172a', whiteSpace: 'pre-wrap' }}>{detail.reason}</div>
                </div>

                {/* Decision History if decided */}
                {detail.decided_at && (
                  <div style={{ padding: '12px 14px', borderRadius: '8px', border: '1px solid #e2e8f0', backgroundColor: '#f8fafc', fontSize: '12.5px', display: 'flex', flexDirection: 'column', gap: '4px' }}>
                    <div style={{ fontWeight: 700, color: '#334155' }}>Decision History</div>
                    <div><strong>Decided By:</strong> {detail.decided_by_name || 'System'} ({detail.decided_by_role || '—'}) &middot; Scope: {detail.decided_by_scope || '—'}</div>
                    <div><strong>Decided At:</strong> {new Date(detail.decided_at).toLocaleString()} &middot; IP: <code>{detail.decision_ip || '—'}</code></div>
                    {detail.decision_note && <div><strong>Administrator Note:</strong> {detail.decision_note}</div>}
                    {detail.enrollment_window_expires_at && <div><strong>Enrollment Window Ends:</strong> {new Date(detail.enrollment_window_expires_at).toLocaleString()}</div>}
                    {detail.email_verified_at && <div><strong>Email Verified At:</strong> {new Date(detail.email_verified_at).toLocaleString()}</div>}
                    {detail.completed_at && <div><strong>Reset Completed At:</strong> {new Date(detail.completed_at).toLocaleString()}</div>}
                    {detail.cooldown_until && <div><strong>Denial Cooldown Ends:</strong> {new Date(detail.cooldown_until).toLocaleString()}</div>}
                  </div>
                )}

                {/* Decision Controls for PENDING authorized requests */}
                {detail.can_decide && (
                  <div style={{ borderTop: '1px solid #e2e8f0', paddingTop: '14px' }}>
                    <div style={{ display: 'flex', gap: '8px', marginBottom: '12px' }}>
                      <button
                        type="button"
                        onClick={() => { setActionMode('approve'); setActionError(''); }}
                        style={{
                          flex: 1,
                          padding: '9px',
                          borderRadius: '8px',
                          border: actionMode === 'approve' ? '2px solid #0284c7' : '1px solid #cbd5e1',
                          backgroundColor: actionMode === 'approve' ? '#f0f9ff' : '#ffffff',
                          color: actionMode === 'approve' ? '#0369a1' : '#475569',
                          fontWeight: 700,
                          fontSize: '13px',
                          cursor: 'pointer',
                        }}
                      >
                        Approve &amp; Reset MFA
                      </button>
                      <button
                        type="button"
                        onClick={() => { setActionMode('deny'); setActionError(''); }}
                        style={{
                          flex: 1,
                          padding: '9px',
                          borderRadius: '8px',
                          border: actionMode === 'deny' ? '2px solid #dc2626' : '1px solid #cbd5e1',
                          backgroundColor: actionMode === 'deny' ? '#fef2f2' : '#ffffff',
                          color: actionMode === 'deny' ? '#b91c1c' : '#475569',
                          fontWeight: 700,
                          fontSize: '13px',
                          cursor: 'pointer',
                        }}
                      >
                        Deny Request
                      </button>
                    </div>

                    {actionError && (
                      <div style={{ padding: '10px 12px', borderRadius: '6px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '12.5px', marginBottom: '12px' }}>
                        {actionError}
                      </div>
                    )}

                    {actionMode === 'approve' ? (
                      <form onSubmit={handleApprove} style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                        <label style={{ display: 'flex', alignItems: 'flex-start', gap: '8px', fontSize: '13px', color: '#0f172a', cursor: 'pointer', backgroundColor: '#fffbeb', padding: '10px 12px', borderRadius: '8px', border: '1px solid #fde68a' }}>
                          <input
                            type="checkbox"
                            checked={identityVerified}
                            onChange={(e) => setIdentityVerified(e.target.checked)}
                            style={{ marginTop: '3px' }}
                          />
                          <span><strong>I have independently verified this user&apos;s identity.</strong></span>
                        </label>

                        <div>
                          <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                            Fresh Administrator Authenticator Code (6-digit TOTP) *
                          </label>
                          <input
                            type="text"
                            inputMode="numeric"
                            maxLength={6}
                            placeholder="000000"
                            value={totpCode}
                            onChange={(e) => setTotpCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
                            style={{ width: '100%', padding: '9px 12px', borderRadius: '8px', border: '1px solid #cbd5e1', fontSize: '15px', fontFamily: 'monospace', letterSpacing: '4px', boxSizing: 'border-box' }}
                            required
                          />
                        </div>

                        <div>
                          <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                            Administrator Note (Optional)
                          </label>
                          <textarea
                            rows={2}
                            maxLength={1000}
                            placeholder="e.g. Verified via registered company phone extension..."
                            value={adminNote}
                            onChange={(e) => setAdminNote(e.target.value)}
                            style={{ width: '100%', padding: '8px 12px', borderRadius: '8px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                          />
                        </div>

                        <button
                          type="submit"
                          disabled={submitting || !callerMfaEnrolled || !identityVerified || totpCode.length !== 6}
                          style={{
                            padding: '10px 16px',
                            borderRadius: '8px',
                            border: 'none',
                            backgroundColor: (submitting || !callerMfaEnrolled || !identityVerified || totpCode.length !== 6) ? '#94a3b8' : '#0284c7',
                            color: '#ffffff',
                            fontWeight: 700,
                            fontSize: '13.5px',
                            cursor: 'pointer',
                          }}
                        >
                          {submitting ? 'Approving...' : 'Approve and Reset MFA'}
                        </button>
                      </form>
                    ) : (
                      <form onSubmit={handleDeny} style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                        <div>
                          <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                            Denial Note (Optional — included in notification email; starts 24-hour cooldown)
                          </label>
                          <textarea
                            rows={3}
                            maxLength={1000}
                            placeholder="Explain why the request was denied or how to verify identity..."
                            value={denialNote}
                            onChange={(e) => setDenialNote(e.target.value)}
                            style={{ width: '100%', padding: '8px 12px', borderRadius: '8px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                          />
                        </div>
                        <button
                          type="submit"
                          disabled={submitting}
                          style={{
                            padding: '10px 16px',
                            borderRadius: '8px',
                            border: 'none',
                            backgroundColor: submitting ? '#94a3b8' : '#dc2626',
                            color: '#ffffff',
                            fontWeight: 700,
                            fontSize: '13.5px',
                            cursor: 'pointer',
                          }}
                        >
                          {submitting ? 'Denying...' : 'Confirm Deny Request'}
                        </button>
                      </form>
                    )}
                  </div>
                )}
              </div>
            ) : (
              <div style={{ color: '#b91c1c', fontSize: '13px' }}>{actionError || 'Unable to load request details.'}</div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
