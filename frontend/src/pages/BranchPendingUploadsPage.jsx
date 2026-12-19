import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';

function formatBytes(bytes) {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const STATUS_BADGES = {
  PENDING_APPROVAL: { label: 'Pending Approval', bg: '#fef3c7', color: '#92400e', border: '#fde68a' },
  APPROVED: { label: 'Approved', bg: '#dcfce7', color: '#166534', border: '#bbf7d0' },
  REJECTED: { label: 'Rejected', bg: '#fee2e2', color: '#991b1b', border: '#fecaca' },
  FAILED: { label: 'Failed', bg: '#fee2e2', color: '#991b1b', border: '#fecaca' },
  EXPIRED: { label: 'Expired', bg: '#f1f5f9', color: '#475569', border: '#cbd5e1' },
};

export default function BranchPendingUploadsPage() {
  const [items, setItems] = useState([]);
  const [statusFilter, setStatusFilter] = useState('PENDING_APPROVAL');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [toast, setToast] = useState(null);

  const [previewItem, setPreviewItem] = useState(null);
  const [previewUrl, setPreviewUrl] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);

  const [approvingId, setApprovingId] = useState(null);
  const [rejectTarget, setRejectTarget] = useState(null);
  const [rejectReason, setRejectReason] = useState('');
  const [rejecting, setRejecting] = useState(false);

  const showToast = (msg, type = 'success') => {
    setToast({ msg, type });
    setTimeout(() => setToast(null), 4000);
  };

  const loadSubmissions = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await api.listPendingUploadSubmissions(statusFilter);
      setItems(res?.items || []);
    } catch (err) {
      setError(err.message || 'Failed to load pending uploads.');
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => {
    loadSubmissions();
  }, [loadSubmissions]);

  const closePreview = () => {
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    setPreviewUrl(null);
    setPreviewItem(null);
  };

  const handlePreview = async (item) => {
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    setPreviewUrl(null);
    setPreviewItem(item);
    setPreviewLoading(true);
    try {
      const blob = await api.previewUploadSubmissionBlob(item.id);
      setPreviewUrl(URL.createObjectURL(blob));
    } catch (err) {
      showToast(err.message || 'Unable to load preview.', 'error');
      setPreviewItem(null);
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleApprove = async (item) => {
    setApprovingId(item.id);
    try {
      const res = await api.approveUploadSubmission(item.id);
      showToast(`Approved "${item.original_filename}" (Document #${res.document_id}).`);
      if (previewItem?.id === item.id) closePreview();
      await loadSubmissions();
      window.dispatchEvent(new Event('pending-uploads-updated'));
    } catch (err) {
      showToast(err.message || 'Approval failed.', 'error');
    } finally {
      setApprovingId(null);
    }
  };

  const handleRejectSubmit = async (e) => {
    e.preventDefault();
    if (!rejectTarget) return;
    if (rejectReason.trim().length < 3) {
      showToast('Please enter a rejection reason (at least 3 characters).', 'error');
      return;
    }
    setRejecting(true);
    try {
      await api.rejectUploadSubmission(rejectTarget.id, rejectReason.trim());
      showToast(`Rejected "${rejectTarget.original_filename}" and deleted temporary file.`);
      if (previewItem?.id === rejectTarget.id) closePreview();
      setRejectTarget(null);
      setRejectReason('');
      await loadSubmissions();
      window.dispatchEvent(new Event('pending-uploads-updated'));
    } catch (err) {
      showToast(err.message || 'Rejection failed.', 'error');
    } finally {
      setRejecting(false);
    }
  };

  return (
    <div className="page-content" style={{ maxWidth: '1200px', margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '16px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '10px' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: '20px', fontWeight: 700, color: '#0f172a' }}>
            Pending Upload Approvals
          </h1>
        </div>

        <div style={{ display: 'flex', gap: '8px', alignItems: 'center', width: '100%', maxWidth: '340px' }}>
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            style={{ flex: 1, minWidth: 0, padding: '8px 12px', borderRadius: '8px', border: '1px solid #cbd5e1', fontSize: '13px', backgroundColor: '#ffffff', boxSizing: 'border-box' }}
          >
            <option value="PENDING_APPROVAL">Pending Approval</option>
            <option value="APPROVED">Approved</option>
            <option value="REJECTED">Rejected</option>
            <option value="EXPIRED">Expired</option>
            <option value="ALL">All Submissions</option>
          </select>
          <button
            type="button"
            onClick={loadSubmissions}
            title="Refresh"
            aria-label="Refresh"
            style={{ width: '36px', height: '36px', padding: 0, display: 'inline-flex', alignItems: 'center', justifyContent: 'center', borderRadius: '8px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#475569', cursor: 'pointer', flexShrink: 0 }}
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <polyline points="23 4 23 10 17 10" />
              <polyline points="1 20 1 14 7 14" />
              <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />
            </svg>
          </button>
        </div>
      </div>

      {toast && (
        <div
          style={{
            padding: '10px 14px',
            borderRadius: '8px',
            fontSize: '13px',
            fontWeight: 600,
            backgroundColor: toast.type === 'error' ? '#fef2f2' : '#f0fdf4',
            color: toast.type === 'error' ? '#b91c1c' : '#166534',
            border: `1px solid ${toast.type === 'error' ? '#fecaca' : '#bbf7d0'}`,
          }}
        >
          {toast.msg}
        </div>
      )}

      {error && (
        <div style={{ padding: '12px 14px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '13px' }}>
          {error}
        </div>
      )}

      <div style={{ backgroundColor: '#ffffff', borderRadius: '12px', border: '1px solid #e2e8f0', overflow: 'hidden' }}>
        {loading ? (
          <div style={{ padding: '36px', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>
            Loading upload submissions...
          </div>
        ) : items.length === 0 ? (
          <div style={{ padding: '42px', textAlign: 'center', color: '#64748b', fontSize: '13.5px' }}>
            No upload submissions found for this filter.
          </div>
        ) : (
          <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
            <table style={{ width: '100%', minWidth: '720px', borderCollapse: 'collapse', fontSize: '12.5px' }}>
              <thead>
                <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', textAlign: 'left', color: '#475569', fontSize: '11px', textTransform: 'uppercase' }}>
                  <th style={{ padding: '10px 12px' }}>File</th>
                  <th style={{ padding: '10px 6px 10px 10px' }}>Submitted By</th>
                  <th style={{ padding: '10px 10px 10px 6px' }}>Branch</th>
                  <th style={{ padding: '10px 18px 10px 10px', width: '90px' }}>Submitted</th>
                  <th style={{ padding: '10px 10px 10px 18px', width: '125px' }}>Status</th>
                  <th style={{ padding: '10px 12px', width: '200px', textAlign: 'right' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const badge = STATUS_BADGES[item.status] || STATUS_BADGES.PENDING_APPROVAL;
                  const isPending = item.status === 'PENDING_APPROVAL';
                  return (
                    <tr key={item.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                      <td style={{ padding: '10px 12px', overflowWrap: 'anywhere' }}>
                        <div style={{ fontWeight: 600, color: '#0f172a' }}>{item.original_filename}</div>
                        <div style={{ fontSize: '11.5px', color: '#64748b' }}>
                          {formatBytes(item.file_size)} &middot; {item.mime_type}
                        </div>
                        {item.document_type_name && (
                          <div style={{ fontSize: '11.5px', color: '#1d4ed8', fontWeight: 600, marginTop: '2px' }}>
                            {item.document_type_name}{item.invoice_type ? ` (${item.invoice_type})` : ''}
                          </div>
                        )}
                        {item.notes && (
                          <div style={{ fontSize: '11.5px', color: '#475569', marginTop: '2px' }}>
                            Note: {item.notes}
                          </div>
                        )}
                        {item.rejection_reason && (
                          <div style={{ fontSize: '11.5px', color: '#b91c1c', marginTop: '2px' }}>
                            Reason: {item.rejection_reason}
                          </div>
                        )}
                      </td>
                      <td style={{ padding: '10px 6px 10px 10px', overflowWrap: 'anywhere' }}>
                        <div style={{ fontWeight: 600, color: '#0f172a' }}>{item.uploader_name}</div>
                        <div style={{ fontSize: '11.5px', color: '#64748b' }}>{item.uploader_email}</div>
                      </td>
                      <td style={{ padding: '10px 10px 10px 6px', color: '#334155' }}>
                        {item.branch_name}
                      </td>
                      <td style={{ padding: '10px 18px 10px 10px', color: '#475569', whiteSpace: 'nowrap' }}>
                        {item.created_at ? (
                          <div>
                            <div style={{ color: '#0f172a', fontWeight: 500 }}>
                              {new Date(item.created_at).toLocaleDateString()}
                            </div>
                            <div style={{ fontSize: '11.5px', color: '#64748b' }}>
                              {new Date(item.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                            </div>
                          </div>
                        ) : '—'}
                      </td>
                      <td style={{ padding: '10px 10px 10px 18px', whiteSpace: 'nowrap' }}>
                        <span style={{
                          display: 'inline-block',
                          whiteSpace: 'nowrap',
                          padding: '3px 8px',
                          borderRadius: '999px',
                          fontSize: '11px',
                          fontWeight: 700,
                          backgroundColor: badge.bg,
                          color: badge.color,
                          border: `1px solid ${badge.border}`,
                        }}>
                          {badge.label}
                        </span>
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'right', whiteSpace: 'nowrap' }}>
                        <div style={{ display: 'inline-flex', gap: '6px', flexWrap: 'nowrap', justifyContent: 'flex-end' }}>
                          {isPending && (
                            <>
                              <button
                                type="button"
                                onClick={() => handlePreview(item)}
                                style={{ padding: '5px 8px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', fontSize: '11.5px', fontWeight: 600, cursor: 'pointer' }}
                              >
                                Preview
                              </button>
                              <button
                                type="button"
                                disabled={approvingId === item.id}
                                onClick={() => handleApprove(item)}
                                style={{ padding: '5px 9px', borderRadius: '6px', border: 'none', backgroundColor: '#16a34a', color: '#ffffff', fontSize: '11.5px', fontWeight: 600, cursor: approvingId === item.id ? 'not-allowed' : 'pointer' }}
                              >
                                {approvingId === item.id ? 'Approving...' : 'Approve'}
                              </button>
                              <button
                                type="button"
                                onClick={() => { setRejectTarget(item); setRejectReason(''); }}
                                style={{ padding: '5px 8px', borderRadius: '6px', border: '1px solid #fecaca', backgroundColor: '#fef2f2', color: '#b91c1c', fontSize: '11.5px', fontWeight: 600, cursor: 'pointer' }}
                              >
                                Reject
                              </button>
                            </>
                          )}
                          {!isPending && item.approved_document_id && (
                            <span style={{ fontSize: '12px', color: '#166534', fontWeight: 600 }}>
                              Doc #{item.approved_document_id}
                            </span>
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
      </div>

      {/* Secure Preview Modal */}
      {previewItem && (
        <div style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(15, 23, 42, 0.6)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000, padding: '20px' }}>
          <div style={{ backgroundColor: '#ffffff', borderRadius: '12px', width: '100%', maxWidth: '860px', maxHeight: '90vh', display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
            <div style={{ padding: '14px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <div>
                <div style={{ fontWeight: 700, fontSize: '15px', color: '#0f172a' }}>{previewItem.original_filename}</div>
                <div style={{ fontSize: '12px', color: '#64748b' }}>Submitted by {previewItem.uploader_name} ({formatBytes(previewItem.file_size)})</div>
              </div>
              <div style={{ display: 'flex', gap: '8px' }}>
                <button
                  type="button"
                  disabled={approvingId === previewItem.id}
                  onClick={() => handleApprove(previewItem)}
                  style={{ padding: '7px 14px', borderRadius: '6px', border: 'none', backgroundColor: '#16a34a', color: '#ffffff', fontSize: '12.5px', fontWeight: 600, cursor: 'pointer' }}
                >
                  {approvingId === previewItem.id ? 'Approving...' : 'Approve'}
                </button>
                <button
                  type="button"
                  onClick={() => { setRejectTarget(previewItem); setRejectReason(''); }}
                  style={{ padding: '7px 12px', borderRadius: '6px', border: '1px solid #fecaca', backgroundColor: '#fef2f2', color: '#b91c1c', fontSize: '12.5px', fontWeight: 600, cursor: 'pointer' }}
                >
                  Reject
                </button>
                <button
                  type="button"
                  onClick={closePreview}
                  style={{ padding: '7px 12px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', fontSize: '12.5px', fontWeight: 600, cursor: 'pointer' }}
                >
                  Close
                </button>
              </div>
            </div>
            <div style={{ flex: 1, minHeight: '420px', backgroundColor: '#f8fafc', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '12px' }}>
              {previewLoading ? (
                <div style={{ color: '#64748b', fontSize: '13px' }}>Loading quarantined file preview...</div>
              ) : previewUrl ? (
                previewItem.mime_type === 'application/pdf' ? (
                  <iframe title="Submission Preview" src={previewUrl} style={{ width: '100%', height: '65vh', border: 'none', borderRadius: '8px' }} />
                ) : (
                  <img src={previewUrl} alt={previewItem.original_filename} style={{ maxWidth: '100%', maxHeight: '65vh', objectFit: 'contain', borderRadius: '8px' }} />
                )
              ) : null}
            </div>
          </div>
        </div>
      )}

      {/* Reject Reason Modal */}
      {rejectTarget && (
        <div style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(15, 23, 42, 0.55)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1100, padding: '16px' }}>
          <form onSubmit={handleRejectSubmit} style={{ backgroundColor: '#ffffff', borderRadius: '12px', width: '100%', maxWidth: '440px', padding: '22px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
            <div style={{ fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>Reject Upload Submission</div>
            <div style={{ fontSize: '13px', color: '#475569' }}>
              Rejecting <strong>{rejectTarget.original_filename}</strong> will permanently delete the temporary file.
            </div>
            <div>
              <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                Rejection Reason *
              </label>
              <textarea
                rows={3}
                required
                minLength={3}
                placeholder="Explain why this upload is being rejected..."
                value={rejectReason}
                onChange={(e) => setRejectReason(e.target.value)}
                style={{ width: '100%', padding: '8px 10px', borderRadius: '7px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
              />
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px' }}>
              <button
                type="button"
                disabled={rejecting}
                onClick={() => setRejectTarget(null)}
                style={{ padding: '8px 14px', borderRadius: '7px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', fontSize: '12.5px', fontWeight: 600, cursor: 'pointer' }}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={rejecting || rejectReason.trim().length < 3}
                style={{ padding: '8px 16px', borderRadius: '7px', border: 'none', backgroundColor: '#dc2626', color: '#ffffff', fontSize: '12.5px', fontWeight: 600, cursor: rejecting ? 'not-allowed' : 'pointer' }}
              >
                {rejecting ? 'Rejecting...' : 'Confirm Rejection'}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
