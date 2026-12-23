// DMS Frontend API Client (Module 3)
const API_BASE = '';

/**
 * Custom error class preserving HTTP status and backend Request ID.
 */
export class ApiError extends Error {
  constructor(message, status, requestId = null, raw = null, headers = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.requestId = requestId;
    this.raw = raw;
    this.headers = headers;
  }
}

// In-memory token storage (Module 3 requirement: do not persist exclusively in localStorage)
let inMemoryAccessToken = null;

export const setAuthToken = (token) => {
  inMemoryAccessToken = token;
  if (token) {
    localStorage.setItem('dms_token', token);
  } else {
    localStorage.removeItem('dms_token');
  }
};

export const getAuthToken = () => {
  if (inMemoryAccessToken) return inMemoryAccessToken;
  const stored = typeof localStorage !== 'undefined' ? localStorage.getItem('dms_token') : null;
  if (stored) inMemoryAccessToken = stored;
  return inMemoryAccessToken;
};

function generateRequestId() {
  return `fe-${Date.now()}-${Math.random().toString(36).substring(2, 9)}`;
}

function getHeaders(isFormData = false) {
  const token = getAuthToken();
  const headers = {
    'X-Request-ID': generateRequestId(),
  };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  if (!isFormData) headers['Content-Type'] = 'application/json';
  return headers;
}

// ── Single-flight refresh token queue ────────────────────────────────────────
let isRefreshing = false;
let refreshSubscribers = [];

function subscribeTokenRefresh(callback) {
  refreshSubscribers.push(callback);
}

function onRefreshed(newAccessToken) {
  refreshSubscribers.forEach((cb) => cb(newAccessToken));
  refreshSubscribers = [];
}

function getLoginRedirectForCurrentPath() {
  if (typeof window === 'undefined') return '/login';
  const path = window.location.pathname;
  // Public onboarding, invitation, and password recovery pages must never redirect to login
  if (
    path.startsWith('/company/onboard') ||
    path.startsWith('/onboard') ||
    path.startsWith('/accept-invite') ||
    path.startsWith('/reset-password') ||
    path.startsWith('/forgot-password')
  ) {
    return null;
  }
  if (path.startsWith('/admin')) return '/admin/login';
  if (path.startsWith('/company')) return '/company/login';
  return '/login';
}

function sanitizeErrorMessage(detail, status) {
  if (!detail) {
    if (status === 400) return 'Invalid request. Please verify the submitted information.';
    if (status === 401) return 'Session expired or unauthorized. Please sign in again.';
    if (status === 403) return 'Permission denied: You do not have permission to perform this action.';
    if (status === 404) return 'The requested resource was not found.';
    if (status >= 500) return 'A server error occurred. Please try again later.';
    return 'An error occurred while processing your request.';
  }

  // Handle array of validation errors (e.g. FastAPI / Pydantic)
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          const msg = item.msg || '';
          if (
            msg.includes('model_attributes_type') ||
            msg.includes('valid dictionary or object') ||
            msg.includes('JSON decode error')
          ) {
            return 'Invalid input format';
          }
          const field = Array.isArray(item.loc) && item.loc.length > 0 ? item.loc[item.loc.length - 1] : null;
          if (field && field !== 'body') {
            const cleanFieldName = String(field).replace(/_/g, ' ');
            return `${cleanFieldName}: ${msg}`;
          }
          return msg;
        }
        return '';
      })
      .filter(Boolean);

    if (messages.length > 0) {
      return messages.join('. ');
    }
    return 'Invalid information provided. Please check the form fields.';
  }

  // Handle nested object
  if (typeof detail === 'object') {
    if (detail.message && typeof detail.message === 'string') {
      return sanitizeErrorMessage(detail.message, status);
    }
    if (detail.detail) {
      return sanitizeErrorMessage(detail.detail, status);
    }
    return sanitizeErrorMessage(null, status);
  }

  let str = String(detail).trim();

  // If string contains a JSON array or object, parse and re-sanitize
  if (str.startsWith('[') || str.startsWith('{')) {
    try {
      const parsed = JSON.parse(str);
      return sanitizeErrorMessage(parsed, status);
    } catch {
      // Not valid JSON, continue with string sanitization
    }
  }

  // Hide internal exceptions, stack traces, database and framework details
  if (
    str.includes('Traceback') ||
    str.includes('Internal Server Error') ||
    str.includes('psycopg2') ||
    str.includes('IntegrityError') ||
    str.includes('model_attributes_type') ||
    str.includes('syntax error') ||
    str.includes('FastAPI') ||
    str.includes('SQLAlchemy')
  ) {
    return 'A server error occurred. Please try again later.';
  }

  return str;
}

async function parseApiError(res, requestId) {
  let errorDetail = 'Request failed';
  let rawPayload = null;
  try {
    rawPayload = await res.json();
    if (rawPayload?.error?.detail) {
      errorDetail = sanitizeErrorMessage(rawPayload.error.detail, res.status);
    } else if (rawPayload?.detail) {
      errorDetail = sanitizeErrorMessage(rawPayload.detail, res.status);
    } else if (rawPayload?.message) {
      errorDetail = sanitizeErrorMessage(rawPayload.message, res.status);
    } else {
      errorDetail = sanitizeErrorMessage(null, res.status);
    }
  } catch {
    errorDetail = sanitizeErrorMessage(null, res.status);
  }
  return new ApiError(errorDetail, res.status, requestId, rawPayload, res.headers);
}

async function handleResponse(res) {
  if (!res.ok) {
    const requestId = res.headers?.get?.('X-Request-ID') || null;
    throw await parseApiError(res, requestId);
  }
  if (res.status === 204) return null;
  return res.json();
}

async function wrappedRawFetch(url, options = {}, retried = false) {
  const finalOptions = {
    ...options,
    credentials: 'include',
  };
  const res = await fetch(url, finalOptions);
  const requestId = res.headers.get('X-Request-ID');

  if (!res.ok) {
    const isAuthRoute =
      url?.includes('/api/auth/login') ||
      url?.includes('/api/auth/refresh');

    if (res.status === 401 && !isAuthRoute && !retried) {
      if (!isRefreshing) {
        isRefreshing = true;
        try {
          const refreshRes = await fetch(`${API_BASE}/api/auth/refresh`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Request-ID': generateRequestId(),
            },
            credentials: 'include',
          });

          if (refreshRes.ok) {
            const data = await refreshRes.json();
            setAuthToken(data.access_token);
            isRefreshing = false;
            onRefreshed(data.access_token);

            const retryHeaders = {
              ...(finalOptions.headers || {}),
              Authorization: `Bearer ${data.access_token}`,
            };
            return wrappedRawFetch(url, { ...finalOptions, headers: retryHeaders }, true);
          }
          throw new Error('Refresh failed');
        } catch {
          isRefreshing = false;
          onRefreshed(null);
          setAuthToken(null);
          localStorage.removeItem('dms_user');
          const redirectUrl = getLoginRedirectForCurrentPath();
          if (redirectUrl && typeof window !== 'undefined' && !window.location.pathname.includes('/login')) {
            window.location.href = redirectUrl;
          }
          throw await parseApiError(res, requestId);
        }
      } else {
        return new Promise((resolve, reject) => {
          subscribeTokenRefresh(async (newToken) => {
            if (!newToken) {
              reject(await parseApiError(res, requestId));
              return;
            }
            try {
              const retryHeaders = {
                ...(finalOptions.headers || {}),
                Authorization: `Bearer ${newToken}`,
              };
              resolve(await wrappedRawFetch(url, { ...finalOptions, headers: retryHeaders }, true));
            } catch (err) {
              reject(err);
            }
          });
        });
      }
    }

    throw await parseApiError(res, requestId);
  }

  return res;
}

async function wrappedFetch(url, options = {}) {
  const res = await wrappedRawFetch(url, options);
  return res.json();
}

