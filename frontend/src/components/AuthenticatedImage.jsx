import React, { useEffect, useState } from 'react';

const API_BASE = import.meta.env.VITE_API_URL || '';

/**
 * Renders an authenticated image asset by fetching it with the standard
 * Authorization: Bearer header instead of exposing tokens in URL query params.
 */
export default function AuthenticatedImage({ src, alt, className, style, onError }) {
  const [objectUrl, setObjectUrl] = useState('');

  useEffect(() => {
    if (!src) {
      setObjectUrl('');
      return undefined;
    }

    let revoked = false;
    let activeUrl = '';
    const controller = new AbortController();

    async function loadImage() {
      try {
        const token = localStorage.getItem('dms_token');
        const resolvedUrl = src.startsWith('http') ? src : `${API_BASE}${src}`;
        const headers = token ? { Authorization: `Bearer ${token}` } : {};
        const resp = await fetch(resolvedUrl, {
          headers,
          credentials: 'include',
          signal: controller.signal,
        });
        if (!resp.ok) {
          throw new Error(`HTTP ${resp.status}`);
        }
        const blob = await resp.blob();
        if (revoked) return;
        activeUrl = URL.createObjectURL(blob);
        setObjectUrl(activeUrl);
      } catch (err) {
        if (err?.name === 'AbortError' || revoked) return;
        setObjectUrl('');
        if (onError) onError(err);
      }
    }

    loadImage();

    return () => {
      revoked = true;
      controller.abort();
      if (activeUrl) {
        URL.revokeObjectURL(activeUrl);
      }
    };
  }, [src]);

  if (!objectUrl) return null;

  return <img src={objectUrl} alt={alt} className={className} style={style} onError={onError} />;
}
