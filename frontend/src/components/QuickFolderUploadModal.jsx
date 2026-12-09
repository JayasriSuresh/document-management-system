import React, { useState, useEffect, useRef } from 'react';
import { api } from '../api';
import { INVOICE_TYPES } from '../constants/invoiceTypes';

const ALLOWED_EXT = ['.jpg', '.jpeg', '.png', '.pdf'];
const MAX_FILE_SIZE = 20 * 1024 * 1024; // 20 MB
const MAX_BATCH_FILES = 10;

const MODAL_BACKDROP = {
  position: 'fixed',
  inset: 0,
  backgroundColor: 'rgba(15, 23, 42, 0.6)',
  backdropFilter: 'blur(2px)',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  zIndex: 10000,
  padding: 16,
};

const MODAL_CARD = {
  backgroundColor: '#ffffff',
  borderRadius: 12,
  width: '100%',
  maxWidth: 560,
  maxHeight: '90vh',
  display: 'flex',
  flexDirection: 'column',
  boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.18)',
  border: '1px solid #e2e8f0',
  overflow: 'hidden',
};

const IconUploadCloud = () => (
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="16 16 12 12 8 16" />
    <line x1="12" y1="12" x2="12" y2="21" />
    <path d="M20.39 18.39A5 5 0 0 0 18 9h-1.26A8 8 0 1 0 3 16.3" />
  </svg>
);

const IconCamera = () => (
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z" />
    <circle cx="12" cy="13" r="4" />
  </svg>
);

