import { useState, useRef, useEffect } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import StorageQuotaBar from '../components/StorageQuotaBar';
import FolderPicker from '../components/FolderPicker';
import { CreateFolderModal } from '../components/FolderManagementModals';
import { INVOICE_TYPES } from '../constants/invoiceTypes';
import { canManageFolders, isUploadableFolder } from '../utils/folderPermissions';

export { INVOICE_TYPES };

const ALLOWED_EXT = ['.jpg', '.jpeg', '.png', '.pdf'];
const MAX_FILE_SIZE = 20 * 1024 * 1024; // 20 MB
const MAX_BATCH_FILES = 10;

// SVG Icons
const IconUploadCloud = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="16 16 12 12 8 16"/><line x1="12" y1="12" x2="12" y2="21"/>
    <path d="M20.39 18.39A5 5 0 0 0 18 9h-1.26A8 8 0 1 0 3 16.3"/>
  </svg>
);
const IconCamera = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/>
    <circle cx="12" cy="13" r="4"/>
  </svg>
);
const IconCheck = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="20 6 9 17 4 12"/>
  </svg>
);
const IconAlert = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>
  </svg>
);
const IconFilePdf = () => (
  <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/>
  </svg>
);
const IconFileImg = () => (
  <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/>
  </svg>
);
const IconTrash = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/>
  </svg>
);

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export default function UploadPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { user, hasPermission } = useAuth();
  const isUploaderOnly = user?.role === 'UPLOADER' || (!hasPermission('document.upload') && hasPermission('document.upload_submit'));
  const [submissionNote, setSubmissionNote] = useState('');
  const [submissionReceipt, setSubmissionReceipt] = useState(null);
  const initialFolderParam = searchParams.get('folder_id');
  const parsedInitialFolderId = initialFolderParam && /^\d+$/.test(initialFolderParam) ? Number(initialFolderParam) : null;

  const [selectedFiles, setSelectedFiles] = useState([]);
  const [companyDocTypes, setCompanyDocTypes] = useState([]);
  const [loadingDocTypes, setLoadingDocTypes] = useState(true);
  const [selectedDocTypeId, setSelectedDocTypeId] = useState('');
  const [invoiceType, setInvoiceType] = useState('Tax Invoice');
  const [selectedFolderId, setSelectedFolderId] = useState(parsedInitialFolderId);
  const [selectedFolderObj, setSelectedFolderObj] = useState(null);
  const [branches, setBranches] = useState([]);
  const [showCreateFolderModal, setShowCreateFolderModal] = useState(false);
  const [showSaveLocationModal, setShowSaveLocationModal] = useState(false);
  const [folderPickerRefreshKey, setFolderPickerRefreshKey] = useState(0);
  const [folderWarning, setFolderWarning] = useState('');
  const [validationError, setValidationError] = useState('');
  const [hasAttemptedUpload, setHasAttemptedUpload] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [globalError, setGlobalError] = useState('');
  const [batchResults, setBatchResults] = useState(null);
  const [duplicateWarning, setDuplicateWarning] = useState(null);
  const [showDuplicateModal, setShowDuplicateModal] = useState(false);
  const [storageSummary, setStorageSummary] = useState(null);
  const fileInputRef = useRef(null);
  const cameraInputRef = useRef(null);
  const selectedFilesRef = useRef(null);
  const prevSelectedCountRef = useRef(0);

  useEffect(() => {
    const prev = prevSelectedCountRef.current;
    prevSelectedCountRef.current = selectedFiles.length;
    if (selectedFiles.length > prev && typeof window !== 'undefined' && window.innerWidth <= 768) {
      requestAnimationFrame(() => {
        selectedFilesRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    }
  }, [selectedFiles.length]);

  const selectedDocType = companyDocTypes.find((t) => String(t.id) === String(selectedDocTypeId)) || null;

  const loadStorageQuota = () => {
    api.getCompanyStorage().then(setStorageSummary).catch(() => {});
  };

  useEffect(() => {
    if (isUploaderOnly) {
      api.getUploadSubmissionDocumentTypes()
        .then((res) => setCompanyDocTypes(Array.isArray(res) ? res : []))
        .catch(() => setCompanyDocTypes([]))
        .finally(() => setLoadingDocTypes(false));
      return;
    }
    loadStorageQuota();
    api.getCompanyDocumentTypes('upload')
      .then((res) => {
        setCompanyDocTypes(Array.isArray(res) ? res : []);
      })
      .catch(() => {
        setCompanyDocTypes([]);
      })
      .finally(() => setLoadingDocTypes(false));

    if (user?.role === 'GLOBAL_ADMIN' || user?.role === 'ADMIN') {
      api.listCompanyBranches()
        .then((data) => {
          if (Array.isArray(data)) setBranches(data);
          else if (data?.items) setBranches(data.items);
        })
        .catch(() => {});
    }
  }, [user]);

  useEffect(() => {
    if (!parsedInitialFolderId) return;
    api.getFolderDetail(parsedInitialFolderId)
      .then((detail) => {
        if (detail && isUploadableFolder(user, detail)) {
          setSelectedFolderObj(detail);
          setSelectedFolderId(detail.id);
          setFolderWarning('');
        } else if (detail) {
          setSelectedFolderId(null);
          setSelectedFolderObj(null);
          setFolderWarning(`Folder "${detail.name}" belongs to a different branch than your upload branch. Choose an authorized folder before saving.`);
        }
      })
      .catch((err) => {
        setSelectedFolderId(null);
        setSelectedFolderObj(null);
        if (err?.status === 404 || err?.status === 403) {
          setFolderWarning('The selected folder is no longer available. Choose an authorized destination folder before uploading.');
        }
      });
  }, [parsedInitialFolderId, user]);

  const selectedTotalBytes = selectedFiles.reduce((acc, f) => acc + (f.size || 0), 0);
  const isBlockedByQuota = Boolean(
    storageSummary &&
      (storageSummary.is_over_quota ||
        (storageSummary.limit_bytes > 0 && selectedTotalBytes > storageSummary.remaining_bytes))
  );

  const handleFilesSelect = (fileList) => {
    setGlobalError('');
    setValidationError('');
    setDuplicateWarning(null);
    setShowDuplicateModal(false);
    if (!fileList || fileList.length === 0) return;

    const incoming = Array.from(fileList);
    const combined = [...selectedFiles];

    for (const f of incoming) {
      if (combined.length >= MAX_BATCH_FILES) {
        setGlobalError(`Maximum batch upload limit is ${MAX_BATCH_FILES} files.`);
        break;
      }
      const ext = '.' + f.name.split('.').pop().toLowerCase();
      if (!ALLOWED_EXT.includes(ext)) {
        setGlobalError(`File "${f.name}" has an unsupported format. Allowed: JPG, PNG, PDF.`);
        continue;
      }
      if (f.size > MAX_FILE_SIZE) {
        setGlobalError(`File "${f.name}" exceeds the 20 MB size limit.`);
        continue;
      }
      // Avoid duplicate selections in same form
      if (!combined.some(item => item.name === f.name && item.size === f.size)) {
        combined.push(f);
      }
    }

    setSelectedFiles(combined);
  };

  const removeFile = (index) => {
    const updated = selectedFiles.filter((_, i) => i !== index);
    setSelectedFiles(updated);
    if (updated.length === 0) {
      setDuplicateWarning(null);
      setShowDuplicateModal(false);
      setSelectedDocTypeId('');
      setInvoiceType('Tax Invoice');
      setValidationError('');
      setHasAttemptedUpload(false);
    }
  };

  const resetAll = () => {
    setSelectedFiles([]);
    setGlobalError('');
    setDuplicateWarning(null);
    setShowDuplicateModal(false);
    setBatchResults(null);
    setUploading(false);
    setSelectedDocTypeId('');
    setInvoiceType('Tax Invoice');
    setValidationError('');
    setHasAttemptedUpload(false);
    if (fileInputRef.current) fileInputRef.current.value = '';
    if (cameraInputRef.current) cameraInputRef.current.value = '';
  };

  const handleCancelDuplicate = () => {
    setShowDuplicateModal(false);
    setDuplicateWarning(null);
    setSelectedFiles([]);
    setGlobalError('');
    setValidationError('');
    setHasAttemptedUpload(false);
    if (fileInputRef.current) fileInputRef.current.value = '';
    if (cameraInputRef.current) cameraInputRef.current.value = '';
  };

  const handleUpload = async (allowDuplicate = false, overrideFolderId = null) => {
    const shouldAllowDuplicate = allowDuplicate === true;
    if (selectedFiles.length === 0) return;

    // Enforce explicit company document type selection
    if (!selectedDocType) {
      setHasAttemptedUpload(true);
      setValidationError('Document type is required. Please choose a document classification before uploading.');
      return;
    }

    const effectiveInvoiceType = selectedDocType.supports_invoice_subtype
      ? ((invoiceType || '').trim() || 'Tax Invoice')
      : null;

    if (selectedDocType.supports_invoice_subtype && !(invoiceType || '').trim()) {
      setHasAttemptedUpload(true);
      setValidationError('Invoice subtype is compulsory for invoice document types.');
      return;
    }

    const targetFolderId = overrideFolderId ?? selectedFolderId;
    if (!targetFolderId) {
      setHasAttemptedUpload(true);
      setValidationError('Save location (folder) is required. No file can be saved without choosing a folder.');
      setShowSaveLocationModal(true);
      return;
    }

    setValidationError('');
    setHasAttemptedUpload(false);
    setShowSaveLocationModal(false);

    setUploading(true);
    setGlobalError('');
    if (!shouldAllowDuplicate) {
      setDuplicateWarning(null);
    }
    setShowDuplicateModal(false);
    setBatchResults(null);

    try {
      if (selectedFiles.length === 1) {
        // Single file upload mode
        const doc = await api.uploadDocument(
          selectedFiles[0],
          shouldAllowDuplicate,
          effectiveInvoiceType,
          selectedDocType.id,
          targetFolderId
        );
        setBatchResults({
          total: 1,
          successful: 1,
          failed: 0,
          results: [{
            filename: selectedFiles[0].name,
            status: 'success',
            document: doc,
          }],
        });
        setDuplicateWarning(null);
      } else {
        // Multi-file batch upload mode
        const res = await api.uploadDocuments(
          selectedFiles,
          shouldAllowDuplicate,
          effectiveInvoiceType,
          selectedDocType.id,
          targetFolderId
        );
        setBatchResults(res);
        setDuplicateWarning(null);
      }
      loadStorageQuota();
    } catch (err) {
      loadStorageQuota();
      if (err.status === 409) {
        const errorMsg = err.message || 'Duplicate document: exact identical file already exists.';
        let docId = null;
        let filename = null;

        // Try extracting doc ID from response headers
        if (err.headers && typeof err.headers.get === 'function') {
          const headerId = err.headers.get('X-Duplicate-Document-Id');
          if (headerId) docId = headerId;
        }

        // Try parsing regex from error detail: "Document #492 '17905982699145377177312188690039 (1).jpg'"
        const idMatch = errorMsg.match(/Document #(\d+)/i);
        if (idMatch && !docId) {
          docId = idMatch[1];
        }
        const fileMatch = errorMsg.match(/'([^']+)'/);
        if (fileMatch) {
          filename = fileMatch[1];
        }

        const info = {
          docId,
          filename,
          message: errorMsg,
          attemptedFile: selectedFiles.length === 1 ? selectedFiles[0].name : `${selectedFiles.length} files`,
        };
        setDuplicateWarning(info);
        setShowDuplicateModal(true);
      } else if (err.status === 413) {
        setGlobalError(err.message || 'Storage quota exceeded for your company.');
      } else {
        setGlobalError(err.message || 'Upload failed. Please check your files and try again.');
      }
    } finally {
      setUploading(false);
    }
  };

  const handleDrop = (e) => {
    e.preventDefault();
    if (e.dataTransfer?.files) {
      handleFilesSelect(e.dataTransfer.files);
    }
  };

  const handleDragOver = (e) => e.preventDefault();

  const handleUploaderSubmit = async (e) => {
    e.preventDefault();
    if (!selectedFiles.length) {
      setValidationError('Please select a PDF, JPEG, or PNG file to submit.');
      return;
    }
    if (companyDocTypes.length > 0 && !selectedDocTypeId) {
      setValidationError('Please select a Document Type before submitting.');
      return;
    }
    setUploading(true);
    setGlobalError('');
    setSubmissionReceipt(null);
    try {
      const targetFile = selectedFiles[0];
      const res = await api.submitUploadForApproval(
        targetFile,
        submissionNote,
        selectedDocTypeId || null,
        selectedDocType?.supports_invoice_subtype ? invoiceType : ''
      );
      setSubmissionReceipt(res);
      setSelectedFiles([]);
      setSubmissionNote('');
      setSelectedDocTypeId('');
      setInvoiceType('Tax Invoice');
      if (fileInputRef.current) fileInputRef.current.value = '';
      if (cameraInputRef.current) cameraInputRef.current.value = '';
    } catch (err) {
      setGlobalError(err.message || 'Upload submission failed.');
    } finally {
      setUploading(false);
    }
  };

  if (isUploaderOnly) {
    const selectUploaderFile = (file) => {
      if (!file) return;
      setValidationError('');
      setGlobalError('');
      const ext = file.name.includes('.') ? file.name.slice(file.name.lastIndexOf('.')).toLowerCase() : '';
      if (!ALLOWED_EXT.includes(ext)) {
        setValidationError('Unsupported file type. Allowed: PDF, JPEG, PNG.');
        setSelectedFiles([]);
        return;
      }
      if (file.size > MAX_FILE_SIZE) {
        setValidationError('File exceeds maximum allowed size of 20 MB.');
        setSelectedFiles([]);
        return;
      }
      setSelectedFiles([file]);
    };

    return (
      <div className="page-content" style={{ maxWidth: '880px', margin: '0 auto' }}>
        <div className="page-header" style={{ marginBottom: '16px' }}>
          <div>
            <h2 className="page-title">Upload Documents</h2>
            <p style={{ margin: '4px 0 0', fontSize: '13px', color: '#64748b' }}>
              Submitted files are reviewed by your Branch Administrator before entering the document repository.
            </p>
          </div>
        </div>

        {submissionReceipt && (
          <div style={{ marginBottom: '16px', padding: '12px 16px', borderRadius: '10px', backgroundColor: '#f0fdf4', border: '1px solid #bbf7d0', color: '#166534', fontSize: '13.5px' }}>
            <div style={{ fontWeight: 700, marginBottom: '2px' }}>
              Submission #{submissionReceipt.id} Received — Pending Branch Administrator Approval
            </div>
            <div>
              <strong>{submissionReceipt.original_filename}</strong> ({formatBytes(submissionReceipt.file_size || 0)}) has been queued for review.
            </div>
          </div>
        )}

        {(validationError || globalError) && (
          <div style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', color: '#b91c1c', fontSize: '13px', fontWeight: 600 }}>
            {validationError || globalError}
          </div>
        )}

        <form onSubmit={handleUploaderSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '16px' }}>
            {/* Card 1: Drag & drop / browse local file */}
            <div
              onClick={() => fileInputRef.current?.click()}
              onDrop={(e) => {
                e.preventDefault();
                if (e.dataTransfer?.files?.[0]) selectUploaderFile(e.dataTransfer.files[0]);
              }}
              onDragOver={handleDragOver}
              style={{
                border: '2px dashed #cbd5e1',
                borderRadius: '12px',
                padding: '32px 20px',
                textAlign: 'center',
                cursor: 'pointer',
                backgroundColor: '#ffffff',
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                gap: '8px',
              }}
            >
              <input
                ref={fileInputRef}
                type="file"
                accept=".pdf,.jpg,.jpeg,.png"
                style={{ display: 'none' }}
                onChange={(e) => selectUploaderFile(e.target.files?.[0])}
              />
              <div style={{ width: '40px', height: '40px', borderRadius: '10px', backgroundColor: '#f1f5f9', color: '#475569', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                <IconUploadCloud />
              </div>
              <div style={{ fontWeight: 700, fontSize: '15px', color: '#0f172a' }}>
                Drop document here
              </div>
              <div style={{ fontSize: '12.5px', color: '#64748b' }}>
                or click to browse a file from your device
              </div>
              <span style={{ marginTop: '4px', padding: '3px 10px', borderRadius: '999px', backgroundColor: '#fef2f2', color: '#e11d48', fontSize: '11.5px', fontWeight: 700 }}>
                PDF · JPG · PNG (Max 20 MB)
              </span>
            </div>

            {/* Card 2: Camera capture */}
            <div
              onClick={() => cameraInputRef.current?.click()}
              style={{
                border: '2px dashed #cbd5e1',
                borderRadius: '12px',
                padding: '32px 20px',
                textAlign: 'center',
                cursor: 'pointer',
                backgroundColor: '#ffffff',
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                gap: '8px',
              }}
            >
              <input
                ref={cameraInputRef}
                type="file"
                accept="image/jpeg,image/png"
                capture="environment"
                style={{ display: 'none' }}
                onChange={(e) => selectUploaderFile(e.target.files?.[0])}
              />
              <div style={{ width: '40px', height: '40px', borderRadius: '10px', backgroundColor: '#f1f5f9', color: '#475569', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                <IconCamera />
              </div>
              <div style={{ fontWeight: 700, fontSize: '15px', color: '#0f172a' }}>
                Take a Photo
              </div>
              <div style={{ fontSize: '12.5px', color: '#64748b' }}>
                Use mobile camera or webcam to capture a document
              </div>
            </div>
          </div>

          {selectedFiles[0] && (
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '10px 14px', borderRadius: '8px', backgroundColor: '#ffffff', border: '1px solid #e2e8f0' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
                <span style={{ color: '#64748b' }}>
                  {selectedFiles[0].name.toLowerCase().endsWith('.pdf') ? <IconFilePdf /> : <IconFileImg />}
                </span>
                <div>
                  <div style={{ fontSize: '13.5px', fontWeight: 600, color: '#0f172a' }}>{selectedFiles[0].name}</div>
                  <div style={{ fontSize: '12px', color: '#64748b' }}>{formatBytes(selectedFiles[0].size)}</div>
                </div>
              </div>
              <button
                type="button"
                onClick={() => {
                  setSelectedFiles([]);
                  if (fileInputRef.current) fileInputRef.current.value = '';
                  if (cameraInputRef.current) cameraInputRef.current.value = '';
                }}
                style={{ background: 'none', border: 'none', color: '#ef4444', cursor: 'pointer', padding: '4px' }}
                title="Remove selected file"
              >
                <IconTrash />
              </button>
            </div>
          )}

          <div style={{ backgroundColor: '#ffffff', borderRadius: '10px', border: '1px solid #e2e8f0', padding: '16px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
            <div style={{ display: 'grid', gridTemplateColumns: selectedDocType?.supports_invoice_subtype ? 'repeat(auto-fit, minmax(220px, 1fr))' : '1fr', gap: '12px', alignItems: 'end' }}>
              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Document Type * <span style={{ color: '#e11d48' }}>(Required)</span>
                </label>
                <select
                  required={companyDocTypes.length > 0}
                  disabled={loadingDocTypes}
                  value={selectedDocTypeId}
                  onChange={(e) => {
                    setValidationError('');
                    setSelectedDocTypeId(e.target.value);
                  }}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '7px', border: '1px solid #cbd5e1', fontSize: '13px', backgroundColor: '#ffffff', boxSizing: 'border-box' }}
                >
                  <option value="">-- Choose Document Type (Required) * --</option>
                  {companyDocTypes.map((dt) => (
                    <option key={dt.id} value={dt.id}>{dt.name}</option>
                  ))}
                </select>
              </div>

              {selectedDocType?.supports_invoice_subtype && (
                <div>
                  <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                    Invoice Type
                  </label>
                  <select
                    value={invoiceType}
                    onChange={(e) => setInvoiceType(e.target.value)}
                    style={{ width: '100%', padding: '8px 10px', borderRadius: '7px', border: '1px solid #cbd5e1', fontSize: '13px', backgroundColor: '#ffffff', boxSizing: 'border-box' }}
                  >
                    {INVOICE_TYPES.map((t) => (
                      <option key={t} value={t}>{t}</option>
                    ))}
                  </select>
                </div>
              )}
            </div>

            <div>
              <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                Note for Branch Administrator (Optional)
              </label>
              <textarea
                rows={2}
                maxLength={500}
                placeholder="Optional context about this upload..."
                value={submissionNote}
                onChange={(e) => setSubmissionNote(e.target.value)}
                style={{ width: '100%', padding: '8px 10px', borderRadius: '7px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
              />
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
              <button
                type="submit"
                className="mobile-full-btn"
                disabled={uploading || selectedFiles.length === 0 || (companyDocTypes.length > 0 && !selectedDocTypeId)}
                style={{
                  padding: '10px 18px',
                  borderRadius: '8px',
                  border: 'none',
                  backgroundColor: '#ef233c',
                  color: '#ffffff',
                  fontSize: '13.5px',
                  fontWeight: 600,
                  cursor: uploading || selectedFiles.length === 0 || (companyDocTypes.length > 0 && !selectedDocTypeId) ? 'not-allowed' : 'pointer',
                  opacity: uploading || selectedFiles.length === 0 || (companyDocTypes.length > 0 && !selectedDocTypeId) ? 0.65 : 1,
                }}
              >
                {uploading ? 'Submitting...' : 'Submit for Branch Admin Approval'}
              </button>
            </div>
          </div>
        </form>
      </div>
    );
  }

  return (
    <div className="page-content">
      <div className="page-header">
        <div>
          <h2 className="page-title">Upload Documents</h2>
        </div>
        <button className="btn btn-secondary" onClick={() => navigate('/')}>Back</button>
      </div>

      <StorageQuotaBar summary={storageSummary} pendingBytes={selectedTotalBytes} showBreakdown />

      {batchResults ? (
        <div className="upload-results-card" style={{ background: '#fff', borderRadius: 8, padding: 24, border: '1px solid var(--border-color, #e2e8f0)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 16 }}>
            <div style={{
              width: 42, height: 42, borderRadius: '50%',
              background: batchResults.failed === 0 ? '#ecfdf5' : '#fef2f2',
              color: batchResults.failed === 0 ? '#10b981' : '#ef233c',
              display: 'flex', alignItems: 'center', justifyContent: 'center'
            }}>
              {batchResults.failed === 0 ? <IconCheck /> : <IconAlert />}
            </div>
            <div>
              <h3 style={{ margin: 0, fontSize: 18, fontWeight: 600 }}>
                {batchResults.failed === 0 ? 'Batch Upload Completed' : 'Batch Upload Completed with Warnings'}
              </h3>
              <p style={{ margin: 0, color: '#64748b', fontSize: 13 }}>
                {batchResults.successful} of {batchResults.total} documents uploaded and queued for processing.
              </p>
            </div>
          </div>

          <div className="result-items-list" style={{ marginTop: 16, display: 'flex', flexDirection: 'column', gap: 8 }}>
            {batchResults.results.map((item, idx) => (
              <div key={idx} style={{
                display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                padding: '12px 16px', borderRadius: 6,
                background: item.status === 'success' ? '#f8fafc' : '#fef2f2',
                border: `1px solid ${item.status === 'success' ? '#e2e8f0' : '#fecaca'}`,
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <span style={{ color: item.status === 'success' ? '#10b981' : '#ef4444' }}>
                    {item.status === 'success' ? '✓' : '✕'}
                  </span>
                  <span style={{ fontWeight: 500, fontSize: 14 }}>{item.filename}</span>
                </div>

                <div>
                  {item.status === 'success' ? (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span
                        style={{
                          fontSize: 11,
                          padding: '2px 7px',
                          borderRadius: 4,
                          background: item.document?.folder_id ? '#f0fdf4' : '#f1f5f9',
                          color: item.document?.folder_id ? '#166534' : '#475569',
                          border: item.document?.folder_id ? '1px solid #bbf7d0' : '1px solid #cbd5e1',
                        }}
                      >
                        {item.document?.folder_name ? `📁 ${item.document.folder_name}` : '🗂️ Unfiled'}
                      </span>
                      <button
                        className="btn btn-secondary btn-sm"
                        onClick={() => navigate(`/documents/${item.document.id}`)}
                      >
                        View Document #{item.document.id}
                      </button>
                    </div>
                  ) : (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <span style={{ color: '#ef4444', fontSize: 13 }}>
                        {item.error || item.error_code || 'Upload failed'}
                      </span>
                      {item.duplicate_document_id && (
                        <a
                          href={`/documents/${item.duplicate_document_id}`}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="btn btn-secondary btn-sm"
                          style={{
                            textDecoration: 'none',
                            padding: '3px 8px',
                            fontSize: 12,
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: 4,
                          }}
                        >
                          <span>Open Document #{item.duplicate_document_id}</span>
                          <span>↗</span>
                        </a>
                      )}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>

          <div style={{ marginTop: 24, display: 'flex', gap: 12 }}>
            <button
              className="btn btn-primary"
              onClick={() => navigate(selectedFolderId ? `/documents?folder_id=${selectedFolderId}` : '/documents')}
            >
              {selectedFolderId ? 'Open Destination Folder' : 'Go to Document List'}
            </button>
            <button className="btn btn-secondary" onClick={resetAll}>
              Upload More Files
            </button>
          </div>
        </div>
      ) : (
        <>
          <div className="upload-grid">
            {/* File drop zone */}
            <div
              className={`drop-zone ${selectedFiles.length > 0 ? 'drop-zone-active' : ''}`}
              onDrop={handleDrop}
              onDragOver={handleDragOver}
              onClick={() => fileInputRef.current?.click()}
              style={{ cursor: 'pointer' }}
            >
              <div className="drop-zone-icon"><IconUploadCloud /></div>
              <p className="drop-main">Drop documents here</p>
              <p className="drop-sub">or click to browse multiple files from your device</p>
              <span className="drop-types">PDF &middot; JPG &middot; PNG (Up to 10 files)</span>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".jpg,.jpeg,.png,.pdf"
                style={{ display: 'none' }}
                onChange={e => handleFilesSelect(e.target.files)}
              />
            </div>

            {/* Camera capture */}
            <div className="camera-zone" onClick={() => cameraInputRef.current?.click()}>
              <div className="camera-zone-icon"><IconCamera /></div>
              <p className="camera-main">Take a Photo</p>
              <p className="camera-sub">Use mobile camera or webcam to capture an invoice</p>
              <input
                ref={cameraInputRef}
                type="file"
                accept="image/*"
                capture="environment"
                style={{ display: 'none' }}
                onChange={e => handleFilesSelect(e.target.files)}
              />
            </div>
          </div>

          {/* Pre-selected Destination Folder badge only when navigated from an existing folder */}
          {(parsedInitialFolderId || selectedFolderId) && selectedFiles.length === 0 && (
            <div
              style={{
                marginTop: 14,
                background: '#f8fafc',
                borderRadius: 8,
                padding: '10px 14px',
                border: '1px solid #cbd5e1',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
                flexWrap: 'wrap',
              }}
            >
              <div style={{ fontSize: 12.5, color: '#334155' }}>
                Destination Folder:{' '}
                <strong>
                  {selectedFolderObj
                    ? `📁 ${selectedFolderObj.name} (${selectedFolderObj.branch_id === null ? 'Company-Wide' : selectedFolderObj.branch_name || `Branch #${selectedFolderObj.branch_id}`})`
                    : `📁 Folder #${selectedFolderId}`}
                </strong>
              </div>
              <span style={{ fontSize: 11.5, color: '#64748b' }}>You can confirm or change folder after picking files</span>
            </div>
          )}

          {folderWarning && (
            <div style={{ marginTop: 12, fontSize: 12, color: '#92400e', background: '#fffbeb', border: '1px solid #fde68a', padding: '8px 12px', borderRadius: 6 }}>
              {folderWarning}
            </div>
          )}

          {/* Selected files queue */}
          {selectedFiles.length > 0 && (
            <div ref={selectedFilesRef} className="selected-files-card" style={{ marginTop: 20, scrollMarginTop: 72, background: '#fff', borderRadius: 8, padding: 16, border: '1px solid #e2e8f0' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '4px 10px', marginBottom: 10 }}>
                <span style={{ fontWeight: 600, fontSize: 13.5 }}>
                  Selected Files ({selectedFiles.length} of {MAX_BATCH_FILES})
                </span>
                <span style={{ fontSize: 12, color: '#64748b' }}>
                  Total: {formatBytes(selectedFiles.reduce((acc, f) => acc + f.size, 0))}
                </span>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {selectedFiles.map((file, idx) => {
                  const isPdf = file.name.toLowerCase().endsWith('.pdf');
                  return (
                    <div key={idx} style={{
                      display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8,
                      padding: '9px 10px', borderRadius: 6, background: '#f8fafc', border: '1px solid #edf2f7',
                    }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flex: 1, minWidth: 0 }}>
                        <span style={{ color: '#64748b', flexShrink: 0, display: 'inline-flex' }}>{isPdf ? <IconFilePdf /> : <IconFileImg />}</span>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0, flex: 1 }}>
                          <span style={{ fontSize: 13.5, fontWeight: 600, color: '#0f172a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{file.name}</span>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                            <span style={{ fontSize: 11.5, color: '#64748b', whiteSpace: 'nowrap' }}>{formatBytes(file.size)}</span>
                            {invoiceType ? (
                              <span style={{ fontSize: 10.5, fontWeight: 600, color: '#b91c1c', background: '#fef2f2', border: '1px solid #fecaca', padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>
                                {invoiceType}
                              </span>
                            ) : (
                              <span style={{ fontSize: 10.5, fontWeight: 600, color: '#dc2626', background: '#fff1f2', border: '1px dashed #fca5a5', padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>
                                * Type Required
                              </span>
                            )}
                          </div>
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={(e) => { e.stopPropagation(); removeFile(idx); }}
                        style={{ border: 'none', background: 'transparent', color: '#94a3b8', cursor: 'pointer', padding: 4, flexShrink: 0 }}
                        title="Remove file"
                      >
                        <IconTrash />
                      </button>
                    </div>
                  );
                })}
              </div>

              {/* Mandatory Save Location (Destination Folder) — No file can be saved without a folder */}
              <div
                style={{
                  marginTop: 12,
                  padding: '10px 12px',
                  background: (!selectedFolderId && hasAttemptedUpload) ? '#fff1f2' : '#f8fafc',
                  borderRadius: 6,
                  border: (!selectedFolderId && hasAttemptedUpload) ? '1.5px solid #fda4af' : '1px solid #e2e8f0',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap', marginBottom: 8 }}>
                  <div>
                    <div
                      style={{
                        fontSize: 13,
                        fontWeight: 700,
                        color: (!selectedFolderId && hasAttemptedUpload) ? '#be123c' : '#1e293b',
                      }}
                    >
                      Save Location (Destination Folder) <span style={{ color: '#ef233c', fontWeight: 800 }}>* (Required)</span>
                    </div>
                    <div style={{ fontSize: 12, color: (!selectedFolderId && hasAttemptedUpload) ? '#e11d48' : '#475569', marginTop: 2 }}>
                      {selectedFolderObj ? (
                        <>
                          Saving to:{' '}
                          <strong>
                            📁 {selectedFolderObj.name} ({selectedFolderObj.branch_id === null ? 'Company-Wide' : selectedFolderObj.branch_name || `Branch #${selectedFolderObj.branch_id}`})
                          </strong>
                        </>
                      ) : selectedFolderId ? (
                        <>Saving to: <strong>📁 Folder #{selectedFolderId}</strong></>
                      ) : (
                        'Select the folder where these files will be saved (no file can be saved without a folder)'
                      )}
                    </div>
                  </div>
                  {canManageFolders(user, hasPermission) && (
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => setShowCreateFolderModal(true)}
                      disabled={uploading}
                      style={{ fontSize: 12, padding: '4px 10px' }}
                    >
                      + New Folder
                    </button>
                  )}
                </div>

                <FolderPicker
                  value={selectedFolderId}
                  refreshKey={folderPickerRefreshKey}
                  onChange={(folder) => {
                    if (folder) {
                      setSelectedFolderId(folder.id);
                      setSelectedFolderObj(folder);
                      setFolderWarning('');
                      setValidationError('');
                    }
                  }}
                  allowNullOption={false}
                  evaluateFolder={(folder) =>
                    isUploadableFolder(user, folder)
                      ? { allowed: true }
                      : { allowed: false, reason: 'Folder belongs to a different branch than your upload branch.' }
                  }
                  disabled={uploading}
                  emptyMessage="No uploadable folders available yet — create a folder first."
                  maxHeight={190}
                  ariaLabel="Upload save location folder picker"
                />
              </div>

              {/* Compulsory Company Document Type + Conditional GST Invoice Subtype */}
              <div
                style={{
                  marginTop: 14,
                  padding: '12px 16px',
                  background: (!selectedDocTypeId && hasAttemptedUpload) ? '#fff1f2' : '#f8fafc',
                  borderRadius: 6,
                  border: (!selectedDocTypeId && hasAttemptedUpload) ? '1.5px solid #fda4af' : '1px solid #e2e8f0',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 12,
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap' }}>
                  <div>
                    <label
                      htmlFor="document-type-compulsory"
                      style={{
                        display: 'block',
                        fontSize: 13,
                        fontWeight: 700,
                        color: (!selectedDocTypeId && hasAttemptedUpload) ? '#be123c' : '#1e293b',
                        marginBottom: 2,
                      }}
                    >
                      Document Type <span style={{ color: '#ef233c', fontWeight: 800 }}>* (Required)</span>
                    </label>
                    <span style={{ fontSize: 12, color: (!selectedDocTypeId && hasAttemptedUpload) ? '#e11d48' : '#64748b' }}>
                      {selectedDocType?.description || 'Choose your company document classification before uploading'}
                    </span>
                  </div>
                  <div style={{ minWidth: 240, flex: '0 1 300px' }}>
                    <select
                      id="document-type-compulsory"
                      value={selectedDocTypeId}
                      disabled={loadingDocTypes}
                      onChange={(e) => {
                        const val = e.target.value;
                        setSelectedDocTypeId(val);
                        const found = companyDocTypes.find((t) => String(t.id) === String(val));
                        if (found?.supports_invoice_subtype) {
                          setInvoiceType((prev) => prev || 'Tax Invoice');
                        } else {
                          setInvoiceType('');
                        }
                        if (val) setValidationError('');
                      }}
                      style={{
                        width: '100%',
                        padding: '8px 12px',
                        fontSize: 13,
                        fontWeight: 600,
                        color: selectedDocTypeId ? '#0f172a' : '#64748b',
                        background: '#ffffff',
                        border: (!selectedDocTypeId && hasAttemptedUpload) ? '2px solid #ef233c' : '1.5px solid #cbd5e1',
                        borderRadius: 6,
                        outline: 'none',
                        cursor: 'pointer',
                      }}
                    >
                      <option value="">{loadingDocTypes ? 'Loading document types...' : '-- Choose Document Type (Required) * --'}</option>
                      {companyDocTypes.map((type) => (
                        <option key={type.id} value={type.id}>
                          {type.name}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {selectedDocType?.supports_invoice_subtype && (
                  <div style={{
                    paddingTop: 10,
                    borderTop: '1px solid #e2e8f0',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 16,
                    flexWrap: 'wrap',
                  }}>
                    <div>
                      <label
                        htmlFor="invoice-type-compulsory"
                        style={{ display: 'block', fontSize: 12.5, fontWeight: 700, color: '#1e293b', marginBottom: 2 }}
                      >
                        GST / Invoice Subtype <span style={{ color: '#ef233c', fontWeight: 800 }}>*</span>
                      </label>
                      <span style={{ fontSize: 11.5, color: '#64748b' }}>
                        Specify the GST / tax invoice category for this upload
                      </span>
                    </div>
                    <div style={{ minWidth: 240, flex: '0 1 300px' }}>
                      <select
                        id="invoice-type-compulsory"
                        value={invoiceType}
                        onChange={(e) => {
                          setInvoiceType(e.target.value);
                          if (e.target.value) setValidationError('');
                        }}
                        style={{
                          width: '100%',
                          padding: '8px 12px',
                          fontSize: 13,
                          fontWeight: 600,
                          color: invoiceType ? '#0f172a' : '#64748b',
                          background: '#ffffff',
                          border: '1.5px solid #cbd5e1',
                          borderRadius: 6,
                          outline: 'none',
                          cursor: 'pointer',
                        }}
                      >
                        {INVOICE_TYPES.map((type) => (
                          <option key={type} value={type}>
                            {type}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                )}
              </div>

              {validationError && (
                <div
                  style={{
                    marginTop: 10,
                    padding: '8px 12px',
                    borderRadius: 6,
                    background: '#fef2f2',
                    border: '1px solid #fecaca',
                    color: '#b91c1c',
                    fontSize: 12,
                    fontWeight: 600,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                  }}
                >
                  <span>⚠️</span>
                  <span>{validationError}</span>
                </div>
              )}

              <div className="upload-actions" style={{ marginTop: 16, display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
                <button
                  className="btn btn-primary btn-lg"
                  onClick={() => handleUpload(false)}
                  disabled={uploading || isBlockedByQuota}
                  title={isBlockedByQuota ? 'Insufficient company storage quota' : undefined}
                >
                  {uploading
                    ? <><span className="spinner-sm" /> Processing &amp; Enqueueing&hellip;</>
                    : isBlockedByQuota
                    ? 'Storage Quota Exceeded'
                    : `Upload ${selectedFiles.length} File${selectedFiles.length !== 1 ? 's' : ''} & Start OCR`
                  }
                </button>
                <button className="btn btn-ghost" onClick={resetAll} disabled={uploading}>
                  Clear All
                </button>
              </div>
            </div>
          )}

          {globalError && (
            <div className="alert alert-error" style={{ marginTop: 16 }}>
              {globalError}
            </div>
          )}
        </>
      )}

      {/* "Save to Folder" Prompt Modal if user hits Upload without choosing a folder */}
      {showSaveLocationModal && (
        <div
          className="modal-overlay"
          style={{
            position: 'fixed',
            inset: 0,
            backgroundColor: 'rgba(15, 23, 42, 0.55)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 9998,
            padding: 20,
          }}
          onClick={() => setShowSaveLocationModal(false)}
        >
          <div
            style={{
              background: '#ffffff',
              borderRadius: 10,
              maxWidth: 480,
              width: '100%',
              padding: 20,
              boxShadow: '0 20px 25px -5px rgba(0,0,0,0.15)',
              border: '1px solid #e2e8f0',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
              <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
                Choose Folder to Save File{selectedFiles.length === 1 ? '' : 's'}
              </h3>
              {canManageFolders(user, hasPermission) && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => setShowCreateFolderModal(true)}
                  style={{ fontSize: 11.5, padding: '3px 9px' }}
                >
                  + New Folder
                </button>
              )}
            </div>
            <p style={{ margin: '0 0 12px 0', fontSize: 12.5, color: '#64748b' }}>
              Select a destination folder — no file can be saved without a folder.
            </p>

            <FolderPicker
              value={selectedFolderId}
              refreshKey={folderPickerRefreshKey}
              onChange={(folder) => {
                if (folder) {
                  setSelectedFolderId(folder.id);
                  setSelectedFolderObj(folder);
                  setValidationError('');
                }
              }}
              allowNullOption={false}
              evaluateFolder={(folder) =>
                isUploadableFolder(user, folder)
                  ? { allowed: true }
                  : { allowed: false, reason: 'Folder belongs to a different branch than your upload branch.' }
              }
              emptyMessage="No uploadable folders available yet — create a folder first."
              maxHeight={220}
              ariaLabel="Save location folder modal picker"
            />

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, marginTop: 16 }}>
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => setShowSaveLocationModal(false)}
              >
                Cancel
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={!selectedFolderId || uploading}
                onClick={() => handleUpload(false, selectedFolderId)}
              >
                Save to Folder &amp; Upload
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Inline Create Folder Modal inside Upload flow */}
      <CreateFolderModal
        isOpen={showCreateFolderModal}
        user={user}
        parentFolder={null}
        branches={branches}
        onClose={() => setShowCreateFolderModal(false)}
        onSuccess={(created) => {
          setShowCreateFolderModal(false);
          setFolderPickerRefreshKey((k) => k + 1);
          if (created && isUploadableFolder(user, created)) {
            setSelectedFolderId(created.id);
            setSelectedFolderObj(created);
            setValidationError('');
            setFolderWarning('');
          } else if (created) {
            setFolderWarning(`Created folder "${created.name}", but it belongs to a different branch than your upload branch.`);
          }
        }}
      />

      {/* Duplicate Confirmation Pop-up Modal */}
      {showDuplicateModal && duplicateWarning && (
        <div
          className="modal-overlay"
          style={{
            position: 'fixed',
            top: 0,
            left: 0,
            right: 0,
            bottom: 0,
            backgroundColor: 'rgba(15, 23, 42, 0.65)',
            backdropFilter: 'blur(3px)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 9999,
            padding: 20,
          }}
          onClick={handleCancelDuplicate}
        >
          <div
            className="modal-container"
            style={{
              background: '#ffffff',
              borderRadius: 12,
              maxWidth: 520,
              width: '100%',
              boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.15), 0 10px 10px -5px rgba(0, 0, 0, 0.04)',
              overflow: 'hidden',
              border: '1px solid #fecaca',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            {/* Modal Header */}
            <div
              style={{
                padding: '20px 24px',
                background: '#fff5f5',
                borderBottom: '1px solid #fee2e2',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <div
                  style={{
                    width: 36,
                    height: 36,
                    borderRadius: '50%',
                    background: '#ffffff',
                    border: '2px solid #ef233c',
                    color: '#ef233c',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  <IconAlert />
                </div>
                <div>
                  <h3 style={{ margin: 0, fontSize: 17, fontWeight: 700, color: '#991b1b' }}>
                    Duplicate Document Detected
                  </h3>
                  <p style={{ margin: '2px 0 0 0', fontSize: 13, color: '#b91c1c' }}>
                    Confirmation required before proceeding
                  </p>
                </div>
              </div>
              <button
                onClick={handleCancelDuplicate}
                style={{
                  background: 'transparent',
                  border: 'none',
                  fontSize: 22,
                  lineHeight: 1,
                  color: '#991b1b',
                  cursor: 'pointer',
                  padding: 4,
                }}
                aria-label="Close"
              >
                &times;
              </button>
            </div>

            {/* Modal Body */}
            <div style={{ padding: '24px 24px 20px 24px', background: '#ffffff' }}>
              <p style={{ margin: '0 0 16px 0', fontSize: 14, color: '#334155', lineHeight: 1.5 }}>
                An identical file with matching checksum fingerprint already exists in your company records.
              </p>

              {/* Existing file info card */}
              <div
                style={{
                  background: '#fef2f2',
                  border: '1px solid #fee2e2',
                  borderRadius: 8,
                  padding: '14px 16px',
                  marginBottom: 16,
                }}
              >
                <div style={{ fontSize: 11, fontWeight: 700, color: '#991b1b', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 8 }}>
                  Existing Document Reference
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontSize: 14 }}>
                  {duplicateWarning.docId && (
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <span style={{ color: '#475569' }}>Document ID:</span>
                      <span style={{ fontWeight: 600, color: '#0f172a' }}>#{duplicateWarning.docId}</span>
                    </div>
                  )}
                  {duplicateWarning.filename && (
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <span style={{ color: '#475569' }}>File Name:</span>
                      <span
                        style={{
                          fontWeight: 500,
                          color: '#0f172a',
                          maxWidth: 260,
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                        title={duplicateWarning.filename}
                      >
                        {duplicateWarning.filename}
                      </span>
                    </div>
                  )}
                  {duplicateWarning.docId && (
                    <div style={{ marginTop: 8, paddingTop: 8, borderTop: '1px dashed #fca5a5' }}>
                      <a
                        href={`/documents/${duplicateWarning.docId}`}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 6,
                          color: '#ef233c',
                          fontWeight: 600,
                          fontSize: 13,
                          textDecoration: 'none',
                        }}
                        onMouseOver={(e) => (e.currentTarget.style.textDecoration = 'underline')}
                        onMouseOut={(e) => (e.currentTarget.style.textDecoration = 'none')}
                      >
                        <span>Open &amp; Inspect Document #{duplicateWarning.docId} in New Tab</span>
                        <span style={{ fontSize: 14 }}>↗</span>
                      </a>
                    </div>
                  )}
                </div>
              </div>

              <p style={{ margin: 0, fontSize: 13, color: '#64748b', lineHeight: 1.5 }}>
                If this is a revision, duplicate invoice, or separate transaction requiring new OCR extraction, you can proceed to upload anyway.
              </p>
            </div>

            {/* Modal Actions */}
            <div
              style={{
                padding: '16px 24px',
                background: '#ffffff',
                borderTop: '1px solid #f1f5f9',
                display: 'flex',
                justifyContent: 'flex-end',
                gap: 12,
              }}
            >
              <button
                type="button"
                className="btn btn-secondary"
                onClick={handleCancelDuplicate}
                disabled={uploading}
              >
                Cancel
              </button>
              <button
                type="button"
                className="btn btn-primary"
                style={{
                  background: '#ef233c',
                  borderColor: '#dc2626',
                  color: '#ffffff',
                  fontWeight: 600,
                }}
                onClick={() => handleUpload(true)}
                disabled={uploading}
              >
                {uploading ? (
                  <><span className="spinner-sm" /> Processing &amp; Enqueueing&hellip;</>
                ) : (
                  'Upload Anyway & Start OCR'
                )}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
