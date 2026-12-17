import { useState, useEffect } from 'react';

export default function SecurityRefreshModal({
  isOpen,
  mfaActive = false,
  loading = false,
  error = '',
  onSubmit,
  onCancel,
}) {
  const [password, setPassword] = useState('');
  const [code, setCode] = useState('');

  useEffect(() => {
    if (isOpen) {
      setPassword('');
      setCode('');
    }
  }, [isOpen]);

  if (!isOpen) return null;

  const canSubmit = password.length > 0 && (!mfaActive || code.trim().length >= 6) && !loading;

  const handleSubmit = (e) => {
    e.preventDefault();
    if (!canSubmit) return;
    onSubmit?.(password, mfaActive ? code.trim() : null);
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
              Verify Identity to Refresh
            </h3>
            <p style={{ margin: '3px 0 0', fontSize: '12.5px', color: '#64748b' }}>
              {mfaActive
                ? 'Enter your password and 6-digit authenticator code.'
                : 'Enter your current password to refresh security settings.'}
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

        <form onSubmit={handleSubmit} style={{ padding: '20px 22px', display: 'flex', flexDirection: 'column', gap: '14px' }}>
          {error && (
            <div style={{ padding: '9px 12px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '12.5px' }}>
              {error}
            </div>
          )}

          <label style={{ display: 'flex', flexDirection: 'column', gap: '6px', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
            Current Password *
            <input
              type="password"
              autoFocus
              required
              placeholder="Enter your password..."
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              style={{
                padding: '9px 12px',
                borderRadius: '8px',
                border: '1px solid #cbd5e1',
                fontSize: '13.5px',
              }}
            />
          </label>

          {mfaActive && (
            <label style={{ display: 'flex', flexDirection: 'column', gap: '6px', fontSize: '12.5px', fontWeight: 600, color: '#334155' }}>
              Authenticator 2FA Code *
              <input
                type="text"
                inputMode="numeric"
                required
                maxLength={12}
                placeholder="Enter 6-digit code..."
                value={code}
                onChange={(e) => setCode(e.target.value)}
                style={{
                  padding: '9px 12px',
                  borderRadius: '8px',
                  border: '1px solid #cbd5e1',
                  fontSize: '15px',
                  letterSpacing: '2px',
                  fontFamily: 'ui-monospace, monospace',
                }}
              />
            </label>
          )}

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
              disabled={!canSubmit}
              style={{
                padding: '8px 16px',
                borderRadius: '8px',
                border: 'none',
                backgroundColor: canSubmit ? '#ef233c' : '#fca5a5',
                color: '#ffffff',
                fontSize: '13px',
                fontWeight: 600,
                cursor: canSubmit ? 'pointer' : 'not-allowed',
              }}
            >
              {loading ? 'Verifying...' : 'Verify & Refresh'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