export const api = {
  // ── Authentication ─────────────────────────────────────────────────────────
  login: async (email, password, portal = 'app') => {
    const res = await fetch(`${API_BASE}/api/auth/login`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
      body: JSON.stringify({ email, password, portal }),
    });
    const data = await handleResponse(res);
    if (data.access_token) {
      setAuthToken(data.access_token);
    }
    return data;
  },

  refresh: async () => {
    const res = await fetch(`${API_BASE}/api/auth/refresh`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
    });
    const data = await handleResponse(res);
    if (data.access_token) {
      setAuthToken(data.access_token);
    }
    return data;
  },

  logout: async () => {
    try {
      await fetch(`${API_BASE}/api/auth/logout`, {
        method: 'POST',
        headers: getHeaders(),
        credentials: 'include',
      });
    } finally {
      setAuthToken(null);
      localStorage.removeItem('dms_user');
    }
  },

  logoutAll: async () => {
    try {
      await fetch(`${API_BASE}/api/auth/logout-all`, {
        method: 'POST',
        headers: getHeaders(),
        credentials: 'include',
      });
    } finally {
      setAuthToken(null);
      localStorage.removeItem('dms_user');
    }
  },

  me: async () => {
    return wrappedFetch(`${API_BASE}/api/auth/me`, { headers: getHeaders() });
  },

  // ── User Invitations ───────────────────────────────────────────────────────
  inviteUser: async ({ email, branch_id, invited_role }) => {
    return wrappedFetch(`${API_BASE}/api/auth/invite`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ email, branch_id, invited_role }),
    });
  },

  acceptInvite: async ({ token, name, password }) => {
    const res = await fetch(`${API_BASE}/api/auth/invite/accept`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
      body: JSON.stringify({ token, name, password }),
    });
    return handleResponse(res);
  },

  // ── Password Reset & Change ────────────────────────────────────────────────
  requestPasswordReset: async ({ email, portal = 'app' }) => {
    const res = await fetch(`${API_BASE}/api/auth/password/reset-request`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
      body: JSON.stringify({ email, portal }),
    });
    return handleResponse(res);
  },

  resetPassword: async ({ token, new_password }) => {
    const res = await fetch(`${API_BASE}/api/auth/password/reset`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
      body: JSON.stringify({ token, new_password }),
    });
    return handleResponse(res);
  },

  changePassword: async ({ current_password, new_password }) => {
    return wrappedFetch(`${API_BASE}/api/auth/password/change`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ current_password, new_password }),
    });
  },

  // ── Documents ──────────────────────────────────────────────────────────────
  listDocuments: async (params = {}) => {
    const url = new URL(`${API_BASE}/api/documents`, window.location.origin);
    if (typeof params === 'string') {
      if (params) url.searchParams.set('search', params);
    } else if (params && typeof params === 'object') {
      if (params.search) url.searchParams.set('search', params.search);
      if (params.q) url.searchParams.set('search', params.q);
      if (params.page !== undefined) url.searchParams.set('page', params.page);
      if (params.pageSize !== undefined) url.searchParams.set('page_size', params.pageSize);
      if (params.status) url.searchParams.set('status', params.status);
      if (params.branchId) url.searchParams.set('branch_id', params.branchId);
      if (params.dateFrom) url.searchParams.set('date_from', params.dateFrom);
      if (params.dateTo) url.searchParams.set('date_to', params.dateTo);
      if (params.vendorName) url.searchParams.set('vendor_name', params.vendorName);
      if (params.invoiceNumber) url.searchParams.set('invoice_number', params.invoiceNumber);
      if (params.gstin) url.searchParams.set('gstin', params.gstin);
      if (params.amountMin) url.searchParams.set('amount_min', params.amountMin);
      if (params.amountMax) url.searchParams.set('amount_max', params.amountMax);
      if (params.documentType) url.searchParams.set('document_type', params.documentType);
      if (params.documentTypeId) url.searchParams.set('document_type_id', params.documentTypeId);
      if (params.invoiceType) url.searchParams.set('invoice_type', params.invoiceType);
      if (params.unfiledOnly) {
        url.searchParams.set('unfiled_only', 'true');
      } else if (params.folderId !== undefined && params.folderId !== null && params.folderId !== '') {
        url.searchParams.set('folder_id', String(params.folderId));
      }
      if (params.includeDeleted) url.searchParams.set('include_deleted', 'true');
      if (params.paginate) url.searchParams.set('paginate', 'true');
    }
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  searchDocuments: async (params = {}) => {
    const url = new URL(`${API_BASE}/api/documents/search`, window.location.origin);
    if (typeof params === 'string') {
      if (params) url.searchParams.set('q', params);
    } else if (params && typeof params === 'object') {
      if (params.q) url.searchParams.set('q', params.q);
      if (params.search) url.searchParams.set('q', params.search);
      if (params.dateFrom) url.searchParams.set('date_from', params.dateFrom);
      if (params.dateTo) url.searchParams.set('date_to', params.dateTo);
      if (params.vendorName) url.searchParams.set('vendor_name', params.vendorName);
      if (params.invoiceNumber) url.searchParams.set('invoice_number', params.invoiceNumber);
      if (params.gstin) url.searchParams.set('gstin', params.gstin);
      if (params.amountMin) url.searchParams.set('amount_min', params.amountMin);
      if (params.amountMax) url.searchParams.set('amount_max', params.amountMax);
      if (params.branchId) url.searchParams.set('branch_id', params.branchId);
      if (params.status) url.searchParams.set('status', params.status);
      if (params.documentType) url.searchParams.set('document_type', params.documentType);
      if (params.documentTypeId) url.searchParams.set('document_type_id', params.documentTypeId);
      if (params.invoiceType) url.searchParams.set('invoice_type', params.invoiceType);
      if (params.unfiledOnly) {
        url.searchParams.set('unfiled_only', 'true');
      } else if (params.folderId !== undefined && params.folderId !== null && params.folderId !== '') {
        url.searchParams.set('folder_id', String(params.folderId));
      }
      if (params.includeDeleted) url.searchParams.set('include_deleted', 'true');
      if (params.page !== undefined) url.searchParams.set('page', params.page);
      if (params.pageSize !== undefined) url.searchParams.set('page_size', params.pageSize);
    }
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getDocument: async (id) => {
    return wrappedFetch(`${API_BASE}/api/documents/${id}`, { headers: getHeaders() });
  },

  uploadDocument: async (file, allowDuplicate = false, invoiceType = null, documentTypeId = null, folderId = null) => {
    const formData = new FormData();
    formData.append('file', file);
    if (documentTypeId !== null && documentTypeId !== undefined && documentTypeId !== '') {
      formData.append('document_type_id', String(documentTypeId));
    }
    if (invoiceType) formData.append('invoice_type', invoiceType);
    if (folderId !== null && folderId !== undefined && folderId !== '') {
      formData.append('folder_id', String(folderId));
    }
    const query = allowDuplicate === true ? '?allow_duplicate=true' : '';
    return wrappedFetch(`${API_BASE}/api/documents${query}`, {
      method: 'POST',
      headers: getHeaders(true),
      body: formData,
    });
  },

  uploadDocuments: async (files, allowDuplicate = false, invoiceType = null, documentTypeId = null, folderId = null) => {
    const formData = new FormData();
    for (const f of files) {
      formData.append('files', f);
    }
    if (documentTypeId !== null && documentTypeId !== undefined && documentTypeId !== '') {
      formData.append('document_type_id', String(documentTypeId));
    }
    if (invoiceType) formData.append('invoice_type', invoiceType);
    if (folderId !== null && folderId !== undefined && folderId !== '') {
      formData.append('folder_id', String(folderId));
    }
    const query = allowDuplicate === true ? '?allow_duplicate=true' : '';
    return wrappedFetch(`${API_BASE}/api/documents/batch${query}`, {
      method: 'POST',
      headers: getHeaders(true),
      body: formData,
    });
  },

  // ── Track 2 Phase 2A/2B: Hierarchical Folders, Move & Logical Copy ────────
  listFolders: async ({ parentFolderId = undefined, rootOnly = false, branchId = undefined, scope = 'all', includeCounts = true } = {}) => {
    const url = new URL(`${API_BASE}/api/folders`, window.location.origin);
    if (parentFolderId !== undefined && parentFolderId !== null && parentFolderId !== '') {
      url.searchParams.set('parent_folder_id', String(parentFolderId));
    }
    if (rootOnly) url.searchParams.set('root_only', 'true');
    if (branchId !== undefined && branchId !== null && branchId !== '') {
      url.searchParams.set('branch_id', String(branchId));
    }
    if (scope && scope !== 'all') url.searchParams.set('scope', scope);
    if (includeCounts === false) url.searchParams.set('include_counts', 'false');
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getUnfiledSummary: async (branchId = undefined) => {
    const url = new URL(`${API_BASE}/api/folders/unfiled-summary`, window.location.origin);
    if (branchId !== undefined && branchId !== null && branchId !== '') {
      url.searchParams.set('branch_id', String(branchId));
    }
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getFolderDetail: async (folderId) => {
    return wrappedFetch(`${API_BASE}/api/folders/${folderId}`, { headers: getHeaders() });
  },

  createFolder: async ({ name, description = null, parentFolderId = null, branchId = undefined }) => {
    const payload = {
      name,
      description: description || null,
      parent_folder_id: parentFolderId !== null && parentFolderId !== undefined && parentFolderId !== '' ? Number(parentFolderId) : null,
    };
    if (branchId !== undefined) {
      payload.branch_id = branchId === null || branchId === '' ? null : Number(branchId);
    }
    return wrappedFetch(`${API_BASE}/api/folders`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  updateFolder: async (folderId, { name = undefined, description = undefined }) => {
    const payload = {};
    if (name !== undefined) payload.name = name;
    if (description !== undefined) payload.description = description;
    return wrappedFetch(`${API_BASE}/api/folders/${folderId}`, {
      method: 'PATCH',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  moveFolder: async (folderId, targetParentFolderId = null) => {
    return wrappedFetch(`${API_BASE}/api/folders/${folderId}/move`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        target_parent_folder_id: targetParentFolderId !== null && targetParentFolderId !== undefined && targetParentFolderId !== '' ? Number(targetParentFolderId) : null,
      }),
    });
  },

  copyFolder: async (folderId, { targetParentFolderId = null, newName = null, includeDocuments = false, confirmCrossBranch = false } = {}) => {
    const payload = {
      target_parent_folder_id: targetParentFolderId !== null && targetParentFolderId !== undefined && targetParentFolderId !== '' ? Number(targetParentFolderId) : null,
      include_documents: Boolean(includeDocuments),
      confirm_cross_branch: Boolean(confirmCrossBranch),
    };
    if (newName !== null && newName !== undefined && String(newName).trim() !== '') {
      payload.new_name = String(newName).trim();
    }
    return wrappedFetch(`${API_BASE}/api/folders/${folderId}/copy`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  deleteFolder: async (folderId) => {
    return wrappedFetch(`${API_BASE}/api/folders/${folderId}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  moveDocument: async (docId, targetFolderId = null) => {
    return wrappedFetch(`${API_BASE}/api/documents/${docId}/move`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        target_folder_id: targetFolderId !== null && targetFolderId !== undefined && targetFolderId !== '' ? Number(targetFolderId) : null,
      }),
    });
  },

  bulkMoveDocuments: async (documentIds, targetFolderId = null) => {
    return wrappedFetch(`${API_BASE}/api/documents/bulk-move`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        document_ids: documentIds.map((id) => Number(id)),
        target_folder_id: targetFolderId !== null && targetFolderId !== undefined && targetFolderId !== '' ? Number(targetFolderId) : null,
      }),
    });
  },

  copyDocument: async (docId, { targetFolderId = null, confirmCrossBranch = false, newFilename = null } = {}) => {
    const payload = {
      target_folder_id: targetFolderId !== null && targetFolderId !== undefined && targetFolderId !== '' ? Number(targetFolderId) : null,
      confirm_cross_branch: Boolean(confirmCrossBranch),
    };
    if (newFilename !== null && newFilename !== undefined && String(newFilename).trim() !== '') {
      payload.new_filename = String(newFilename).trim();
    }
    return wrappedFetch(`${API_BASE}/api/documents/${docId}/copy`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  updateDocumentClassification: async (docId, { documentTypeId, invoiceType = null }) => {
    return wrappedFetch(`${API_BASE}/api/documents/${docId}/classification`, {
      method: 'PATCH',
      headers: getHeaders(),
      body: JSON.stringify({
        document_type_id: Number(documentTypeId),
        invoice_type: invoiceType || null,
      }),
    });
  },

  // ── Track 1: Company-Specific Document Types & Global Default Templates ────
  getCompanyDocumentTypes: async (purpose = 'all') => {
    return wrappedFetch(`${API_BASE}/api/company/document-types?purpose=${encodeURIComponent(purpose)}`, {
      headers: getHeaders(),
    });
  },
  createCompanyDocumentType: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/company/document-types`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  updateCompanyDocumentType: async (typeId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/document-types/${typeId}`, {
      method: 'PATCH',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  toggleCompanyDocumentType: async (typeId, isActive) => {
    return wrappedFetch(`${API_BASE}/api/company/document-types/${typeId}/toggle`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ is_active: Boolean(isActive) }),
    });
  },
  deleteCompanyDocumentType: async (typeId) => {
    return wrappedFetch(`${API_BASE}/api/company/document-types/${typeId}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },
  getGlobalDocumentTypeTemplates: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/document-types/templates`, {
      headers: getHeaders(),
    });
  },
  createGlobalDocumentTypeTemplate: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/document-types/templates`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  updateGlobalDocumentTypeTemplate: async (templateId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/document-types/templates/${templateId}`, {
      method: 'PATCH',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  toggleGlobalDocumentTypeTemplate: async (templateId, isActive) => {
    return wrappedFetch(`${API_BASE}/api/admin/document-types/templates/${templateId}/toggle`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ is_active: Boolean(isActive) }),
    });
  },
  adminGetCompanyDocumentTypes: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/companies/${companyId}/document-types`, {
      headers: getHeaders(),
    });
  },

  reprocessDocument: async (id) => {
    return wrappedFetch(`${API_BASE}/api/documents/${id}/reprocess`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  deleteDocument: async (id) => {
    return wrappedFetch(`${API_BASE}/api/documents/${id}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  permanentlyDeleteDocument: async (id) => {
    return wrappedFetch(`${API_BASE}/api/documents/${id}/permanent`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  restoreDocument: async (id) => {
    return wrappedFetch(`${API_BASE}/api/documents/${id}/restore`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getFileUrl: (id, download = false) => {
    const token = getAuthToken();
    const tokenPart = token ? `token=${encodeURIComponent(token)}` : '';
    const dlPart = download ? 'download=true' : '';
    const query = [tokenPart, dlPart].filter(Boolean).join('&');
    return `${API_BASE}/api/documents/${id}/file${query ? `?${query}` : ''}`;
  },

  getThumbnailUrl: (id) => {
    const token = getAuthToken();
    return `${API_BASE}/api/documents/${id}/thumbnail${token ? `?token=${encodeURIComponent(token)}` : ''}`;
  },

  getInvoiceUrl: (docId) => {
    const token = getAuthToken();
    return `${API_BASE}/api/documents/${docId}/invoice.pdf${token ? `?token=${encodeURIComponent(token)}` : ''}`;
  },

  // ── Invoices ───────────────────────────────────────────────────────────────
  listInvoices: async (params = {}) => {
    const url = new URL(`${API_BASE}/api/invoices`, window.location.origin);
    if (typeof params === 'string') {
      if (params) url.searchParams.set('search', params);
    } else if (params && typeof params === 'object') {
      if (params.search) url.searchParams.set('search', params.search);
      if (params.kind) url.searchParams.set('kind', params.kind);
      if (params.status) url.searchParams.set('status', params.status);
      if (params.invoice_type && params.invoice_type !== 'all') url.searchParams.set('invoice_type', params.invoice_type);
      if (params.invoiceType && params.invoiceType !== 'all') url.searchParams.set('invoice_type', params.invoiceType);
      if (params.folder_id !== undefined && params.folder_id !== null && params.folder_id !== '') {
        url.searchParams.set('folder_id', String(params.folder_id));
      } else if (params.folderId !== undefined && params.folderId !== null && params.folderId !== '') {
        url.searchParams.set('folder_id', String(params.folderId));
      }
      if (params.unfiled) url.searchParams.set('unfiled', 'true');
      if (params.page) url.searchParams.set('page', params.page);
      if (params.limit) url.searchParams.set('limit', params.limit);
    }
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getInvoiceFolderSummary: async (params = {}) => {
    const url = new URL(`${API_BASE}/api/invoices/folder-summary`, window.location.origin);
    if (params.search) url.searchParams.set('search', params.search);
    if (params.kind) url.searchParams.set('kind', params.kind);
    if (params.status) url.searchParams.set('status', params.status);
    if (params.invoice_type && params.invoice_type !== 'all') url.searchParams.set('invoice_type', params.invoice_type);
    if (params.invoiceType && params.invoiceType !== 'all') url.searchParams.set('invoice_type', params.invoiceType);
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  moveInvoices: async (invoiceIds, targetFolderId = null) => {
    return wrappedFetch(`${API_BASE}/api/invoices/move`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        invoice_ids: invoiceIds,
        target_folder_id: targetFolderId,
      }),
    });
  },

  getInvoiceStats: async () => {
    return wrappedFetch(`${API_BASE}/api/invoices/stats`, { headers: getHeaders() });
  },

  getInvoice: async (id) => {
    return wrappedFetch(`${API_BASE}/api/invoices/${id}`, { headers: getHeaders() });
  },

  getDirectInvoicePdfUrl: (invoiceId, download = false) => {
    const token = getAuthToken();
    return `${API_BASE}/api/invoices/${invoiceId}/pdf?${download ? 'download=true&' : ''}${token ? `token=${encodeURIComponent(token)}` : ''}`;
  },

  // ── GST Registrations ───────────────────────────────────────────────────────
  listGstRegistrations: async () => {
    return wrappedFetch(`${API_BASE}/api/gst-registrations`, { headers: getHeaders() });
  },

  getGstRegistration: async (id) => {
    return wrappedFetch(`${API_BASE}/api/gst-registrations/${id}`, { headers: getHeaders() });
  },

  createGstRegistration: async (data) => {
    return wrappedFetch(`${API_BASE}/api/gst-registrations`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(data),
    });
  },

  updateGstRegistration: async (id, data) => {
    return wrappedFetch(`${API_BASE}/api/gst-registrations/${id}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(data),
    });
  },

  // ── Customers ───────────────────────────────────────────────────────────────
  listCustomers: async (search = '') => {
    const url = new URL(`${API_BASE}/api/customers`, window.location.origin);
    if (search) url.searchParams.set('search', search);
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getCustomer: async (id) => {
    return wrappedFetch(`${API_BASE}/api/customers/${id}`, { headers: getHeaders() });
  },

  createCustomer: async (data) => {
    return wrappedFetch(`${API_BASE}/api/customers`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(data),
    });
  },

  updateCustomer: async (id, data) => {
    return wrappedFetch(`${API_BASE}/api/customers/${id}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(data),
    });
  },

  addCustomerAddress: async (customerId, data) => {
    return wrappedFetch(`${API_BASE}/api/customers/${customerId}/addresses`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(data),
    });
  },

  // ── Outbound Sales Invoices ─────────────────────────────────────────────────
  previewSalesTax: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/preview-tax`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  listSalesInvoices: async (params = {}) => {
    const url = new URL(`${API_BASE}/api/sales-invoices`, window.location.origin);
    if (params.status) url.searchParams.set('status', params.status);
    if (params.branch_id) url.searchParams.set('branch_id', params.branch_id);
    if (params.customer_id) url.searchParams.set('customer_id', params.customer_id);
    if (params.financial_year) url.searchParams.set('financial_year', params.financial_year);
    if (params.search) url.searchParams.set('search', params.search);
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getSalesInvoice: async (id) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}`, { headers: getHeaders() });
  },

  createSalesInvoiceDraft: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  updateSalesInvoiceDraft: async (id, payload) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  discardSalesInvoiceDraft: async (id) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  submitSalesInvoice: async (id) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}/submit`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  approveSalesInvoice: async (id) => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}/approve`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  rejectSalesInvoice: async (id, reason = '') => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}/reject`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ notes: reason, reason }),
    });
  },

  cancelSalesInvoice: async (id, reason = '') => {
    return wrappedFetch(`${API_BASE}/api/sales-invoices/${id}/cancel`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ reason }),
    });
  },

  getSalesInvoicePdfUrl: (id, download = false) => {
    const token = getAuthToken();
    return `${API_BASE}/api/sales-invoices/${id}/pdf?${download ? 'download=true&' : ''}${token ? `token=${encodeURIComponent(token)}` : ''}`;
  },

  // ── Signature Management for Sales Invoices ────────────────────────────────
  uploadTemporarySignature: async (file) => {
    const formData = new FormData();
    formData.append('file', file);
    const token = getAuthToken();
    const headers = {};
    if (token) headers['Authorization'] = `Bearer ${token}`;
    const res = await fetch(`${API_BASE}/api/sales-invoices/signatures/temporary`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || err.message || `Upload failed with status ${res.status}`);
    }
    return res.json();
  },

  getDraftPreviewPageUrl: (invoiceId, page = 1) => {
    const token = getAuthToken();
    return `${API_BASE}/api/sales-invoices/drafts/${invoiceId}/preview-page?page=${page}${token ? `&token=${encodeURIComponent(token)}` : ''}`;
  },

  fetchDraftPreviewPageBlob: async (invoiceId, page = 1) => {
    const res = await wrappedRawFetch(`${API_BASE}/api/sales-invoices/drafts/${invoiceId}/preview-page?page=${page}`, {
      headers: getHeaders(),
    });
    const totalPages = parseInt(res.headers.get('X-Total-Pages') || '1', 10);
    const currentPage = parseInt(res.headers.get('X-Current-Page') || String(page), 10);
    const blob = await res.blob();
    const objectUrl = URL.createObjectURL(blob);
    return { objectUrl, totalPages, currentPage };
  },

  getSignatureImageUrl: (sigId) => {
    const token = getAuthToken();
    return `${API_BASE}/api/sales-invoices/signatures/${sigId}/image${token ? `?token=${encodeURIComponent(token)}` : ''}`;
  },

  getTemporarySignatureImageUrl: (tokenVal) => {
    const token = getAuthToken();
    return `${API_BASE}/api/sales-invoices/signatures/temp/${tokenVal}${token ? `?token=${encodeURIComponent(token)}` : ''}`;
  },

  // ── Supplier Invoice Copies (Versioning & Regeneration) ─────────────────────
  listDocumentCopies: async (documentId) => {
    return wrappedFetch(`${API_BASE}/api/documents/${documentId}/copies`, { headers: getHeaders() });
  },

  regenerateDocumentCopy: async (documentId) => {
    return wrappedFetch(`${API_BASE}/api/documents/${documentId}/copies/regenerate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getDocumentCopyPdfUrl: (documentId, copyVersion, download = false) => {
    const token = getAuthToken();
    return `${API_BASE}/api/documents/${documentId}/copies/${copyVersion}/pdf?${download ? 'download=true&' : ''}${token ? `token=${encodeURIComponent(token)}` : ''}`;
  },

  // ── Company Onboarding (Public Applicant Endpoints) ────────────────────────
  getOnboarding: async (token) => {
    return wrappedFetch(`${API_BASE}/api/onboarding/${encodeURIComponent(token)}`);
  },

  uploadOnboardingDocument: async (token, documentType, file) => {
    const formData = new FormData();
    formData.append('document_type', documentType);
    formData.append('file', file);
    const res = await fetch(`${API_BASE}/api/onboarding/${encodeURIComponent(token)}/upload-document`, {
      method: 'POST',
      body: formData,
    });
    return handleResponse(res);
  },

  getOnboardingDocumentUrl: (token, documentType) => {
    return `${API_BASE}/api/onboarding/${encodeURIComponent(token)}/documents/${encodeURIComponent(documentType)}`;
  },

  submitOnboarding: async (token, payload) => {
    const res = await fetch(`${API_BASE}/api/onboarding/${encodeURIComponent(token)}/submit`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      body: JSON.stringify(payload),
    });
    return handleResponse(res);
  },

  // ── Master Admin Portal Endpoints (require_platform) ───────────────────────
  initiateOnboarding: async ({ company_name, contact_name, contact_email }) => {
    return wrappedFetch(`${API_BASE}/api/admin/onboarding/initiate`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ company_name, contact_name, contact_email }),
    });
  },

  listOnboardings: async (status = null) => {
    const origin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost';
    const url = new URL(`${API_BASE}/api/admin/onboarding`, origin);
    if (status && status !== 'all') url.searchParams.set('status', status);
    return wrappedFetch(url.toString(), { headers: getHeaders() });
  },

  getOnboardingDetail: async (onboardingId) => {
    return wrappedFetch(`${API_BASE}/api/admin/onboarding/${onboardingId}`, {
      headers: getHeaders(),
    });
  },

  requestOnboardingChanges: async (onboardingId, comments) => {
    return wrappedFetch(`${API_BASE}/api/admin/onboarding/${onboardingId}/request-changes`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ comments }),
    });
  },

  rejectOnboarding: async (onboardingId, reason) => {
    return wrappedFetch(`${API_BASE}/api/admin/onboarding/${onboardingId}/reject`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ reason }),
    });
  },

  approveOnboarding: async (onboardingId) => {
    return wrappedFetch(`${API_BASE}/api/admin/onboarding/${onboardingId}/approve`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getAdminDocumentUrl: (onboardingId, documentType) => {
    const token = getAuthToken();
    return `${API_BASE}/api/admin/onboarding/${onboardingId}/documents/${encodeURIComponent(documentType)}${token ? `?token=${encodeURIComponent(token)}` : ''}`;
  },

  listAdminCompanies: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/companies`, {
      headers: getHeaders(),
    });
  },

  toggleCompanyStatus: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/companies/${companyId}/toggle-status`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getPlatformDashboard: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/dashboard`, {
      headers: getHeaders(),
    });
  },

  getCompanyDetail: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/companies/${companyId}`, {
      headers: getHeaders(),
    });
  },

  getCompanyOnboardingDossier: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/companies/${companyId}/onboarding`, {
      headers: getHeaders(),
    });
  },

  updateCompany: async (companyId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/companies/${companyId}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  getSystemSettings: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/settings`, {
      headers: getHeaders(),
    });
  },

  updateSystemSettings: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/settings`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  // ── Company Admin Endpoints (require_company) ─────────────────────────────
  getCompanyDashboard: async () => {
    return wrappedFetch(`${API_BASE}/api/company/dashboard`, {
      headers: getHeaders(),
    });
  },

  getCompanyProfile: async () => {
    return wrappedFetch(`${API_BASE}/api/company/profile`, {
      headers: getHeaders(),
    });
  },

  updateCompanyProfile: async (profileData) => {
    return wrappedFetch(`${API_BASE}/api/company/profile`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(profileData),
    });
  },

  uploadCompanyLogo: async (file) => {
    const formData = new FormData();
    formData.append('file', file);
    return wrappedFetch(`${API_BASE}/api/company/logo`, {
      method: 'POST',
      headers: getHeaders(true),
      body: formData,
    });
  },

  deleteCompanyLogo: async () => {
    return wrappedFetch(`${API_BASE}/api/company/logo`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  uploadMyAvatar: async (file) => {
    const formData = new FormData();
    formData.append('file', file);
    return wrappedFetch(`${API_BASE}/api/auth/me/avatar`, {
      method: 'POST',
      headers: getHeaders(true),
      body: formData,
    });
  },

  deleteMyAvatar: async () => {
    return wrappedFetch(`${API_BASE}/api/auth/me/avatar`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  listCompanyBranches: async () => {
    return wrappedFetch(`${API_BASE}/api/company/branches`, {
      headers: getHeaders(),
    });
  },

  createCompanyBranch: async (branchData) => {
    return wrappedFetch(`${API_BASE}/api/company/branches`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(branchData),
    });
  },

  getCompanyBranch: async (branchId) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}`, {
      headers: getHeaders(),
    });
  },

  updateCompanyBranch: async (branchId, branchData) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(branchData),
    });
  },

  deactivateCompanyBranch: async (branchId) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}/deactivate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  activateCompanyBranch: async (branchId) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}/activate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  toggleBranchStatus: async (branchId) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}/toggle-status`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getCompanyUsers: async (params = {}) => {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, val]) => {
      if (val !== undefined && val !== null && val !== '') {
        query.append(key, val);
      }
    });
    const qs = query.toString() ? `?${query.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/company/users${qs}`, {
      headers: getHeaders(),
    });
  },

  inviteCompanyUser: async (userData) => {
    return wrappedFetch(`${API_BASE}/api/company/users/invite`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(userData),
    });
  },

  getCompanyInvitations: async () => {
    return wrappedFetch(`${API_BASE}/api/company/invitations`, {
      headers: getHeaders(),
    });
  },

  resendCompanyInvitation: async (invitationId) => {
    return wrappedFetch(`${API_BASE}/api/company/invitations/${invitationId}/resend`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  revokeCompanyInvitation: async (invitationId) => {
    return wrappedFetch(`${API_BASE}/api/company/invitations/${invitationId}/revoke`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  updateCompanyUser: async (userId, userData) => {
    return wrappedFetch(`${API_BASE}/api/company/users/${userId}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(userData),
    });
  },

  deactivateCompanyUser: async (userId) => {
    return wrappedFetch(`${API_BASE}/api/company/users/${userId}/deactivate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  activateCompanyUser: async (userId) => {
    return wrappedFetch(`${API_BASE}/api/company/users/${userId}/activate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  forceLogoutCompanyUser: async (userId) => {
    return wrappedFetch(`${API_BASE}/api/company/users/${userId}/force-logout`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  // Direct admin MFA reset bypass removed in favor of Admin-Approved MFA Reset Workflow.

  getCompanyDocumentsArchive: async (params = {}) => {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, val]) => {
      if (val !== undefined && val !== null && val !== '') {
        query.append(key, val);
      }
    });
    const qs = query.toString() ? `?${query.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/company/documents${qs}`, {
      headers: getHeaders(),
    });
  },

  getCompanyAuditLogs: async (params = {}) => {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, val]) => {
      if (val !== undefined && val !== null && val !== '') {
        query.append(key, val);
      }
    });
    const qs = query.toString() ? `?${query.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/company/audit-logs${qs}`, {
      headers: getHeaders(),
    });
  },

  // ── Audit Logging (Module 5) ───────────────────────────────────────────────
  getAuditLogs: async (params = {}) => {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, val]) => {
      if (val !== undefined && val !== null && val !== '') {
        query.append(key, val);
      }
    });
    const qs = query.toString() ? `?${query.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/audit${qs}`, {
      headers: getHeaders(),
    });
  },

  getPlatformAuditLogs: async (params = {}) => {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, val]) => {
      if (val !== undefined && val !== null && val !== '') {
        query.append(key, val);
      }
    });
    const qs = query.toString() ? `?${query.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/admin/audit${qs}`, {
      headers: getHeaders(),
    });
  },

  // ── Multi-Factor Authentication (Module 6) ─────────────────────────────────
  mfaVerify: async (mfaPendingToken, code) => {
    const res = await fetch(`${API_BASE}/api/auth/mfa/verify`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
      body: JSON.stringify({ mfa_pending_token: mfaPendingToken, code }),
    });
    const data = await handleResponse(res);
    if (data.access_token) {
      setAuthToken(data.access_token);
    }
    return data;
  },

  mfaRecoveryVerify: async (mfaPendingToken, recoveryCode) => {
    const res = await fetch(`${API_BASE}/api/auth/mfa/recovery/verify`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-ID': generateRequestId(),
      },
      credentials: 'include',
      body: JSON.stringify({ mfa_pending_token: mfaPendingToken, recovery_code: recoveryCode }),
    });
    const data = await handleResponse(res);
    if (data.access_token) {
      setAuthToken(data.access_token);
    }
    return data;
  },

  mfaEnrollStart: async (enrollmentToken = null, regenerate = false) => {
    const headers = getHeaders();
    if (enrollmentToken) {
      headers['Authorization'] = `Bearer ${enrollmentToken}`;
    }
    const url = regenerate
      ? `${API_BASE}/api/auth/mfa/enroll/start?regenerate=true`
      : `${API_BASE}/api/auth/mfa/enroll/start`;
    return wrappedFetch(url, {
      method: 'POST',
      headers,
    });
  },

  mfaEnrollVerify: async (code, enrollmentToken = null) => {
    const token = enrollmentToken || getAuthToken();
    const headers = {
      'Content-Type': 'application/json',
      'X-Request-ID': generateRequestId(),
    };
    if (token) headers['Authorization'] = `Bearer ${token}`;
    const res = await fetch(`${API_BASE}/api/auth/mfa/enroll/verify`, {
      method: 'POST',
      headers,
      credentials: 'include',
      body: JSON.stringify({ code, enrollment_token: token }),
    });
    const data = await handleResponse(res);
    if (data.access_token) {
      setAuthToken(data.access_token);
    }
    return data;
  },

  mfaStatus: async () => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/status`, {
      headers: getHeaders(),
    });
  },

  mfaDisable: async (password, code) => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/disable`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ password, code }),
    });
  },

  mfaRegenerateRecovery: async ({ password, code }) => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/recovery/regenerate`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ password, code }),
    });
  },

  getCompanyMfaPolicy: async () => {
    return wrappedFetch(`${API_BASE}/api/company/security/mfa-policy`, {
      headers: getHeaders(),
    });
  },

  getCompanyRetention: async () => {
    return wrappedFetch(`${API_BASE}/api/company/retention`, {
      headers: getHeaders(),
    });
  },

  updateCompanyRetention: async (document_retention_days) => {
    return wrappedFetch(`${API_BASE}/api/company/retention`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify({ document_retention_days }),
    });
  },

  triggerRetentionSweep: async (dryRun = true, batchSize = 100, companyId = null) => {
    const params = new URLSearchParams({ dry_run: String(dryRun), batch_size: String(batchSize) });
    if (companyId) params.set('company_id', String(companyId));
    return wrappedFetch(`${API_BASE}/api/admin/retention/sweep?${params.toString()}`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getRetentionRuns: async (limit = 10) => {
    return wrappedFetch(`${API_BASE}/api/admin/retention/runs?limit=${limit}`, {
      headers: getHeaders(),
    });
  },

  updateCompanyMfaPolicy: async (payloadOrRequired, allowBranchMfaControl) => {
    let body = {};
    if (typeof payloadOrRequired === 'object' && payloadOrRequired !== null) {
      body = payloadOrRequired;
    } else {
      if (payloadOrRequired !== undefined) body.mfa_required_for_all = payloadOrRequired;
      if (allowBranchMfaControl !== undefined) body.allow_branch_mfa_control = allowBranchMfaControl;
    }
    return wrappedFetch(`${API_BASE}/api/company/security/mfa-policy`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(body),
    });
  },

  getBranchMfaPolicy: async (branchId) => {
    return wrappedFetch(`${API_BASE}/api/branch/${branchId}/security/mfa-policy`, {
      headers: getHeaders(),
    });
  },

  updateBranchMfaPolicy: async (branchId, mfaRequiredForAll) => {
    return wrappedFetch(`${API_BASE}/api/branch/${branchId}/security/mfa-policy`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ mfa_required_for_all: mfaRequiredForAll }),
    });
  },

  submitMfaResetRequest: async (preMfaToken, reason) => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/reset-request`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ pre_mfa_token: preMfaToken, reason }),
    });
  },

  getMfaResetStatus: async (preMfaToken) => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/reset-status`, {
      headers: {
        ...getHeaders(),
        Authorization: `Bearer ${preMfaToken}`,
      },
    });
  },

  verifyMfaResetEmail: async ({ token, password = null, mfaResetSessionToken = null }) => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/reset-verify-email`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        token,
        password,
        mfa_reset_session_token: mfaResetSessionToken,
      }),
    });
  },

  resendMfaResetEmail: async (mfaResetSessionToken) => {
    return wrappedFetch(`${API_BASE}/api/auth/mfa/reset-verify-email/resend`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ mfa_reset_session_token: mfaResetSessionToken }),
    });
  },

  getPlatformMfaPolicy: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/security/mfa-policy`, {
      headers: getHeaders(),
    });
  },

  updatePlatformMfaPolicy: async (policyUpdates) => {
    return wrappedFetch(`${API_BASE}/api/admin/security/mfa-policy`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(policyUpdates),
    });
  },

  verifySecurityCredentials: async (password, code = null) => {
    return wrappedFetch(`${API_BASE}/api/mfa/verify-credentials`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ password, code: code || null }),
    });
  },

  listMfaResetRequests: async (portalType = 'company', statusFilter = '') => {
    const prefix = portalType === 'platform' ? '/api/admin' : portalType === 'branch' ? '/api/branch' : '/api/company';
    const qs = statusFilter ? `?status=${encodeURIComponent(statusFilter)}` : '';
    return wrappedFetch(`${API_BASE}${prefix}/mfa-reset-requests${qs}`, {
      headers: getHeaders(),
    });
  },

  getMfaResetRequestDetail: async (portalType = 'company', requestId) => {
    const prefix = portalType === 'platform' ? '/api/admin' : portalType === 'branch' ? '/api/branch' : '/api/company';
    return wrappedFetch(`${API_BASE}${prefix}/mfa-reset-requests/${requestId}`, {
      headers: getHeaders(),
    });
  },

  approveMfaResetRequest: async (portalType = 'company', requestId, { totpCode, identityVerifiedConfirmed, adminNote = '' }) => {
    const prefix = portalType === 'platform' ? '/api/admin' : portalType === 'branch' ? '/api/branch' : '/api/company';
    return wrappedFetch(`${API_BASE}${prefix}/mfa-reset-requests/${requestId}/approve`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        totp_code: totpCode,
        identity_verified_confirmed: Boolean(identityVerifiedConfirmed),
        admin_note: adminNote || null,
      }),
    });
  },

  denyMfaResetRequest: async (portalType = 'company', requestId, denialNote = '') => {
    const prefix = portalType === 'platform' ? '/api/admin' : portalType === 'branch' ? '/api/branch' : '/api/company';
    return wrappedFetch(`${API_BASE}${prefix}/mfa-reset-requests/${requestId}/deny`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ denial_note: denialNote || null }),
    });
  },

  // ── Module 10: Multi-Provider AI Architecture (Master Admin Control) ───────
  // Platform AI Providers & Credentials (Master Admin)
  getPlatformAIProviders: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/providers`, { headers: getHeaders() });
  },
  createPlatformAIProvider: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/providers`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  updatePlatformAIProvider: async (providerKey, updates) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/providers/${providerKey}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(updates),
    });
  },
  getPlatformAICredentials: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/credentials`, { headers: getHeaders() });
  },
  savePlatformAICredential: async (providerKey, apiKey) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/credentials`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ provider_key: providerKey, api_key: apiKey }),
    });
  },
  deletePlatformAICredential: async (credentialId) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/credentials/${credentialId}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },
  testPlatformAIConnection: async (providerKey, model, apiKey = null) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/test-connection`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ provider_key: providerKey, model, api_key: apiKey }),
    });
  },

  // Platform AI Model Catalogue (Master Admin)
  getAICatalogueModels: async (params = {}) => {
    const query = new URLSearchParams(params).toString();
    return wrappedFetch(`${API_BASE}/api/admin/ai/models${query ? `?${query}` : ''}`, { headers: getHeaders() });
  },
  createAICatalogueModel: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/models`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  updateAICatalogueModel: async (modelId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/models/${modelId}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  deleteAICatalogueModel: async (modelId) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/models/${modelId}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  // Platform Company AI Model Assignments (Master Admin)
  getCompanyAssignmentsSummary: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/company-assignments`, { headers: getHeaders() });
  },
  getCompanyAssignmentsDetail: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/companies/${companyId}/assignments`, { headers: getHeaders() });
  },
  updateCompanyAssignments: async (companyId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/companies/${companyId}/assignments`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  deleteCompanyTaskAssignment: async (companyId, taskType) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/companies/${companyId}/assignments/${taskType}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  // Platform Company AI Requests Management (Master Admin)
  getPlatformAIRequests: async (params = {}) => {
    const query = new URLSearchParams(params).toString();
    return wrappedFetch(`${API_BASE}/api/admin/ai/requests${query ? `?${query}` : ''}`, { headers: getHeaders() });
  },
  approveCompanyAIRequest: async (requestId, payload = {}) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/requests/${requestId}/approve`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  rejectCompanyAIRequest: async (requestId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/requests/${requestId}/reject`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  // Platform AI Usage Overview (Master Admin)
  getPlatformAIUsageOverview: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/usage-overview`, { headers: getHeaders() });
  },
  getPlatformExchangeRate: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/exchange-rate`, { headers: getHeaders() });
  },
  updatePlatformExchangeRate: async (rate) => {
    return wrappedFetch(`${API_BASE}/api/admin/ai/exchange-rate`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify({ rate: Number(rate) }),
    });
  },

  // Company AI Information & Requests (Company Admin)
  getCompanyAIInfo: async () => {
    return wrappedFetch(`${API_BASE}/api/company/ai/info`, { headers: getHeaders() });
  },
  getCompanyAIRequests: async (params = {}) => {
    const query = new URLSearchParams(params).toString();
    return wrappedFetch(`${API_BASE}/api/company/ai/requests${query ? `?${query}` : ''}`, { headers: getHeaders() });
  },
  submitCompanyAIRequest: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/company/ai/requests`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  cancelCompanyAIRequest: async (requestId) => {
    return wrappedFetch(`${API_BASE}/api/company/ai/requests/${requestId}/cancel`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  // Company AI Settings & Consents
  getCompanyAISettings: async () => {
    return wrappedFetch(`${API_BASE}/api/company/ai/settings`, { headers: getHeaders() });
  },
  updateCompanyAISettings: async (settings) => {
    return wrappedFetch(`${API_BASE}/api/company/ai/settings`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(settings),
    });
  },
  grantCompanyAIConsent: async (providerKey, termsVersion = 'v1.0') => {
    return wrappedFetch(`${API_BASE}/api/company/ai/consent`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ provider_key: providerKey, consented_terms_version: termsVersion }),
    });
  },
  revokeCompanyAIConsent: async (providerKey) => {
    return wrappedFetch(`${API_BASE}/api/company/ai/consent/revoke`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ provider_key: providerKey }),
    });
  },
  getCompanyAICredentials: async () => {
    return wrappedFetch(`${API_BASE}/api/company/ai/credentials`, { headers: getHeaders() });
  },
  saveCompanyAICredential: async (providerKey, apiKey) => {
    return wrappedFetch(`${API_BASE}/api/company/ai/credentials`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ provider_key: providerKey, api_key: apiKey }),
    });
  },
  deleteCompanyAICredential: async (credentialId) => {
    return wrappedFetch(`${API_BASE}/api/company/ai/credentials/${credentialId}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },
  getCompanyAIUsage: async (params = {}) => {
    const query = new URLSearchParams(params).toString();
    return wrappedFetch(`${API_BASE}/api/company/ai/usage${query ? `?${query}` : ''}`, { headers: getHeaders() });
  },

  // Branch AI
  getBranchAIConfig: async (branchId) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}/ai/config`, { headers: getHeaders() });
  },
  updateBranchAIConfig: async (branchId, config) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}/ai/config`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(config),
    });
  },
  testBranchAIConnection: async (branchId, providerKey, model) => {
    return wrappedFetch(`${API_BASE}/api/company/branches/${branchId}/ai/test-connection`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ provider_key: providerKey, model }),
    });
  },

  // ── Module 11: Extraction Templates & Human Verification ─────────────
  getTemplates: async (params = {}) => {
    const query = new URLSearchParams(params).toString();
    return wrappedFetch(`${API_BASE}/api/company/templates${query ? `?${query}` : ''}`, { headers: getHeaders() });
  },
  getTemplate: async (id) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${id}`, { headers: getHeaders() });
  },
  createTemplate: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/company/templates`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  updateTemplate: async (id, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${id}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  deactivateTemplate: async (id) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${id}`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },
  getTemplateVersions: async (id) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${id}/versions`, { headers: getHeaders() });
  },
  getTemplateVersionDetail: async (templateId, versionId) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${templateId}/versions/${versionId}`, { headers: getHeaders() });
  },
  createTemplateDraftVersion: async (templateId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${templateId}/versions`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  publishTemplateVersion: async (templateId, versionId) => {
    return wrappedFetch(`${API_BASE}/api/company/templates/${templateId}/versions/${versionId}/publish`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  // Document Review & Verification
  getDocumentExtraction: async (documentId) => {
    return wrappedFetch(`${API_BASE}/api/documents/${documentId}/extraction`, { headers: getHeaders() });
  },
  saveExtractionCorrections: async (documentId, payload) => {
    return wrappedFetch(`${API_BASE}/api/documents/${documentId}/review/save`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  approveDocumentExtraction: async (documentId, payload = {}) => {
    return wrappedFetch(`${API_BASE}/api/documents/${documentId}/review/approve`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },
  getDocumentExtractionEdits: async (documentId) => {
    return wrappedFetch(`${API_BASE}/api/documents/${documentId}/edits`, { headers: getHeaders() });
  },

  // ── Module 14: Operational Dashboard & Usage Reporting ──────────────────────
  getDashboardCompany: async (params = {}) => {
    const q = new URLSearchParams();
    if (params.date_from) q.append('date_from', params.date_from);
    if (params.date_to) q.append('date_to', params.date_to);
    if (params.branch_id) q.append('branch_id', params.branch_id);
    const qs = q.toString() ? `?${q.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/dashboard/company${qs}`, { headers: getHeaders() });
  },

  getDashboardBranch: async (branchId, params = {}) => {
    const q = new URLSearchParams();
    if (params.date_from) q.append('date_from', params.date_from);
    if (params.date_to) q.append('date_to', params.date_to);
    const qs = q.toString() ? `?${q.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/dashboard/branch/${branchId}${qs}`, { headers: getHeaders() });
  },

  getDashboardAIUsage: async (params = {}) => {
    const q = new URLSearchParams();
    if (params.date_from) q.append('date_from', params.date_from);
    if (params.date_to) q.append('date_to', params.date_to);
    if (params.branch_id) q.append('branch_id', params.branch_id);
    const qs = q.toString() ? `?${q.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/dashboard/ai-usage${qs}`, { headers: getHeaders() });
  },

  getDashboardJobs: async (params = {}) => {
    const q = new URLSearchParams();
    if (params.status) q.append('status', params.status);
    if (params.scope) q.append('scope', params.scope);
    if (params.branch_id) q.append('branch_id', params.branch_id);
    if (params.page) q.append('page', params.page);
    if (params.page_size) q.append('page_size', params.page_size);
    const qs = q.toString() ? `?${q.toString()}` : '';
    return wrappedFetch(`${API_BASE}/api/dashboard/jobs${qs}`, { headers: getHeaders() });
  },

  downloadDashboardCsv: async (exportType, params = {}) => {
    const q = new URLSearchParams();
    q.append('export_type', exportType);
    if (params.date_from) q.append('date_from', params.date_from);
    if (params.date_to) q.append('date_to', params.date_to);
    if (params.branch_id) q.append('branch_id', params.branch_id);
    if (params.unfiled_only) {
      q.append('unfiled_only', 'true');
    } else if (params.folder_id !== undefined && params.folder_id !== null && params.folder_id !== '') {
      q.append('folder_id', String(params.folder_id));
    }
    const url = `${API_BASE}/api/dashboard/export/csv?${q.toString()}`;
    const extraHeaders = {};
    if (params.export_password) extraHeaders['X-Export-Password'] = String(params.export_password);
    if (params.totp_code) extraHeaders['X-TOTP-Code'] = String(params.totp_code).trim();
    return api.downloadBlobUrl(url, `${exportType}_export.csv`, extraHeaders);
  },

  downloadBlobUrl: async (url, fallbackFilename = 'download', extraHeaders = {}) => {
    const token = getAuthToken();
    const headers = { ...extraHeaders };
    if (token) headers['Authorization'] = `Bearer ${token}`;
    const resp = await wrappedRawFetch(url, { headers });
    const blob = await resp.blob();
    const downloadUrl = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = downloadUrl;
    const disposition = resp.headers.get('Content-Disposition') || '';
    const match = disposition.match(/filename="?([^"]+)"?/);
    a.download = match ? match[1] : fallbackFilename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.URL.revokeObjectURL(downloadUrl);
  },

  downloadDocumentOriginal: async (id, filename) => {
    return api.downloadBlobUrl(`${API_BASE}/api/documents/${id}/file?download=true`, filename || `document_${id}`);
  },

  downloadDocumentInvoicePdf: async (docId, filename) => {
    return api.downloadBlobUrl(`${API_BASE}/api/documents/${docId}/invoice.pdf?download=true`, filename || `invoice_${docId}.pdf`);
  },

  downloadDocumentCopyPdf: async (docId, version, filename) => {
    return api.downloadBlobUrl(`${API_BASE}/api/documents/${docId}/copies/${version}/pdf?download=true`, filename || `copy_v${version}.pdf`);
  },

  // ── Branch User Management API ─────────────────────────────────────────────
  getBranchAuthorizedBranches: async () => {
    return wrappedFetch(`${API_BASE}/api/branch/branches`, {
      headers: getHeaders(),
    });
  },

  getBranchUsers: async ({ page = 1, pageSize = 25, branchId = null, role = null, status = null, search = '' } = {}) => {
    const params = new URLSearchParams();
    params.set('page', page);
    params.set('page_size', pageSize);
    if (branchId) params.set('branch_id', branchId);
    if (role) params.set('role', role);
    if (status) params.set('status', status);
    if (search && search.trim()) params.set('search', search.trim());
    return wrappedFetch(`${API_BASE}/api/branch/users?${params.toString()}`, {
      headers: getHeaders(),
    });
  },

  inviteBranchUser: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/branch/users/invite`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  updateBranchUser: async (userId, payload) => {
    return wrappedFetch(`${API_BASE}/api/branch/users/${userId}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  deactivateBranchUser: async (userId) => {
    return wrappedFetch(`${API_BASE}/api/branch/users/${userId}/deactivate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  activateBranchUser: async (userId) => {
    return wrappedFetch(`${API_BASE}/api/branch/users/${userId}/activate`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  getBranchInvitations: async ({ branchId = null } = {}) => {
    const params = new URLSearchParams();
    if (branchId) params.set('branch_id', branchId);
    return wrappedFetch(`${API_BASE}/api/branch/invitations?${params.toString()}`, {
      headers: getHeaders(),
    });
  },

  resendBranchInvitation: async (invitationId) => {
    return wrappedFetch(`${API_BASE}/api/branch/invitations/${invitationId}/resend`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  revokeBranchInvitation: async (invitationId) => {
    return wrappedFetch(`${API_BASE}/api/branch/invitations/${invitationId}/revoke`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  // ── Centralized Storage Quota & Reconciliation API ─────────────────────────
  getCompanyStorage: async () => {
    return wrappedFetch(`${API_BASE}/api/company/storage`, {
      headers: getHeaders(),
    });
  },

  getCompanyStorageLedger: async (page = 1, pageSize = 50) => {
    return wrappedFetch(`${API_BASE}/api/company/storage/ledger?page=${page}&page_size=${pageSize}`, {
      headers: getHeaders(),
    });
  },

  getAdminStorageOverview: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/overview`, {
      headers: getHeaders(),
    });
  },

  getAdminStorageConfig: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/config`, {
      headers: getHeaders(),
    });
  },

  updateAdminStorageConfig: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/config`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  testAdminS3Connection: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/test-connection`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  switchAdminStorageBackend: async (targetBackend, confirmed = true, reason = '', password = '', totpCode = '') => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/switch-backend`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({
        target_backend: targetBackend,
        confirmed,
        reason,
        password,
        totp_code: totpCode || null,
      }),
    });
  },

  removeAdminS3Config: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/s3-config`, {
      method: 'DELETE',
      headers: getHeaders(),
    });
  },

  // ── Pending Upload Submissions (UPLOADER -> Branch Admin Approval) ───────
  getUploadSubmissionDocumentTypes: async () => {
    return wrappedFetch(`${API_BASE}/api/upload-submissions/document-types`, {
      headers: getHeaders(),
    });
  },

  submitUploadForApproval: async (file, notes = '', documentTypeId = null, invoiceType = '') => {
    const formData = new FormData();
    formData.append('file', file);
    if (notes && notes.trim()) {
      formData.append('notes', notes.trim());
    }
    if (documentTypeId) {
      formData.append('document_type_id', String(documentTypeId));
    }
    if (invoiceType && invoiceType.trim()) {
      formData.append('invoice_type', invoiceType.trim());
    }
    return wrappedFetch(`${API_BASE}/api/upload-submissions`, {
      method: 'POST',
      headers: getHeaders(true),
      body: formData,
    });
  },

  listPendingUploadSubmissions: async (statusFilter = 'PENDING_APPROVAL') => {
    const qs = statusFilter ? `?status=${encodeURIComponent(statusFilter)}` : '';
    return wrappedFetch(`${API_BASE}/api/upload-submissions${qs}`, {
      headers: getHeaders(),
    });
  },

  previewUploadSubmissionBlob: async (submissionId) => {
    const res = await fetch(`${API_BASE}/api/upload-submissions/${submissionId}/preview`, {
      headers: getHeaders(true),
      credentials: 'include',
    });
    if (!res.ok) {
      let msg = `Failed to load preview (${res.status})`;
      try {
        const err = await res.json();
        if (err?.detail) msg = err.detail;
      } catch {}
      throw new Error(msg);
    }
    return res.blob();
  },

  approveUploadSubmission: async (submissionId) => {
    return wrappedFetch(`${API_BASE}/api/upload-submissions/${submissionId}/approve`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  rejectUploadSubmission: async (submissionId, reason) => {
    return wrappedFetch(`${API_BASE}/api/upload-submissions/${submissionId}/reject`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify({ reason }),
    });
  },

  getAdminCompanyStorage: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/companies/${companyId}/storage`, {
      headers: getHeaders(),
    });
  },

  triggerStorageBackfill: async (companyId = null, activate = true) => {
    const q = new URLSearchParams();
    if (companyId) q.set('company_id', companyId);
    q.set('activate', activate ? 'true' : 'false');
    return wrappedFetch(`${API_BASE}/api/admin/storage/backfill?${q.toString()}`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  triggerStorageReconcile: async (companyId = null) => {
    const q = companyId ? `?company_id=${companyId}` : '';
    return wrappedFetch(`${API_BASE}/api/admin/storage/reconcile${q}`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  cleanupLegacyReplicas: async (companyId = null) => {
    const q = companyId ? `?company_id=${companyId}` : '';
    return wrappedFetch(`${API_BASE}/api/admin/storage/cleanup-legacy-replicas${q}`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  restoreMissingStorageObject: async (storageObjectId, force = false) => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/objects/${storageObjectId}/restore-missing?force=${force ? 'true' : 'false'}`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  purgeExpiredTrash: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/purge-expired-trash`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  listReconciliationItems: async ({ statusFilter = 'open', discrepancyType = '', companyId = null } = {}) => {
    const q = new URLSearchParams();
    if (statusFilter) q.set('status_filter', statusFilter);
    if (discrepancyType) q.set('discrepancy_type', discrepancyType);
    if (companyId) q.set('company_id', companyId);
    return wrappedFetch(`${API_BASE}/api/admin/storage/reconciliation-items?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  ignoreReconciliationItem: async (itemId) => {
    return wrappedFetch(`${API_BASE}/api/admin/storage/reconciliation-items/${itemId}/ignore`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },

  // ── Dynamic RBAC — Master Admin ───────────────────────────────────────────
  getAdminRbacPermissions: async () => {
    return wrappedFetch(`${API_BASE}/api/admin/rbac/permissions`, {
      headers: getHeaders(),
    });
  },

  getAdminCompanyRoles: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/rbac/companies/${companyId}/roles`, {
      headers: getHeaders(),
    });
  },

  createAdminRbacRole: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/rbac/roles`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  getCompanyAdminPolicy: async (companyId) => {
    return wrappedFetch(`${API_BASE}/api/admin/rbac/companies/${companyId}/admin-policy`, {
      headers: getHeaders(),
    });
  },

  updateCompanyAdminPolicy: async (companyId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/rbac/companies/${companyId}/admin-policy`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  masterAdminApproveRoleRequest: async (companyId, requestId, payload) => {
    return wrappedFetch(`${API_BASE}/api/admin/rbac/companies/${companyId}/role-requests/${requestId}/approve`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  listAdminRoleRequests: async ({ companyId = '', status = 'pending_review', page = 1, pageSize = 25 } = {}) => {
    const q = new URLSearchParams();
    if (companyId) q.set('company_id', String(companyId));
    if (status) q.set('status', status);
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    return wrappedFetch(`${API_BASE}/api/admin/rbac/role-requests?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  // ── Dynamic RBAC — Company Admin ──────────────────────────────────────────
  getCompanyRbacPermissions: async () => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/permissions`, {
      headers: getHeaders(),
    });
  },

  listCompanyRbacRoles: async ({ includeRetired = false, page = 1, pageSize = 50 } = {}) => {
    const q = new URLSearchParams();
    q.set('include_retired', includeRetired ? 'true' : 'false');
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    return wrappedFetch(`${API_BASE}/api/company/rbac/roles?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  getCompanyRbacRoleDetail: async (roleId, { page = 1, pageSize = 50 } = {}) => {
    const q = new URLSearchParams();
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    return wrappedFetch(`${API_BASE}/api/company/rbac/roles/${roleId}?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  createCompanyRbacRole: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/roles`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  updateCompanyRbacRole: async (roleId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/roles/${roleId}`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  retireCompanyRbacRole: async (roleId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/roles/${roleId}/retire`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  listCompanyRbacUsers: async ({
    page = 1,
    pageSize = 25,
    search = '',
    status = '',
    branchId = '',
    roleId = '',
    missingAssignmentOnly = false,
  } = {}) => {
    const q = new URLSearchParams();
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    if (search && search.trim()) q.set('search', search.trim());
    if (status) q.set('status', status);
    if (branchId) q.set('branch_id', String(branchId));
    if (roleId) q.set('role_id', String(roleId));
    if (missingAssignmentOnly) q.set('missing_assignment_only', 'true');
    return wrappedFetch(`${API_BASE}/api/company/rbac/users?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  assignCompanyUserRole: async (userId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/users/${userId}/role`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  revokeCompanyUserRole: async (userId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/users/${userId}/revoke`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  listCompanyRoleRequests: async ({ status = '', page = 1, pageSize = 50 } = {}) => {
    const q = new URLSearchParams();
    if (status) q.set('status', status);
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    return wrappedFetch(`${API_BASE}/api/company/rbac/role-requests?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  approveCompanyRoleRequest: async (requestId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/role-requests/${requestId}/approve`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  rejectCompanyRoleRequest: async (requestId, payload) => {
    return wrappedFetch(`${API_BASE}/api/company/rbac/role-requests/${requestId}/reject`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  // ── Dynamic RBAC — Branch Admin ───────────────────────────────────────────
  listBranchRbacUsers: async ({ page = 1, pageSize = 25, branchId = '', search = '', status = '' } = {}) => {
    const q = new URLSearchParams();
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    if (branchId) q.set('branch_id', String(branchId));
    if (search && search.trim()) q.set('search', search.trim());
    if (status) q.set('status', status);
    return wrappedFetch(`${API_BASE}/api/branch/rbac/users?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  getBranchRbacPermissions: async (branchId = '') => {
    const q = new URLSearchParams();
    if (branchId) q.set('branch_id', String(branchId));
    const qs = q.toString();
    return wrappedFetch(`${API_BASE}/api/branch/rbac/permissions${qs ? `?${qs}` : ''}`, {
      headers: getHeaders(),
    });
  },

  listBranchUploaders: async ({ page = 1, pageSize = 50 } = {}) => {
    const q = new URLSearchParams();
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    return wrappedFetch(`${API_BASE}/api/branch/rbac/uploaders?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  assignBranchUploader: async (userId, payload) => {
    return wrappedFetch(`${API_BASE}/api/branch/rbac/users/${userId}/uploader`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  assignBranchStandardRole: async (userId, payload) => {
    return wrappedFetch(`${API_BASE}/api/branch/rbac/users/${userId}/standard-role`, {
      method: 'PUT',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  revokeBranchUploader: async (userId, payload) => {
    return wrappedFetch(`${API_BASE}/api/branch/rbac/users/${userId}/uploader/revoke`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  submitBranchRoleRequest: async (payload) => {
    return wrappedFetch(`${API_BASE}/api/branch/rbac/role-requests`, {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(payload),
    });
  },

  listBranchRoleRequests: async ({ page = 1, pageSize = 50 } = {}) => {
    const q = new URLSearchParams();
    q.set('page', String(page));
    q.set('page_size', String(pageSize));
    return wrappedFetch(`${API_BASE}/api/branch/rbac/role-requests?${q.toString()}`, {
      headers: getHeaders(),
    });
  },

  withdrawBranchRoleRequest: async (requestId) => {
    return wrappedFetch(`${API_BASE}/api/branch/rbac/role-requests/${requestId}/withdraw`, {
      method: 'POST',
      headers: getHeaders(),
    });
  },
};
