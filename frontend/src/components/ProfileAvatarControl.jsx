import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api';
import AuthenticatedImage from './AuthenticatedImage';

export function UserAvatarBadge({
  user,
  backgroundColor = 'var(--red-primary)',
  color = '#ffffff',
  fallbackInitial,
  onClick,
  size = 32,
}) {
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setImgFailed(false);
  }, [user?.avatar_url]);

  const initial = (fallbackInitial || user?.name?.[0] || 'U').toUpperCase();
  const hasPhoto = Boolean(user?.avatar_url) && !imgFailed;

  return (
    <button
      type="button"
      onClick={onClick}
      className="topnav-avatar"
      title="Profile picture (optional) — click to update"
      aria-label="Manage profile picture"
      style={{
        width: `${size}px`,
        height: `${size}px`,
        backgroundColor: hasPhoto ? '#f1f5f9' : backgroundColor,
        color,
        border: hasPhoto ? '1px solid #cbd5e1' : '1px solid transparent',
        padding: 0,
        overflow: 'hidden',
        cursor: onClick ? 'pointer' : 'default',
        transition: 'box-shadow 0.15s ease, transform 0.15s ease',
      }}
    >
      {hasPhoto ? (
        <AuthenticatedImage
          src={user.avatar_url}
          alt={user?.name || 'Profile'}
          onError={() => setImgFailed(true)}
          style={{ width: '100%', height: '100%', objectFit: 'cover', display: 'block' }}
        />
      ) : (
        initial
      )}
    </button>
  );
}

export function ProfileAvatarModal({ open, onClose, user, fallbackInitial, refreshUser }) {
  const fileInputRef = useRef(null);
  const [uploading, setUploading] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [error, setError] = useState('');
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setImgFailed(false);
    if (open) setError('');
  }, [open, user?.avatar_url]);

  if (!open) return null;

  const initial = (fallbackInitial || user?.name?.[0] || 'U').toUpperCase();
  const hasPhoto = Boolean(user?.avatar_url) && !imgFailed;

  const handleFileChange = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) {
      setError('Please choose a PNG, JPEG, or WebP image.');
      return;
    }
    if (file.size > 2 * 1024 * 1024) {
      setError('Image size must be 2 MB or smaller.');
      return;
    }

    setUploading(true);
    setError('');
    try {
      await api.uploadMyAvatar(file);
      if (refreshUser) await refreshUser();
      onClose();
    } catch (err) {
      setError(err.message || 'Failed to upload profile picture.');
    } finally {
      setUploading(false);
    }
  };

  const handleRemove = async () => {
    setRemoving(true);
    setError('');
    try {
      await api.deleteMyAvatar();
      if (refreshUser) await refreshUser();
      onClose();
    } catch (err) {
      setError(err.message || 'Failed to remove profile picture.');
    } finally {
      setRemoving(false);
    }
  };

  return (
    <div
      style={{
        position: 'fixed',
        inset: 0,
        backgroundColor: 'rgba(15, 23, 42, 0.48)',
        backdropFilter: 'blur(2px)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        zIndex: 9999,
        padding: '16px',
      }}
      onClick={() => !uploading && !removing && onClose()}
    >
      <div
        style={{
          backgroundColor: '#ffffff',
          borderRadius: '12px',
          width: '100%',
          maxWidth: '380px',
          padding: '22px',
          boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.14)',
          border: '1px solid #e2e8f0',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '16px' }}>
          <h3 style={{ margin: 0, fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
            Profile Picture
          </h3>
          <button
            type="button"
            onClick={onClose}
            disabled={uploading || removing}
            style={{ background: 'none', border: 'none', fontSize: '18px', color: '#64748b', cursor: 'pointer', lineHeight: 1 }}
            aria-label="Close"
          >
            &times;
          </button>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '14px', marginBottom: '16px' }}>
          <div
            style={{
              width: '64px',
              height: '64px',
              borderRadius: '50%',
              backgroundColor: hasPhoto ? '#f1f5f9' : '#fee2e2',
              color: '#b91c1c',
              border: '1px solid #e2e8f0',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: '24px',
              fontWeight: 700,
              overflow: 'hidden',
              flexShrink: 0,
            }}
          >
            {hasPhoto ? (
              <AuthenticatedImage
                src={user.avatar_url}
                alt={user?.name || 'Profile'}
                onError={() => setImgFailed(true)}
                style={{ width: '100%', height: '100%', objectFit: 'cover' }}
              />
            ) : (
              initial
            )}
          </div>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: '14px', fontWeight: 700, color: '#0f172a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {user?.name}
            </div>
            <div style={{ fontSize: '12px', color: '#64748b', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {user?.email}
            </div>
            <div style={{ fontSize: '11.5px', color: '#94a3b8', marginTop: '4px' }}>
              Optional · PNG, JPEG, or WebP up to 2 MB
            </div>
          </div>
        </div>

        {error && (
          <div style={{ backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '12.5px', padding: '8px 10px', borderRadius: '6px', marginBottom: '14px' }}>
            {error}
          </div>
        )}

        <input
          ref={fileInputRef}
          type="file"
          accept="image/png,image/jpeg,image/webp"
          onChange={handleFileChange}
          style={{ display: 'none' }}
        />

        <div style={{ display: 'flex', gap: '8px', justifyContent: 'flex-end', flexWrap: 'wrap' }}>
          {user?.avatar_url && (
            <button
              type="button"
              onClick={handleRemove}
              disabled={uploading || removing}
              style={{
                padding: '7px 12px',
                borderRadius: '7px',
                border: '1px solid #fecaca',
                backgroundColor: '#fef2f2',
                color: '#b91c1c',
                fontSize: '12.5px',
                fontWeight: 600,
                cursor: uploading || removing ? 'not-allowed' : 'pointer',
              }}
            >
              {removing ? 'Removing...' : 'Remove Photo'}
            </button>
          )}
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            disabled={uploading || removing}
            style={{
              padding: '7px 14px',
              borderRadius: '7px',
              border: 'none',
              backgroundColor: '#ef233c',
              color: '#ffffff',
              fontSize: '12.5px',
              fontWeight: 600,
              cursor: uploading || removing ? 'not-allowed' : 'pointer',
            }}
          >
            {uploading ? 'Uploading...' : (user?.avatar_url ? 'Change Photo' : 'Upload Photo')}
          </button>
        </div>
      </div>
    </div>
  );
}
