import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import ConfirmModal from './ConfirmModal';

const CONNECTION_BADGES = {
  not_configured: { label: 'Not Configured', bg: '#f1f5f9', color: '#475569', border: '#cbd5e1' },
  configured_not_tested: { label: 'Configured (Not Tested)', bg: '#fef3c7', color: '#92400e', border: '#fde68a' },
  connected: { label: 'Connected', bg: '#dcfce7', color: '#166534', border: '#bbf7d0' },
  connection_failed: { label: 'Connection Failed', bg: '#fee2e2', color: '#991b1b', border: '#fecaca' },
  configuration_incomplete: { label: 'Configuration Incomplete', bg: '#ffedd5', color: '#9a3412', border: '#fed7aa' },
};

export default function MasterAdminStorageConfigCard({ showToast }) {
  const [config, setConfig] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [switching, setSwitching] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [confirmSwitchTarget, setConfirmSwitchTarget] = useState(null);
  const [switchPassword, setSwitchPassword] = useState('');
  const [switchTotpCode, setSwitchTotpCode] = useState('');
  const [switchError, setSwitchError] = useState('');
  const [confirmRemoveOpen, setConfirmRemoveOpen] = useState(false);

  const [form, setForm] = useState({
    bucket_name: '',
    region: 'ap-south-1',
    endpoint_url: '',
    key_prefix: '',
    auth_method: 'iam_role',
    access_key_id: '',
    secret_access_key: '',
    encryption_mode: 'SSE-S3',
    kms_key_id: '',
  });

  const loadConfig = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api.getAdminStorageConfig();
      setConfig(data);
      setForm((prev) => ({
        ...prev,
        bucket_name: data.bucket_name || '',
        region: data.region || 'ap-south-1',
        endpoint_url: data.endpoint_url || '',
        key_prefix: data.key_prefix || '',
        auth_method: data.auth_method || 'iam_role',
        encryption_mode: data.encryption_mode || 'SSE-S3',
        kms_key_id: data.kms_key_id || '',
        access_key_id: '',
        secret_access_key: '',
      }));
    } catch (err) {
      showToast?.(err.message || 'Failed to load storage configuration.', 'error');
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  useEffect(() => {
    loadConfig();
  }, [loadConfig]);

  const handleSaveConfig = async (e) => {
    e.preventDefault();
    setSaving(true);
    try {
      const payload = {
        bucket_name: form.bucket_name.trim(),
        region: form.region.trim() || 'ap-south-1',
        endpoint_url: form.endpoint_url.trim() || null,
        key_prefix: form.key_prefix.trim(),
        auth_method: form.auth_method,
        encryption_mode: form.encryption_mode,
        kms_key_id: form.encryption_mode === 'SSE-KMS' ? form.kms_key_id.trim() : null,
      };
      if (form.auth_method === 'access_keys' && (form.access_key_id.trim() || form.secret_access_key.trim())) {
        payload.access_key_id = form.access_key_id.trim();
        payload.secret_access_key = form.secret_access_key.trim();
      }
      const updated = await api.updateAdminStorageConfig(payload);
      setConfig(updated);
      setForm((prev) => ({ ...prev, access_key_id: '', secret_access_key: '' }));
      showToast?.('S3 configuration saved. Run Test Connection to verify bucket access.');
    } catch (err) {
      showToast?.(err.message || 'Failed to save S3 configuration.', 'error');
    } finally {
      setSaving(false);
    }
  };

  const handleTestConnection = async () => {
    setTesting(true);
    try {
      const res = await api.testAdminS3Connection();
      await loadConfig();
      if (res.success) {
        showToast?.(res.message || 'S3 connection test succeeded.');
      } else {
        showToast?.(res.message || 'S3 connection test failed.', 'error');
      }
    } catch (err) {
      showToast?.(err.message || 'S3 connection test failed.', 'error');
    } finally {
      setTesting(false);
    }
  };

  const openSwitchModal = (target) => {
    setSwitchPassword('');
    setSwitchTotpCode('');
    setSwitchError('');
    setConfirmSwitchTarget(target);
  };

  const handleConfirmSwitch = async (e) => {
    if (e?.preventDefault) e.preventDefault();
    if (!confirmSwitchTarget) return;
    if (!switchPassword.trim()) {
      setSwitchError('Master Admin password is required.');
      return;
    }
    if (config?.tfa_enabled && !switchTotpCode.trim()) {
      setSwitchError('Two-factor authentication (2FA) code is required.');
      return;
    }
    setSwitching(true);
    setSwitchError('');
    try {
      const updated = await api.switchAdminStorageBackend(
        confirmSwitchTarget,
        true,
        '',
        switchPassword,
        switchTotpCode.trim()
      );
      setConfig(updated);
      setConfirmSwitchTarget(null);
      setSwitchPassword('');
      setSwitchTotpCode('');
      showToast?.(
        updated.active_backend === 's3'
          ? 'Active storage backend switched to Cloud Storage (Amazon S3).'
          : 'Active storage backend switched to Local Storage.'
      );
    } catch (err) {
      setSwitchError(err.message || 'Failed to switch storage backend.');
    } finally {
      setSwitching(false);
    }
  };

  const handleRemoveS3Config = async () => {
    setRemoving(true);
    try {
      const updated = await api.removeAdminS3Config();
      setConfig(updated);
      setConfirmRemoveOpen(false);
      setForm({
        bucket_name: '',
        region: 'ap-south-1',
        endpoint_url: '',
        key_prefix: '',
        auth_method: 'iam_role',
        access_key_id: '',
        secret_access_key: '',
        encryption_mode: 'SSE-S3',
        kms_key_id: '',
      });
      showToast?.('S3 configuration removed.');
    } catch (err) {
      showToast?.(err.message || 'Failed to remove S3 configuration.', 'error');
    } finally {
      setRemoving(false);
    }
  };

  const activeBackend = config?.active_backend || 'local';
  const badge = CONNECTION_BADGES[config?.connection_status || 'not_configured'] || CONNECTION_BADGES.not_configured;

  const cardStyle = {
    backgroundColor: '#ffffff',
    borderRadius: '12px',
    border: '1px solid #e2e8f0',
    boxShadow: '0 1px 3px rgba(0,0,0,0.03)',
    overflow: 'hidden',
  };

  if (loading) {
    return (
      <div style={{ ...cardStyle, padding: '32px 24px', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>
        Loading platform storage settings...
      </div>
    );
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
      {/* SECTION 1: ACTIVE STORAGE BACKEND & HEALTH */}
      <div style={cardStyle}>
        <div style={{ padding: '20px 24px', borderBottom: '1px solid #f1f5f9', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px', flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
            <div style={{
              width: '36px',
              height: '36px',
              borderRadius: '8px',
              backgroundColor: '#eff6ff',
              color: '#2563eb',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}>
              <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <ellipse cx="12" cy="5" rx="9" ry="3" />
                <path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3" />
                <path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5" />
              </svg>
            </div>
            <div>
              <h3 style={{ margin: '0 0 2px 0', fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
                Active Storage Backend
              </h3>
              <p style={{ margin: 0, fontSize: '12.5px', color: '#64748b' }}>
                Choose whether new document uploads are stored in Local Storage or Cloud Storage (Amazon S3). Existing files remain accessible across both backends.
              </p>
            </div>
          </div>
        </div>

        <div className="storage-card-body" style={{ padding: '20px 24px', display: 'flex', flexDirection: 'column', gap: '18px' }}>
          <div className="storage-status-box" style={{ padding: '16px', borderRadius: '10px', backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '16px' }}>
            <div>
              <div style={{ fontSize: '13px', fontWeight: 700, color: '#0f172a', marginBottom: '4px' }}>
                {activeBackend === 's3' ? 'Cloud Storage (Amazon S3) is Active' : 'Local Storage is Active'}
              </div>
              <div style={{ fontSize: '12.5px', color: '#475569' }}>
                {activeBackend === 's3'
                  ? `New uploads are stored in s3://${config?.bucket_name} (${config?.region}). Switching requires password & 2FA verification.`
                  : 'New uploads are stored on local disk storage. Switching to Cloud Storage requires a verified S3 connection, password, and 2FA.'}
              </div>
            </div>

            <div className="storage-segmented-toggle" style={{ display: 'inline-flex', backgroundColor: '#e2e8f0', padding: '3px', borderRadius: '8px', gap: '4px' }}>
              {[
                { id: 'local', label: 'Local Storage' },
                { id: 's3', label: 'Cloud Storage (S3)' },
              ].map((opt) => {
                const isActive = activeBackend === opt.id;
                const handleToggleClick = () => {
                  if (isActive) return;
                  if (opt.id === 'local') {
                    openSwitchModal('local');
                  } else {
                    if (!config?.bucket_name || config?.connection_status !== 'connected') {
                      showToast?.('Configure Cloud Storage (S3) below, click Save S3 Configuration, and pass Test Connection first.', 'error');
                      return;
                    }
                    openSwitchModal('s3');
                  }
                };
                return (
                  <button
                    key={opt.id}
                    type="button"
                    disabled={switching || isActive}
                    onClick={handleToggleClick}
                    style={{
                      padding: '7px 14px',
                      borderRadius: '6px',
                      border: 'none',
                      fontSize: '12.5px',
                      fontWeight: 700,
                      cursor: isActive ? 'default' : 'pointer',
                      backgroundColor: isActive ? '#ffffff' : 'transparent',
                      color: isActive ? (opt.id === 's3' ? '#2563eb' : '#0f172a') : '#475569',
                      boxShadow: isActive ? '0 1px 2px rgba(0,0,0,0.08)' : 'none',
                    }}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', gap: '12px' }}>
            <div style={{ padding: '12px', borderRadius: '8px', border: '1px solid #e2e8f0', backgroundColor: '#ffffff' }}>
              <div style={{ fontSize: '11px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase' }}>Active Backend</div>
              <div style={{ fontSize: '15px', fontWeight: 700, color: '#0f172a', marginTop: '4px' }}>
                {activeBackend === 's3' ? 'Amazon S3' : 'Local Storage'}
              </div>
            </div>
            <div style={{ padding: '12px', borderRadius: '8px', border: '1px solid #e2e8f0', backgroundColor: '#ffffff' }}>
              <div style={{ fontSize: '11px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase' }}>Local Objects</div>
              <div style={{ fontSize: '16px', fontWeight: 700, color: '#0f172a', marginTop: '4px' }}>
                {config?.local_objects_count ?? 0}
              </div>
            </div>
            <div style={{ padding: '12px', borderRadius: '8px', border: '1px solid #e2e8f0', backgroundColor: '#ffffff' }}>
              <div style={{ fontSize: '11px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase' }}>S3 Objects</div>
              <div style={{ fontSize: '16px', fontWeight: 700, color: '#0f172a', marginTop: '4px' }}>
                {config?.s3_objects_count ?? 0}
              </div>
            </div>
            <div style={{ padding: '12px', borderRadius: '8px', border: '1px solid #e2e8f0', backgroundColor: '#ffffff' }}>
              <div style={{ fontSize: '11px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase' }}>Storage Health</div>
              <div style={{ fontSize: '14px', fontWeight: 700, color: config?.storage_health === 'degraded' ? '#dc2626' : '#16a34a', marginTop: '4px', textTransform: 'capitalize' }}>
                {config?.storage_health || 'healthy'}
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* SECTION 2: CLOUD STORAGE (AMAZON S3) CONFIGURATION & CREDENTIALS */}
      <div style={cardStyle}>
        <div style={{ padding: '20px 24px', borderBottom: '1px solid #f1f5f9', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px', flexWrap: 'wrap' }}>
          <div>
            <h3 style={{ margin: '0 0 2px 0', fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
              Cloud Storage (Amazon S3) Credentials &amp; Bucket
            </h3>
            <p style={{ margin: 0, fontSize: '12.5px', color: '#64748b' }}>
              Configure your private S3 bucket, AWS region, authentication credentials, and server-side encryption.
            </p>
          </div>
          <span style={{
            fontSize: '11.5px',
            fontWeight: 700,
            padding: '4px 10px',
            borderRadius: '999px',
            backgroundColor: badge.bg,
            color: badge.color,
            border: `1px solid ${badge.border}`,
          }}>
            S3: {badge.label}
          </span>
        </div>

        <div style={{ padding: '20px 24px', display: 'flex', flexDirection: 'column', gap: '16px' }}>
          {config?.last_tested_at && (
            <div style={{ fontSize: '12px', color: config?.connection_status === 'connection_failed' ? '#b91c1c' : '#64748b' }}>
              Last connection test: {new Date(config.last_tested_at).toLocaleString()}
              {config.last_test_error ? ` — ${config.last_test_error}` : ''}
            </div>
          )}

          <form onSubmit={handleSaveConfig} style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px' }}>
              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  S3 Bucket Name or Link *
                </label>
                <input
                  type="text"
                  required
                  placeholder="my-dms-bucket or s3://my-dms-bucket"
                  value={form.bucket_name}
                  onChange={(e) => setForm({ ...form, bucket_name: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  AWS Region *
                </label>
                <input
                  type="text"
                  required
                  placeholder="ap-south-1"
                  value={form.region}
                  onChange={(e) => setForm({ ...form, region: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Object Key Prefix (Optional)
                </label>
                <input
                  type="text"
                  placeholder="dms-prod"
                  value={form.key_prefix}
                  onChange={(e) => setForm({ ...form, key_prefix: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Custom Endpoint URL (Optional)
                </label>
                <input
                  type="text"
                  placeholder="https://s3-compatible.example.com"
                  value={form.endpoint_url}
                  onChange={(e) => setForm({ ...form, endpoint_url: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Authentication Method
                </label>
                <select
                  value={form.auth_method}
                  onChange={(e) => setForm({ ...form, auth_method: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', backgroundColor: '#ffffff', boxSizing: 'border-box' }}
                >
                  <option value="iam_role">IAM / Instance Role (Recommended)</option>
                  <option value="env">Server Environment Variables</option>
                  <option value="access_keys">Encrypted Access Keys</option>
                </select>
              </div>

              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Server-Side Encryption
                </label>
                <select
                  value={form.encryption_mode}
                  onChange={(e) => setForm({ ...form, encryption_mode: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', backgroundColor: '#ffffff', boxSizing: 'border-box' }}
                >
                  <option value="SSE-S3">SSE-S3 (AES-256 Default)</option>
                  <option value="SSE-KMS">SSE-KMS (Customer Managed Key)</option>
                </select>
              </div>

              {form.encryption_mode === 'SSE-KMS' && (
                <div>
                  <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                    KMS Key ID / ARN *
                  </label>
                  <input
                    type="text"
                    required
                    placeholder="arn:aws:kms:ap-south-1:123456789012:key/..."
                    value={form.kms_key_id}
                    onChange={(e) => setForm({ ...form, kms_key_id: e.target.value })}
                    style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                  />
                </div>
              )}

              {form.auth_method === 'access_keys' && (
                <>
                  <div>
                    <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                      AWS Access Key ID {config?.has_credentials ? `(Saved: ${config.masked_access_key})` : '*'}
                    </label>
                    <input
                      type="text"
                      placeholder={config?.has_credentials ? 'Leave blank to keep existing key' : 'AKIA...'}
                      value={form.access_key_id}
                      onChange={(e) => setForm({ ...form, access_key_id: e.target.value })}
                      style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                    />
                  </div>
                  <div>
                    <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                      AWS Secret Access Key {config?.has_credentials ? '(Encrypted)' : '*'}
                    </label>
                    <input
                      type="password"
                      placeholder={config?.has_credentials ? 'Leave blank to keep existing secret' : 'Enter secret key'}
                      value={form.secret_access_key}
                      onChange={(e) => setForm({ ...form, secret_access_key: e.target.value })}
                      style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                    />
                  </div>
                </>
              )}
            </div>

            <div className="storage-action-bar" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '10px', paddingTop: '6px' }}>
              <div className="storage-action-group" style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                <button
                  type="submit"
                  disabled={saving}
                  style={{
                    padding: '8px 16px',
                    borderRadius: '7px',
                    border: 'none',
                    backgroundColor: '#0f172a',
                    color: '#ffffff',
                    fontSize: '12.5px',
                    fontWeight: 600,
                    cursor: saving ? 'not-allowed' : 'pointer',
                  }}
                >
                  {saving ? 'Saving...' : 'Save S3 Configuration'}
                </button>
                <button
                  type="button"
                  disabled={testing || !config?.bucket_name}
                  onClick={handleTestConnection}
                  style={{
                    padding: '8px 14px',
                    borderRadius: '7px',
                    border: '1px solid #cbd5e1',
                    backgroundColor: '#ffffff',
                    color: '#334155',
                    fontSize: '12.5px',
                    fontWeight: 600,
                    cursor: testing || !config?.bucket_name ? 'not-allowed' : 'pointer',
                  }}
                >
                  {testing ? 'Testing...' : 'Test Connection'}
                </button>
                {activeBackend === 'local' && config?.connection_status === 'connected' && (
                  <button
                    type="button"
                    disabled={switching}
                    onClick={() => openSwitchModal('s3')}
                    style={{
                      padding: '8px 14px',
                      borderRadius: '7px',
                      border: 'none',
                      backgroundColor: '#2563eb',
                      color: '#ffffff',
                      fontSize: '12.5px',
                      fontWeight: 600,
                      cursor: switching ? 'not-allowed' : 'pointer',
                    }}
                  >
                    Activate Cloud Storage (S3)
                  </button>
                )}
              </div>

              {config?.bucket_name && (
                <button
                  type="button"
                  disabled={removing}
                  onClick={() => setConfirmRemoveOpen(true)}
                  style={{
                    padding: '8px 12px',
                    borderRadius: '7px',
                    border: '1px solid #fecaca',
                    backgroundColor: '#fef2f2',
                    color: '#b91c1c',
                    fontSize: '12px',
                    fontWeight: 600,
                    cursor: removing ? 'not-allowed' : 'pointer',
                  }}
                >
                  Remove S3 Config
                </button>
              )}
            </div>
          </form>
        </div>
      </div>

      {confirmSwitchTarget && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            backgroundColor: 'rgba(15, 23, 42, 0.55)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 1000,
            padding: '16px',
          }}
        >
          <form
            onSubmit={handleConfirmSwitch}
            style={{
              backgroundColor: '#ffffff',
              borderRadius: '12px',
              width: '100%',
              maxWidth: '460px',
              padding: '24px',
              boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.15)',
              display: 'flex',
              flexDirection: 'column',
              gap: '14px',
            }}
          >
            <div style={{ fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
              {confirmSwitchTarget === 's3' ? 'Switch Active Storage to Amazon S3' : 'Switch Active Storage to Local Storage'}
            </div>
            <div style={{ fontSize: '13px', color: '#475569', lineHeight: 1.5 }}>
              {confirmSwitchTarget === 's3'
                ? `New uploads will be stored in s3://${config?.bucket_name || ''}. Existing local documents will remain accessible in local storage and will not be moved automatically.`
                : 'New uploads will be stored on local disk storage. Existing S3 documents will remain accessible from S3 and will not be deleted or moved.'}
            </div>

            {switchError && (
              <div style={{ padding: '9px 12px', borderRadius: '7px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '12.5px', fontWeight: 600 }}>
                {switchError}
              </div>
            )}

            <div>
              <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                Master Admin Password *
              </label>
              <input
                type="password"
                autoFocus
                required
                placeholder="Enter your Master Admin password"
                value={switchPassword}
                onChange={(e) => setSwitchPassword(e.target.value)}
                style={{ width: '100%', padding: '9px 11px', borderRadius: '7px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
              />
            </div>

            {config?.tfa_enabled && (
              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Authenticator (2FA) Code *
                </label>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  required
                  maxLength={8}
                  placeholder="Enter 6-digit 2FA code"
                  value={switchTotpCode}
                  onChange={(e) => setSwitchTotpCode(e.target.value)}
                  style={{ width: '100%', padding: '9px 11px', borderRadius: '7px', border: '1px solid #cbd5e1', fontSize: '13px', letterSpacing: '0.12em', boxSizing: 'border-box' }}
                />
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '4px' }}>
              <button
                type="button"
                disabled={switching}
                onClick={() => { if (!switching) setConfirmSwitchTarget(null); }}
                style={{ padding: '8px 14px', borderRadius: '7px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155', fontSize: '12.5px', fontWeight: 600, cursor: 'pointer' }}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={switching || !switchPassword.trim() || (config?.tfa_enabled && !switchTotpCode.trim())}
                style={{
                  padding: '8px 16px',
                  borderRadius: '7px',
                  border: 'none',
                  backgroundColor: confirmSwitchTarget === 's3' ? '#2563eb' : '#0f172a',
                  color: '#ffffff',
                  fontSize: '12.5px',
                  fontWeight: 600,
                  cursor: switching ? 'not-allowed' : 'pointer',
                  opacity: switching || !switchPassword.trim() || (config?.tfa_enabled && !switchTotpCode.trim()) ? 0.65 : 1,
                }}
              >
                {switching ? 'Verifying & Switching...' : 'Verify & Switch Backend'}
              </button>
            </div>
          </form>
        </div>
      )}

      <ConfirmModal
        isOpen={confirmRemoveOpen}
        title="Remove S3 Configuration"
        message="Remove saved S3 bucket configuration? Removal is blocked if the S3 backend is active or if any storage objects still reside in S3."
        confirmText={removing ? 'Removing...' : 'Remove S3 Config'}
        variant="danger"
        loading={removing}
        onCancel={() => { if (!removing) setConfirmRemoveOpen(false); }}
        onConfirm={handleRemoveS3Config}
      />
    </div>
  );
}
