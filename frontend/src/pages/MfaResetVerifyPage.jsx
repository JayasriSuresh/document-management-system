import React, { useState } from 'react';
import { useSearchParams, useNavigate, Link } from 'react-router-dom';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import MfaModal from '../components/MfaModal';

export default function MfaResetVerifyPage() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const { completeMfaLogin } = useAuth();
  const token = searchParams.get('token') || '';

  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [enrollmentData, setEnrollmentData] = useState(null); // { mfa_enrollment_token, portal }

  const handleVerify = async (e) => {
    e.preventDefault();
    setError('');
    if (!token.trim()) {
      setError('Invalid or missing email verification token.');
      return;
    }
    setLoading(true);
    try {
      const res = await api.verifyMfaResetEmail({
        token: token.trim(),
        password,
      });
      setEnrollmentData({
        token: res.mfa_enrollment_token,
        portal: res.portal || 'app',
      });
    } catch (err) {
      setError(err.message || 'Email and password verification failed.');
    } finally {
      setLoading(false);
    }
  };

  const handleEnrollmentComplete = (result) => {
    const targetPortal = enrollmentData?.portal || 'app';
    completeMfaLogin(result, targetPortal);
    setEnrollmentData(null);
    if (result.must_change_password) {
      navigate('/change-password');
    } else if (targetPortal === 'platform') {
      navigate('/admin');
    } else if (targetPortal === 'company') {
      navigate('/company/dashboard');
    } else {
      navigate('/');
    }
  };

  return (
    <div style={{
      minHeight: '100vh',
      backgroundColor: '#f8fafc',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      padding: '20px',
      fontFamily: "'Inter', -apple-system, BlinkMacSystemFont, sans-serif",
    }}>
      <div style={{
        width: '100%',
        maxWidth: '440px',
        backgroundColor: '#ffffff',
        borderRadius: '14px',
        border: '1px solid #e2e8f0',
        padding: '28px 32px',
        boxShadow: '0 10px 25px -5px rgba(15,23,42,0.08)',
      }}>
        <h2 style={{ margin: '0 0 8px', fontSize: '20px', fontWeight: 700, color: '#0f172a' }}>
          Verify Registered Email for MFA Reset
        </h2>
        <p style={{ margin: '0 0 20px', fontSize: '13.5px', color: '#475569', lineHeight: 1.5 }}>
          Your administrator approved an MFA reset for your account. Confirm your account password below to verify email ownership and configure a replacement authenticator app.
        </p>

        {!token ? (
          <div style={{ padding: '12px 14px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '13px', marginBottom: '16px' }}>
            No verification token was found in this URL. Please open the full link sent to your registered email address.
          </div>
        ) : (
          <form onSubmit={handleVerify} style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
            <div>
              <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '6px' }}>
                Account Password
              </label>
              <input
                type="password"
                required
                autoFocus
                placeholder="Enter your DMS password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                style={{
                  width: '100%',
                  padding: '10px 12px',
                  borderRadius: '8px',
                  border: '1px solid #cbd5e1',
                  fontSize: '14px',
                  boxSizing: 'border-box',
                }}
              />
            </div>

            {error && (
              <div style={{ padding: '10px 12px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '12.5px' }}>
                {error}
              </div>
            )}

            <button
              type="submit"
              disabled={loading || !password}
              style={{
                width: '100%',
                padding: '11px 16px',
                borderRadius: '8px',
                border: 'none',
                backgroundColor: loading || !password ? '#94a3b8' : '#0284c7',
                color: '#ffffff',
                fontWeight: 700,
                fontSize: '14px',
                cursor: loading || !password ? 'default' : 'pointer',
              }}
            >
              {loading ? 'Verifying...' : 'Verify Email & Set Up Authenticator'}
            </button>
          </form>
        )}

        <div style={{ marginTop: '18px', textAlign: 'center', fontSize: '12.5px' }}>
          <Link to="/login" style={{ color: '#64748b', textDecoration: 'none' }}>Back to Sign In</Link>
        </div>
      </div>

      {enrollmentData && (
        <MfaModal
          mode="mandatory_enroll"
          mfaEnrollmentToken={enrollmentData.token}
          portalConfig={{ title: 'DMS' }}
          onSuccess={handleEnrollmentComplete}
        />
      )}
    </div>
  );
}