function formatBytes(bytes) {
  if (!bytes) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * Compact folder-scoped upload popup shown directly inside DocumentsPage
 * when clicking "Upload here" inside an opened folder (skips destination selection).
 */
export default function QuickFolderUploadModal({
  isOpen,
  folder,
  storageSummary = null,
  onClose,
  onSuccess,
  onOpenFullUploader,
}) {
  const [selectedFiles, setSelectedFiles] = useState([]);
  const [companyDocTypes, setCompanyDocTypes] = useState([]);
  const [loadingDocTypes, setLoadingDocTypes] = useState(false);
  const [selectedDocTypeId, setSelectedDocTypeId] = useState('');
  const [invoiceType, setInvoiceType] = useState('Tax Invoice');
  const [isDragging, setIsDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');
  const [duplicateInfo, setDuplicateInfo] = useState(null);
  const [cameraOpen, setCameraOpen] = useState(false);
  const [cameraStarting, setCameraStarting] = useState(false);
  const fileInputRef = useRef(null);
  const cameraInputRef = useRef(null);
  const videoRef = useRef(null);
  const streamRef = useRef(null);

  const stopCameraStream = () => {
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((track) => {
        try { track.stop(); } catch { /* ignore */ }
      });
      streamRef.current = null;
    }
    if (videoRef.current) {
      videoRef.current.srcObject = null;
    }
    setCameraOpen(false);
    setCameraStarting(false);
  };

  useEffect(() => {
    if (!isOpen) {
      stopCameraStream();
      return;
    }
    setSelectedFiles([]);
    setSelectedDocTypeId('');
    setInvoiceType('Tax Invoice');
    setErrorMsg('');
    setDuplicateInfo(null);
    setUploading(false);
    setIsDragging(false);
    stopCameraStream();
    if (fileInputRef.current) fileInputRef.current.value = '';
    if (cameraInputRef.current) cameraInputRef.current.value = '';

    let cancelled = false;
    setLoadingDocTypes(true);
    api.getCompanyDocumentTypes('upload')
      .then((res) => {
        if (!cancelled) setCompanyDocTypes(Array.isArray(res) ? res : []);
      })
      .catch(() => {
        if (!cancelled) setCompanyDocTypes([]);
      })
      .finally(() => {
        if (!cancelled) setLoadingDocTypes(false);
      });

    return () => {
      cancelled = true;
      stopCameraStream();
    };
  }, [isOpen, folder?.id]);

  useEffect(() => {
    if (cameraOpen && videoRef.current && streamRef.current) {
      videoRef.current.srcObject = streamRef.current;
    }
  }, [cameraOpen]);

  if (!isOpen || !folder) return null;

  const isCW = folder.branch_id === null || folder.branch_id === undefined;
  const scopeLabel = isCW ? 'Company-Wide' : (folder.branch_name || `Branch #${folder.branch_id}`);
  const selectedDocType = companyDocTypes.find((t) => String(t.id) === String(selectedDocTypeId)) || null;

  const selectedTotalBytes = selectedFiles.reduce((acc, f) => acc + (f.size || 0), 0);
  const isBlockedByQuota = Boolean(
    storageSummary &&
      (storageSummary.is_over_quota ||
        (storageSummary.limit_bytes > 0 && selectedTotalBytes > storageSummary.remaining_bytes))
  );

  const handleFilesSelect = (fileList) => {
    setErrorMsg('');
    setDuplicateInfo(null);
    if (!fileList || fileList.length === 0) return;

    const incoming = Array.from(fileList);
    const combined = [...selectedFiles];

    for (const f of incoming) {
      if (combined.length >= MAX_BATCH_FILES) {
        setErrorMsg(`Maximum batch upload limit is ${MAX_BATCH_FILES} files.`);
        break;
      }
      const ext = '.' + f.name.split('.').pop().toLowerCase();
      if (!ALLOWED_EXT.includes(ext)) {
        setErrorMsg(`"${f.name}" is unsupported. Allowed: PDF, JPG, PNG.`);
        continue;
      }
      if (f.size > MAX_FILE_SIZE) {
        setErrorMsg(`"${f.name}" exceeds the 20 MB limit.`);
        continue;
      }
      if (!combined.some((item) => item.name === f.name && item.size === f.size)) {
        combined.push(f);
      }
    }
    setSelectedFiles(combined);
  };

  const removeFile = (idx) => {
    setSelectedFiles((prev) => prev.filter((_, i) => i !== idx));
    setDuplicateInfo(null);
    setErrorMsg('');
  };

  const handleOpenCamera = async () => {
    if (uploading || cameraStarting) return;
    setErrorMsg('');
    if (!navigator?.mediaDevices?.getUserMedia) {
      cameraInputRef.current?.click();
      return;
    }

    setCameraStarting(true);
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'environment' } },
        audio: false,
      });
      streamRef.current = stream;
      setCameraOpen(true);
      if (videoRef.current) {
        videoRef.current.srcObject = stream;
      }
    } catch {
      // Fallback to native device camera/image picker if webcam permission is unavailable
      setCameraOpen(false);
      cameraInputRef.current?.click();
    } finally {
      setCameraStarting(false);
    }
  };

  const handleTakeSnapshot = () => {
    const video = videoRef.current;
    if (!video || !video.videoWidth || !video.videoHeight) return;

    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    canvas.toBlob(
      (blob) => {
        if (!blob) {
          setErrorMsg('Failed to capture image from camera.');
          return;
        }
        const timestamp = new Date().toISOString().replace(/[:.]/g, '-');
        const capturedFile = new File([blob], `capture-${timestamp}.jpg`, { type: 'image/jpeg' });
        handleFilesSelect([capturedFile]);
        stopCameraStream();
      },
      'image/jpeg',
      0.92
    );
  };

  const handleUpload = async (allowDuplicate = false) => {
    if (uploading || selectedFiles.length === 0) return;

    if (!selectedDocType) {
      setErrorMsg('Please select a Document Type before uploading.');
      return;
    }

    const effectiveInvoiceType = selectedDocType.supports_invoice_subtype
      ? ((invoiceType || '').trim() || 'Tax Invoice')
      : null;

    if (selectedDocType.supports_invoice_subtype && !(invoiceType || '').trim()) {
      setErrorMsg('Please select a GST / Invoice Subtype.');
      return;
    }

    setUploading(true);
    setErrorMsg('');
    if (!allowDuplicate) setDuplicateInfo(null);

    try {
      let uploadedCount = selectedFiles.length;
      if (selectedFiles.length === 1) {
        await api.uploadDocument(
          selectedFiles[0],
          allowDuplicate === true,
          effectiveInvoiceType,
          selectedDocType.id,
          folder.id
        );
      } else {
        const res = await api.uploadDocuments(
          selectedFiles,
          allowDuplicate === true,
          effectiveInvoiceType,
          selectedDocType.id,
          folder.id
        );
        if (typeof res?.successful === 'number') {
          uploadedCount = res.successful;
        }
        if (res?.failed > 0 && res?.successful === 0) {
          const firstErr = res.results?.find((r) => r.status !== 'success')?.error;
          throw new Error(firstErr || 'All files in batch failed to upload.');
        }
      }
      onSuccess?.({ count: uploadedCount, folder });
    } catch (err) {
      if (err.status === 409) {
        setDuplicateInfo({
          message: err.message || 'Duplicate document: identical file already exists.',
        });
      } else if (err.status === 413) {
        setErrorMsg(err.message || 'Storage quota exceeded for your company.');
      } else {
        setErrorMsg(err.message || 'Upload failed. Please try again.');
      }
    } finally {
      setUploading(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !uploading && onClose?.()}>
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`Upload files to ${folder.name}`}
        style={MODAL_CARD}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Modal Header */}
        <div
          style={{
            padding: '14px 18px',
            borderBottom: '1px solid #e2e8f0',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            backgroundColor: '#f8fafc',
          }}
        >
          <div style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <h3 style={{ margin: 0, fontSize: 15, fontWeight: 700, color: '#0f172a' }}>
                Upload to &ldquo;{folder.name}&rdquo;
              </h3>
              <span
                style={{
                  fontSize: 10.5,
                  fontWeight: 600,
                  padding: '2px 7px',
                  borderRadius: 4,
                  backgroundColor: isCW ? '#e0f2fe' : '#f1f5f9',
                  color: isCW ? '#0369a1' : '#334155',
                }}
              >
                {scopeLabel}
              </span>
            </div>
            <p style={{ margin: '2px 0 0', fontSize: 11.5, color: '#64748b' }}>
              Files save directly into this folder &middot; PDF, JPG, PNG (max 20 MB, up to 10 files)
            </p>
          </div>
          <button
            type="button"
            onClick={() => !uploading && onClose?.()}
            disabled={uploading}
            aria-label="Close upload popup"
            style={{
              border: 'none',
              background: 'transparent',
              fontSize: 18,
              lineHeight: 1,
              color: '#64748b',
              cursor: uploading ? 'not-allowed' : 'pointer',
              padding: 4,
            }}
          >
            &times;
          </button>
        </div>

        {/* Modal Body */}
        <div style={{ padding: '16px 18px', overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 14 }}>
          {/* Live Camera Viewfinder OR Upload + Capture Grid */}
          {cameraOpen ? (
            <div
              style={{
                borderRadius: 8,
                overflow: 'hidden',
                border: '1px solid #cbd5e1',
                backgroundColor: '#0f172a',
              }}
            >
              <video
                ref={videoRef}
                autoPlay
                playsInline
                muted
                style={{ width: '100%', maxHeight: 240, display: 'block', objectFit: 'cover' }}
              />
              <div
                style={{
                  padding: '10px 12px',
                  backgroundColor: '#1e293b',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                  flexWrap: 'wrap',
                }}
              >
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => cameraInputRef.current?.click()}
                  style={{ fontSize: 11.5 }}
                >
                  Choose image file
                </button>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={stopCameraStream}
                  >
                    Close camera
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={handleTakeSnapshot}
                  >
                    Take Snapshot
                  </button>
                </div>
              </div>
            </div>
          ) : (
            <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1.35fr) minmax(0, 1fr)', gap: 10 }}>
              {/* Dropzone */}
              <div
                role="button"
                tabIndex={0}
                onClick={() => !uploading && fileInputRef.current?.click()}
                onKeyDown={(e) => {
                  if ((e.key === 'Enter' || e.key === ' ') && !uploading) {
                    e.preventDefault();
                    fileInputRef.current?.click();
                  }
                }}
                onDrop={(e) => {
                  e.preventDefault();
                  setIsDragging(false);
                  if (!uploading && e.dataTransfer?.files) {
                    handleFilesSelect(e.dataTransfer.files);
                  }
                }}
                onDragOver={(e) => {
                  e.preventDefault();
                  if (!isDragging) setIsDragging(true);
                }}
                onDragLeave={() => setIsDragging(false)}
                style={{
                  border: `1.5px dashed ${isDragging ? '#e11d48' : '#cbd5e1'}`,
                  backgroundColor: isDragging ? '#fff1f2' : '#f8fafc',
                  borderRadius: 8,
                  padding: '16px 12px',
                  textAlign: 'center',
                  cursor: uploading ? 'not-allowed' : 'pointer',
                  transition: 'all 0.15s ease',
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 5,
                }}
              >
                <span style={{ color: '#475569' }}><IconUploadCloud /></span>
                <div style={{ fontSize: 12.5, fontWeight: 600, color: '#0f172a' }}>
                  Click or drop files
                </div>
                <div style={{ fontSize: 11, color: '#64748b' }}>
                  PDF, JPG, PNG (max 10)
                </div>
              </div>

              {/* Camera Capture */}
              <div
                role="button"
                tabIndex={0}
                onClick={handleOpenCamera}
                onKeyDown={(e) => {
                  if ((e.key === 'Enter' || e.key === ' ') && !uploading) {
                    e.preventDefault();
                    handleOpenCamera();
                  }
                }}
                style={{
                  border: '1.5px dashed #cbd5e1',
                  backgroundColor: '#f8fafc',
                  borderRadius: 8,
                  padding: '16px 12px',
                  textAlign: 'center',
                  cursor: uploading || cameraStarting ? 'not-allowed' : 'pointer',
                  transition: 'all 0.15s ease',
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 5,
                }}
              >
                <span style={{ color: '#0284c7' }}><IconCamera /></span>
                <div style={{ fontSize: 12.5, fontWeight: 600, color: '#0f172a' }}>
                  {cameraStarting ? 'Opening camera...' : 'Capture Photo'}
                </div>
                <div style={{ fontSize: 11, color: '#64748b' }}>
                  Use camera / webcam
                </div>
              </div>
            </div>
          )}

          <input
            ref={fileInputRef}
            type="file"
            accept=".pdf,.jpg,.jpeg,.png"
            multiple
            style={{ display: 'none' }}
            onChange={(e) => {
              handleFilesSelect(e.target.files);
              e.target.value = '';
            }}
          />
          <input
            ref={cameraInputRef}
            type="file"
            accept="image/*"
            capture="environment"
            style={{ display: 'none' }}
            onChange={(e) => {
              handleFilesSelect(e.target.files);
              e.target.value = '';
            }}
          />

          {/* Selected Files List */}
          {selectedFiles.length > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6, maxHeight: 150, overflowY: 'auto' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11.5, color: '#475569', fontWeight: 600 }}>
                <span>{selectedFiles.length} file{selectedFiles.length === 1 ? '' : 's'} ready</span>
                <span>{formatBytes(selectedTotalBytes)}</span>
              </div>
              {selectedFiles.map((file, idx) => (
                <div
                  key={`${file.name}-${file.size}-${idx}`}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    padding: '6px 10px',
                    borderRadius: 6,
                    backgroundColor: '#f8fafc',
                    border: '1px solid #e2e8f0',
                  }}
                >
                  <div style={{ minWidth: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span
                      style={{
                        fontSize: 12.5,
                        fontWeight: 500,
                        color: '#0f172a',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                      title={file.name}
                    >
                      {file.name}
                    </span>
                    <span style={{ fontSize: 11, color: '#64748b', flexShrink: 0 }}>
                      ({formatBytes(file.size)})
                    </span>
                  </div>
                  <button
                    type="button"
                    disabled={uploading}
                    onClick={() => removeFile(idx)}
                    aria-label={`Remove ${file.name}`}
                    style={{
                      border: 'none',
                      background: 'transparent',
                      color: '#94a3b8',
                      cursor: uploading ? 'not-allowed' : 'pointer',
                      fontSize: 15,
                      lineHeight: 1,
                      padding: '0 4px',
                    }}
                  >
                    &times;
                  </button>
                </div>
              ))}
            </div>
          )}

          {/* Compulsory Document Type */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div>
              <label
                htmlFor="quick-upload-doc-type"
                style={{ display: 'block', fontSize: 12, fontWeight: 700, color: '#1e293b', marginBottom: 4 }}
              >
                Document Type <span style={{ color: '#e11d48' }}>*</span>
              </label>
              <select
                id="quick-upload-doc-type"
                value={selectedDocTypeId}
                disabled={loadingDocTypes || uploading}
                onChange={(e) => {
                  const val = e.target.value;
                  setSelectedDocTypeId(val);
                  const found = companyDocTypes.find((t) => String(t.id) === String(val));
                  if (found?.supports_invoice_subtype) {
                    setInvoiceType((prev) => prev || 'Tax Invoice');
                  } else {
                    setInvoiceType('');
                  }
                  if (val) setErrorMsg('');
                }}
                style={{
                  width: '100%',
                  padding: '8px 10px',
                  fontSize: 12.5,
                  fontWeight: 600,
                  color: selectedDocTypeId ? '#0f172a' : '#64748b',
                  backgroundColor: '#ffffff',
                  border: '1.5px solid #cbd5e1',
                  borderRadius: 6,
                  outline: 'none',
                }}
              >
                <option value="">
                  {loadingDocTypes ? 'Loading document types...' : '-- Choose Document Type * --'}
                </option>
                {companyDocTypes.map((type) => (
                  <option key={type.id} value={type.id}>
                    {type.name}
                  </option>
                ))}
              </select>
            </div>

            {selectedDocType?.supports_invoice_subtype && (
              <div>
                <label
                  htmlFor="quick-upload-invoice-type"
                  style={{ display: 'block', fontSize: 12, fontWeight: 700, color: '#1e293b', marginBottom: 4 }}
                >
                  GST / Invoice Subtype <span style={{ color: '#e11d48' }}>*</span>
                </label>
                <select
                  id="quick-upload-invoice-type"
                  value={invoiceType}
                  disabled={uploading}
                  onChange={(e) => {
                    setInvoiceType(e.target.value);
                    if (e.target.value) setErrorMsg('');
                  }}
                  style={{
                    width: '100%',
                    padding: '8px 10px',
                    fontSize: 12.5,
                    fontWeight: 600,
                    color: invoiceType ? '#0f172a' : '#64748b',
                    backgroundColor: '#ffffff',
                    border: '1.5px solid #cbd5e1',
                    borderRadius: 6,
                    outline: 'none',
                  }}
                >
                  {INVOICE_TYPES.map((type) => (
                    <option key={type} value={type}>
                      {type}
                    </option>
                  ))}
                </select>
              </div>
            )}
          </div>

          {/* Quota Warning */}
          {isBlockedByQuota && (
            <div style={{ fontSize: 12, color: '#b91c1c', backgroundColor: '#fef2f2', border: '1px solid #fecaca', padding: '8px 10px', borderRadius: 6 }}>
              Insufficient company storage quota for {selectedFiles.length === 1 ? 'this file' : 'these files'}. Free up Trash space before uploading.
            </div>
          )}

          {/* Error Banner */}
          {errorMsg && (
            <div style={{ fontSize: 12, color: '#b91c1c', backgroundColor: '#fef2f2', border: '1px solid #fecaca', padding: '8px 10px', borderRadius: 6 }}>
              {errorMsg}
            </div>
          )}

          {/* Inline Duplicate Confirmation */}
          {duplicateInfo && (
            <div style={{ fontSize: 12, color: '#92400e', backgroundColor: '#fffbeb', border: '1px solid #fde68a', padding: '10px 12px', borderRadius: 6 }}>
              <div style={{ fontWeight: 700, marginBottom: 4 }}>Duplicate File Detected</div>
              <div style={{ marginBottom: 8 }}>{duplicateInfo.message}</div>
              <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  disabled={uploading}
                  onClick={() => setDuplicateInfo(null)}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={uploading}
                  onClick={() => handleUpload(true)}
                >
                  {uploading ? 'Uploading...' : 'Upload Anyway'}
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Modal Footer */}
        <div
          style={{
            padding: '12px 18px',
            borderTop: '1px solid #e2e8f0',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 10,
            backgroundColor: '#f8fafc',
          }}
        >
          {onOpenFullUploader ? (
            <button
              type="button"
              disabled={uploading}
              onClick={() => onOpenFullUploader(folder)}
              style={{
                border: 'none',
                background: 'transparent',
                color: '#64748b',
                fontSize: 11.5,
                textDecoration: 'underline',
                cursor: uploading ? 'not-allowed' : 'pointer',
                padding: 0,
              }}
            >
              Open full uploader
            </button>
          ) : (
            <span />
          )}

          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={uploading}
              onClick={() => onClose?.()}
            >
              Cancel
            </button>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={uploading || selectedFiles.length === 0 || isBlockedByQuota}
              onClick={() => handleUpload(false)}
            >
              {uploading
                ? 'Uploading...'
                : `Upload ${selectedFiles.length > 0 ? `${selectedFiles.length} File${selectedFiles.length === 1 ? '' : 's'}` : ''}`.trim()}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
