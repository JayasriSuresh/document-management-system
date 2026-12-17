import { useState, useEffect } from 'react';
import { api } from '../api';

export function useCsvExportWithMfa(showToast) {
  const [mfaPrompt, setMfaPrompt] = useState(null);
  const [mfaLoading, setMfaLoading] = useState(false);
  const [mfaError, setMfaError] = useState('');

  const triggerCsvExport = async ({ exportType, params = {}, label, successMsg }) => {
    try {
      await api.downloadDashboardCsv(exportType, params);
      showToast?.(successMsg || `${label || exportType} exported successfully.`, 'success');
      return true;
    } catch (err) {
      const msg = err?.message || '';
      if (msg.includes('MFA_STEPUP_REQUIRED')) {
        setMfaError('');
        setMfaPrompt({ exportType, params, label: label || `${exportType} CSV`, successMsg });
        return false;
      }
      showToast?.(msg || `Failed to export ${exportType} CSV.`, 'error');
      return false;
    }
  };

  const handleMfaSubmit = async (code) => {
    if (!mfaPrompt) return;
    setMfaLoading(true);
    setMfaError('');
    try {
      await api.downloadDashboardCsv(mfaPrompt.exportType, {
        ...mfaPrompt.params,
        totp_code: code,
      });
      showToast?.(mfaPrompt.successMsg || `${mfaPrompt.label} exported successfully.`, 'success');
      setMfaPrompt(null);
    } catch (err) {
      setMfaError((err?.message || 'Invalid authenticator code.').replace(/^MFA_STEPUP_REQUIRED:\s*/i, ''));
    } finally {
      setMfaLoading(false);
    }
  };

  return {
    triggerCsvExport,
    csvMfaModalProps: {
      isOpen: Boolean(mfaPrompt),
      reportLabel: mfaPrompt?.label || 'CSV report',
      loading: mfaLoading,
      error: mfaError,
      onSubmit: handleMfaSubmit,
      onCancel: () => { if (!mfaLoading) setMfaPrompt(null); },
    },
  };
}

export default function CsvExportMfaModal({
  isOpen,
  reportLabel = 'CSV report',
  loading = false,
  error = '',
  onSubmit,
  onCancel,
}) {
  const [code, setCode] = useState('');

  useEffect(() => {
    if (isOpen) setCode('');
  }, [isOpen]);

  if (!isOpen) return null;

  const handleFormSubmit = (e) => {
    e.preventDefault();
    const trimmed = code.trim();
    if (!trimmed) return;
    onSubmit?.(trimmed);
  };

  return (
    <div
      onClick={() => { if (!loading) onCancel?.(); }}
      style={{
        position: 'fixed',
        inset: 0,
        backgroundColor: 'rgba(15, 23, 42, 0.55)',
        backdropFilter: 'blur(2px)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '16px',
        zIndex: 1100,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          backgroundColor: '#ffffff',
          borderRadius: '12px',
          maxWidth: '420px',
          width: '100%',
          boxShadow: '0 20px 25px -5px rgba(15, 23, 42, 0.15)',
          overflow: 'hidden',
        }}
      >
        <div style={{ padding: '18px 22px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <div>
            <h3 style={{ margin: 0, fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
              Authenticator Verification Required
            </h3>
            <p style={{ margin: '3px 0 0', fontSize: '12.5px', color: '#64748b' }}>
              2FA is mandatory for exporting {reportLabel}.
            </p>
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={onCancel}
            style={{ border: 'none', background: 'none', fontSize: '20px', color: '#94a3b8', cursor: 'pointer' }}
            aria-label="Close"
          >
            &times;
          </button>
        </div>

        <form onSubmit={handleFormSubmit} style={{ padding: '20px 22px', display: 'flex', flexDirection: 'column', gap: '14px' }}>
          {error && (
            <div style={{ padding: '9px 12px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '12.5px' }}>
              {error}
            </div>
          )}

          <label style={{ display: 'flex', flexDirection: 'column', gap: '6px', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
            6-Digit Authenticator Code *
            <input
              type="text"
              inputMode="numeric"
              autoFocus
              required
              maxLength={12}
              placeholder="Enter 6-digit code..."
              value={code}
              onChange={(e) => setCode(e.target.value)}
              style={{
                padding: '10px 12px',
                borderRadius: '8px',
                border: '1px solid #cbd5e1',
                fontSize: '15px',
                letterSpacing: '2px',
                fontFamily: 'ui-monospace, monospace',
              }}
            />
          </label>

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '4px' }}>
            <button
              type="button"
              disabled={loading}
              onClick={onCancel}
              style={{
                padding: '8px 14px',
                borderRadius: '8px',
                border: '1px solid #cbd5e1',
                backgroundColor: '#ffffff',
                color: '#475569',
                fontSize: '13px',
                fontWeight: 600,
                cursor: 'pointer',
              }}
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={loading || code.trim().length < 6}
              style={{
                padding: '8px 16px',
                borderRadius: '8px',
                border: 'none',
                backgroundColor: loading || code.trim().length < 6 ? '#fca5a5' : '#ef233c',
                color: '#ffffff',
                fontSize: '13px',
                fontWeight: 600,
                cursor: loading || code.trim().length < 6 ? 'not-allowed' : 'pointer',
              }}
            >
              {loading ? 'Verifying...' : 'Verify & Export'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
