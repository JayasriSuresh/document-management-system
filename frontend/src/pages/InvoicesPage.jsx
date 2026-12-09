import { useState, useEffect, useCallback, useMemo } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import FolderSidebar from '../components/FolderSidebar';
import {
  CreateFolderModal,
  RenameFolderModal,
  MoveFolderModal,
  CopyFolderModal,
  DeleteFolderModal,
} from '../components/FolderManagementModals';
import { MoveInvoicesModal } from '../components/DocumentOrganizeModals';
import { INVOICE_TYPES } from '../constants/invoiceTypes';
import {
  canViewFolders,
  canManageFolders,
  canManageSpecificFolder,
  canCopySpecificFolder,
  canMoveDocuments,
  isFolderVisiblyEmpty,
  isMasterAdmin,
} from '../utils/folderPermissions';

export { INVOICE_TYPES };

function formatCurrency(amount, currency = 'INR') {
  if (amount === undefined || amount === null || amount === '') return '—';
  const num = parseFloat(String(amount).replace(/[^0-9.-]+/g, ''));
  if (isNaN(num)) return String(amount);
  return new Intl.NumberFormat('en-IN', {
    style: 'currency',
    currency: currency || 'INR',
    maximumFractionDigits: 2,
  }).format(num);
}

function formatDate(isoStr) {
  if (!isoStr) return '—';
  try {
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return isoStr;
    return d.toLocaleDateString('en-IN', {
      day: '2-digit', month: 'short', year: 'numeric',
    });
  } catch {
    return isoStr;
  }
}

function formatFolderInvoiceSummary(folder, childList = null, invoiceCountsByFolder = {}) {
  const invCount = Number(invoiceCountsByFolder?.[folder?.id] ?? 0);
  const subCount = Math.max(
    Number(folder?.child_folder_count || 0),
    Array.isArray(childList) ? childList.length : 0
  );
  if (subCount > 0 && invCount > 0) {
    return `${subCount} subfolder${subCount === 1 ? '' : 's'}, ${invCount} invoice${invCount === 1 ? '' : 's'}`;
  }
  if (subCount > 0) {
    return `${subCount} subfolder${subCount === 1 ? '' : 's'}`;
  }
  return `${invCount} invoice${invCount === 1 ? '' : 's'}`;
}

function isInvoiceFolderEmpty(folder, childList = null, invoiceCountsByFolder = {}) {
  if (!folder) return false;
  const invCount = Number(invoiceCountsByFolder?.[folder.id] ?? 0);
  return isFolderVisiblyEmpty(folder, childList) && invCount === 0;
}

// Explorer SVG Icons (matching DocumentsPage My Computer visual grammar)
const IconArrowBack = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>
  </svg>
);
const IconArrowFwd = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>
  </svg>
);
const IconArrowUp = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/>
  </svg>
);
const IconThisPC = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#0284c7" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>
  </svg>
);
const IconFolderPlus = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>
    <line x1="12" y1="11" x2="12" y2="17"/><line x1="9" y1="14" x2="15" y2="14"/>
  </svg>
);
const IconSidebar = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/>
  </svg>
);
const IconDetailsView = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/>
    <line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>
  </svg>
);
const IconGridView = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/>
    <rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/>
  </svg>
);
const IconTrash = ({ size = 12 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <polyline points="3 6 5 6 21 6" />
    <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
    <path d="M10 11v6" />
    <path d="M14 11v6" />
    <path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2" />
  </svg>
);
const IconOneDriveFolder = ({ isCompanyWide = false, isUnfiled = false, size = 48 }) => {
  const backColor = isUnfiled ? '#d97706' : (isCompanyWide ? '#0284c7' : '#d97706');
  const frontTop = isUnfiled ? '#94a3b8' : (isCompanyWide ? '#38bdf8' : '#fcd34d');
  const frontBottom = isUnfiled ? '#64748b' : (isCompanyWide ? '#0369a1' : '#f59e0b');
  const gradId = `invFld_${isUnfiled ? 'uf' : isCompanyWide ? 'cw' : 'br'}_${size}`;
  return (
    <svg width={size} height={size} viewBox="0 0 48 48" fill="none" style={{ flexShrink: 0, display: 'block' }}>
      <defs>
        <linearGradient id={gradId} x1="0" y1="14" x2="0" y2="42" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor={frontTop} />
          <stop offset="100%" stopColor={frontBottom} />
        </linearGradient>
      </defs>
      <path d="M4 11C4 8.79086 5.79086 7 8 7H17.5C18.85 7 20.11 7.68 20.85 8.8L22.6 11.4H40C42.2091 11.4 44 13.1909 44 15.4V35C44 37.2091 42.2091 39 40 39H8C5.79086 39 4 37.2091 4 35V11Z" fill={backColor} />
      <rect x="4" y="14" width="40" height="26" rx="4" fill={`url(#${gradId})`} />
      <path d="M4 17.5C4 15.567 5.567 14 7.5 14H40.5C42.433 14 44 15.567 44 17.5V18.5H4V17.5Z" fill="#ffffff" fillOpacity="0.22" />
    </svg>
  );
};

export default function InvoicesPage() {
  const { user, hasPermission } = useAuth();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  const urlFolderIdRaw = searchParams.get('folder_id');
  const urlUnfiledRaw = searchParams.get('unfiled');
  const urlFolderId = urlFolderIdRaw && /^\d+$/.test(urlFolderIdRaw) ? Number(urlFolderIdRaw) : null;
  const urlFolderMode = urlUnfiledRaw === 'true' ? 'unfiled' : (urlFolderId !== null ? 'folder' : 'all');

  const [folderMode, setFolderMode] = useState(urlFolderMode);
  const [selectedFolderId, setSelectedFolderId] = useState(urlFolderId);

  useEffect(() => {
    const fidRaw = searchParams.get('folder_id');
    const ufRaw = searchParams.get('unfiled');
    const nextFid = fidRaw && /^\d+$/.test(fidRaw) ? Number(fidRaw) : null;
    const nextMode = ufRaw === 'true' ? 'unfiled' : (nextFid !== null ? 'folder' : 'all');
    if (nextMode !== folderMode || nextFid !== selectedFolderId) {
      setFolderMode(nextMode);
      setSelectedFolderId(nextFid);
    }
  }, [searchParams, folderMode, selectedFolderId]);

  const [invoices, setInvoices] = useState([]);
  const [invoiceStats, setInvoiceStats] = useState(null);
  const [activeTab, setActiveTab] = useState('all'); // 'all' | 'copy' | 'generated'
  const [statusFilter, setStatusFilter] = useState('all');
  const [invoiceTypeFilter, setInvoiceTypeFilter] = useState('all');
  const [search, setSearch] = useState('');
  const [inputVal, setInputVal] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [actionSuccess, setActionSuccess] = useState('');

  // Folder explorer state
  const foldersEnabled = useMemo(() => canViewFolders(user, hasPermission) && !isMasterAdmin(user), [user, hasPermission]);
  const [rootFolders, setRootFolders] = useState([]);
  const [childrenByParent, setChildrenByParent] = useState({});
  const [expandedFolderIds, setExpandedFolderIds] = useState(() => new Set());
  const [loadingFolderRoots, setLoadingFolderRoots] = useState(false);
  const [loadingNodeIds, setLoadingNodeIds] = useState(() => new Set());
  const [folderError, setFolderError] = useState('');
  const [selectedFolderDetail, setSelectedFolderDetail] = useState(null);
  const [loadingFolderDetail, setLoadingFolderDetail] = useState(false);
  const [invoiceCountsByFolder, setInvoiceCountsByFolder] = useState({});
  const [unfiledInvoiceCount, setUnfiledInvoiceCount] = useState(0);
  const [branches, setBranches] = useState([]);

  // Folder CRUD & Move modals
  const [createFolderParent, setCreateFolderParent] = useState(undefined);
  const [renameFolderTarget, setRenameFolderTarget] = useState(null);
  const [moveFolderTarget, setMoveFolderTarget] = useState(null);
  const [copyFolderTarget, setCopyFolderTarget] = useState(null);
  const [deleteFolderTarget, setDeleteFolderTarget] = useState(null);
  const [selectedInvoiceIds, setSelectedInvoiceIds] = useState(() => new Set());
  const [moveInvoicesTarget, setMoveInvoicesTarget] = useState(null);

  // Explorer UI preferences & history
  const [explorerViewMode, setExplorerViewMode] = useState(() => {
    try {
      return window?.localStorage?.getItem('dms_invoices_view_v1') || 'grid';
    } catch {
      return 'grid';
    }
  });
  const [showFolderTree, setShowFolderTree] = useState(false);
  const [openFolderMenuId, setOpenFolderMenuId] = useState(null);
  const [navHistory, setNavHistory] = useState(() => [{ mode: folderMode, fid: selectedFolderId }]);
  const [navIndex, setNavIndex] = useState(0);

  // Invoice Modals state
  const [previewInvoice, setPreviewInvoice] = useState(null);
  const [approvalModalInvoice, setApprovalModalInvoice] = useState(null);
  const [rejectReason, setRejectReason] = useState('');
  const [cancelModalInvoice, setCancelModalInvoice] = useState(null);
  const [cancelReason, setCancelReason] = useState('');
  const [actionLoading, setActionLoading] = useState(false);

  const handleViewModeChange = (mode) => {
    setExplorerViewMode(mode);
    try {
      window?.localStorage?.setItem('dms_invoices_view_v1', mode);
    } catch {
      // Ignore storage failures
    }
  };

  useEffect(() => {
    if (user?.role === 'GLOBAL_ADMIN' || user?.role === 'ADMIN') {
      api.listCompanyBranches()
        .then((data) => {
          if (Array.isArray(data)) setBranches(data);
          else if (data?.items) setBranches(data.items);
        })
        .catch(() => {});
    }
  }, [user]);

  const applyNavigationParams = useCallback((nextMode, nextFid, options = { pushHistory: true }) => {
    setFolderMode(nextMode);
    setSelectedFolderId(nextMode === 'folder' ? nextFid : null);
    setSelectedInvoiceIds(new Set());
    setOpenFolderMenuId(null);

    const params = new URLSearchParams();
    if (nextMode === 'unfiled') {
      params.set('unfiled', 'true');
    } else if (nextMode === 'folder' && nextFid !== null && nextFid !== undefined) {
      params.set('folder_id', String(nextFid));
    }
    setSearchParams(params, { replace: false });

    if (options.pushHistory !== false) {
      setNavHistory((prev) => {
        const sliced = prev.slice(0, navIndex + 1);
        const top = sliced[sliced.length - 1];
        if (top && top.mode === nextMode && Number(top.fid || 0) === Number(nextFid || 0)) {
          return sliced;
        }
        const updated = [...sliced, { mode: nextMode, fid: nextMode === 'folder' ? nextFid : null }];
        setNavIndex(updated.length - 1);
        return updated;
      });
    }
  }, [navIndex, setSearchParams]);

  const handleHistoryBack = () => {
    if (navIndex <= 0) return;
    const target = navHistory[navIndex - 1];
    setNavIndex(navIndex - 1);
    applyNavigationParams(target.mode, target.fid, { pushHistory: false });
  };

  const handleHistoryForward = () => {
    if (navIndex >= navHistory.length - 1) return;
    const target = navHistory[navIndex + 1];
    setNavIndex(navIndex + 1);
    applyNavigationParams(target.mode, target.fid, { pushHistory: false });
  };

  const loadFolderTreeAndSummary = useCallback(async () => {
    if (!foldersEnabled) return;
    setLoadingFolderRoots(true);
    setFolderError('');
    try {
      const [roots, summary] = await Promise.all([
        api.listFolders({ rootOnly: true, includeCounts: true }),
        api.getInvoiceFolderSummary({
          search: search || undefined,
          kind: activeTab === 'all' ? undefined : activeTab,
          status: statusFilter === 'all' ? undefined : statusFilter,
          invoice_type: invoiceTypeFilter === 'all' ? undefined : invoiceTypeFilter,
        }),
      ]);
      setRootFolders(Array.isArray(roots) ? roots : []);
      setInvoiceCountsByFolder(summary?.counts_by_folder || {});
      setUnfiledInvoiceCount(Number(summary?.unfiled_count || 0));

      const expandedList = Array.from(expandedFolderIds);
      if (expandedList.length > 0) {
        const childEntries = await Promise.all(
          expandedList.map(async (pid) => {
            try {
              const kids = await api.listFolders({ parentFolderId: pid, includeCounts: true });
              return [pid, Array.isArray(kids) ? kids : []];
            } catch {
              return null;
            }
          })
        );
        setChildrenByParent((prev) => {
          const next = { ...prev };
          childEntries.forEach((entry) => {
            if (entry) next[entry[0]] = entry[1];
          });
          return next;
        });
      }
    } catch (err) {
      setFolderError(err.message || 'Failed to load folders.');
    } finally {
      setLoadingFolderRoots(false);
    }
  }, [foldersEnabled, expandedFolderIds, search, activeTab, statusFilter, invoiceTypeFilter]);

  const loadSelectedFolderDetail = useCallback(async (fid) => {
    if (!foldersEnabled || !fid) {
      setSelectedFolderDetail(null);
      return;
    }
    setLoadingFolderDetail(true);
    try {
      const detail = await api.getFolderDetail(fid);
      setSelectedFolderDetail(detail);
      setChildrenByParent((prev) => ({
        ...prev,
        [detail.id]: Array.isArray(detail.children) ? detail.children : [],
      }));
    } catch (err) {
      setSelectedFolderDetail(null);
      setError(err.message || 'Selected folder could not be opened.');
    } finally {
      setLoadingFolderDetail(false);
    }
  }, [foldersEnabled]);

  useEffect(() => {
    loadFolderTreeAndSummary();
  }, [loadFolderTreeAndSummary]);

  useEffect(() => {
    if (foldersEnabled && folderMode === 'folder' && selectedFolderId) {
      loadSelectedFolderDetail(selectedFolderId);
    } else {
      setSelectedFolderDetail(null);
    }
  }, [foldersEnabled, folderMode, selectedFolderId, loadSelectedFolderDetail]);

  const toggleExpandFolder = async (folder) => {
    const fid = Number(folder.id);
    if (expandedFolderIds.has(fid)) {
      setExpandedFolderIds((prev) => {
        const next = new Set(prev);
        next.delete(fid);
        return next;
      });
      return;
    }
    setExpandedFolderIds((prev) => new Set(prev).add(fid));
    if (!childrenByParent[fid]) {
      setLoadingNodeIds((prev) => new Set(prev).add(fid));
      try {
        const kids = await api.listFolders({ parentFolderId: fid, includeCounts: true });
        setChildrenByParent((prev) => ({ ...prev, [fid]: Array.isArray(kids) ? kids : [] }));
      } catch (err) {
        setFolderError(err.message || 'Failed to load subfolders.');
      } finally {
        setLoadingNodeIds((prev) => {
          const next = new Set(prev);
          next.delete(fid);
          return next;
        });
      }
    }
  };

  const hasActiveSearchOrFilter = Boolean(search) || statusFilter !== 'all' || invoiceTypeFilter !== 'all' || activeTab !== 'all';
  const showRootFoldersOnly = foldersEnabled && folderMode === 'all' && !hasActiveSearchOrFilter;

  const fetchInvoicesAndStats = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const params = {
        search: search || undefined,
        kind: activeTab === 'all' ? undefined : activeTab,
        status: statusFilter === 'all' ? undefined : statusFilter,
        invoice_type: invoiceTypeFilter === 'all' ? undefined : invoiceTypeFilter,
        folder_id: foldersEnabled && folderMode === 'folder' && selectedFolderId ? selectedFolderId : undefined,
        unfiled: foldersEnabled && folderMode === 'unfiled' ? true : undefined,
      };
      const [statsData, listData] = await Promise.all([
        api.getInvoiceStats().catch(() => null),
        showRootFoldersOnly ? Promise.resolve([]) : api.listInvoices(params),
      ]);
      if (statsData) setInvoiceStats(statsData);
      setInvoices(listData || []);
    } catch (err) {
      setError(err.message || 'Failed to fetch invoices');
    } finally {
      setLoading(false);
    }
  }, [search, activeTab, statusFilter, invoiceTypeFilter, foldersEnabled, folderMode, selectedFolderId, showRootFoldersOnly]);

  useEffect(() => {
    fetchInvoicesAndStats();
  }, [fetchInvoicesAndStats]);

  const refreshAll = useCallback(() => {
    fetchInvoicesAndStats();
    loadFolderTreeAndSummary();
    if (foldersEnabled && folderMode === 'folder' && selectedFolderId) {
      loadSelectedFolderDetail(selectedFolderId);
    }
  }, [fetchInvoicesAndStats, loadFolderTreeAndSummary, foldersEnabled, folderMode, selectedFolderId, loadSelectedFolderDetail]);

  const handleSearch = (e) => {
    e.preventDefault();
    setSearch(inputVal.trim());
  };

  // Top metrics derived from authoritative /stats when available
  const totalCount = invoiceStats?.total_count ?? invoices.length;
  const copiesCount = invoiceStats?.copies_count ?? invoices.filter((i) => i.kind === 'copy').length;
  const salesCount = invoiceStats?.sales_count ?? invoices.filter((i) => i.kind === 'generated').length;
  const pendingCount = invoiceStats?.pending_approval_count ?? invoices.filter((i) => i.status === 'pending_approval').length;
  const totalBilledValue = invoiceStats?.total_billed_value ?? invoices.reduce((sum, inv) => {
    if (!inv.grand_total) return sum;
    const n = parseFloat(String(inv.grand_total).replace(/[^0-9.-]+/g, ''));
    return sum + (isNaN(n) ? 0 : n);
  }, 0);

  // Actions
  const handleApprove = async () => {
    if (!approvalModalInvoice) return;
    setActionLoading(true);
    setError('');
    setActionSuccess('');
    try {
      const res = await api.approveSalesInvoice(approvalModalInvoice.id);
      setActionSuccess(`Sales Invoice ${res.invoice_number || `#${approvalModalInvoice.id}`} approved and issued successfully!`);
      setApprovalModalInvoice(null);
      refreshAll();
    } catch (err) {
      setError(err.message || 'Failed to approve invoice');
    } finally {
      setActionLoading(false);
    }
  };

  const handleReject = async () => {
    if (!approvalModalInvoice) return;
    setActionLoading(true);
    setError('');
    setActionSuccess('');
    try {
      await api.rejectSalesInvoice(approvalModalInvoice.id, rejectReason);
      setActionSuccess(`Invoice #${approvalModalInvoice.id} rejected.`);
      setApprovalModalInvoice(null);
      setRejectReason('');
      refreshAll();
    } catch (err) {
      setError(err.message || 'Failed to reject invoice');
    } finally {
      setActionLoading(false);
    }
  };

  const handleCancel = async () => {
    if (!cancelModalInvoice) return;
    if (!cancelReason.trim()) {
      setError('A cancellation reason is mandatory');
      return;
    }
    setActionLoading(true);
    setError('');
    setActionSuccess('');
    try {
      await api.cancelSalesInvoice(cancelModalInvoice.id, cancelReason);
      setActionSuccess(`Invoice ${cancelModalInvoice.invoice_number || `#${cancelModalInvoice.id}`} cancelled.`);
      setCancelModalInvoice(null);
      setCancelReason('');
      refreshAll();
    } catch (err) {
      setError(err.message || 'Failed to cancel invoice');
    } finally {
      setActionLoading(false);
    }
  };

  const handleSubmitDraft = async (invId) => {
    setActionLoading(true);
    setError('');
    setActionSuccess('');
    try {
      await api.submitSalesInvoice(invId);
      setActionSuccess(`Invoice #${invId} submitted for approval.`);
      refreshAll();
    } catch (err) {
      setError(err.message || 'Failed to submit invoice draft');
    } finally {
      setActionLoading(false);
    }
  };

  const handleDiscardDraft = async (invId) => {
    if (!window.confirm('Are you sure you want to discard this draft invoice?')) return;
    setActionLoading(true);
    setError('');
    setActionSuccess('');
    try {
      await api.discardSalesInvoiceDraft(invId);
      setActionSuccess(`Draft invoice #${invId} deleted.`);
      refreshAll();
    } catch (err) {
      setError(err.message || 'Failed to discard draft');
    } finally {
      setActionLoading(false);
    }
  };

  const visibleSubfolders = useMemo(() => {
    if (!foldersEnabled || hasActiveSearchOrFilter) return [];
    if (folderMode === 'all') return rootFolders;
    if (folderMode === 'folder' && selectedFolderId) {
      return Array.isArray(selectedFolderDetail?.children)
        ? selectedFolderDetail.children
        : (childrenByParent[Number(selectedFolderId)] || []);
    }
    return [];
  }, [foldersEnabled, hasActiveSearchOrFilter, folderMode, rootFolders, selectedFolderId, selectedFolderDetail, childrenByParent]);

  const canCreateHere = foldersEnabled && canManageFolders(user, hasPermission) && folderMode !== 'unfiled';
  const allowMoveInvoices = foldersEnabled && canMoveDocuments(user, hasPermission);
  const selectedInvoiceObjects = useMemo(
    () => invoices.filter((inv) => selectedInvoiceIds.has(inv.id)),
    [invoices, selectedInvoiceIds]
  );

  const createInvoiceTargetUrl = foldersEnabled && folderMode === 'folder' && selectedFolderId
    ? `/invoices/new?folder_id=${selectedFolderId}`
    : '/invoices/new';

  const renderInvoiceActions = (inv, compact = false) => {
    const isCopy = inv.kind === 'copy';
    const btnStyle = compact
      ? { padding: '2px 7px', borderRadius: 4, fontSize: 10.5, fontWeight: 600, cursor: 'pointer' }
      : { padding: '3px 8px', borderRadius: 5, fontSize: 11, fontWeight: 600, cursor: 'pointer' };

    return (
      <div style={{ display: 'inline-flex', gap: 4, alignItems: 'center', flexWrap: compact ? 'wrap' : 'nowrap' }} onClick={(e) => e.stopPropagation()}>
        {isCopy ? (
          <>
            <button
              type="button"
              onClick={() => setPreviewInvoice(inv)}
              style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155' }}
              title="Quick View Standardised Copy"
            >
              View
            </button>
            <a
              href={api.getDirectInvoicePdfUrl(inv.id, true)}
              download={`supplier_copy_${inv.id}.pdf`}
              target="_blank"
              rel="noreferrer"
              style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#ef233c', textDecoration: 'none', display: 'inline-block' }}
              title="Download PDF"
            >
              Download
            </a>
          </>
        ) : (
          <>
            {inv.status === 'draft' && (
              <>
                <button
                  type="button"
                  onClick={() => navigate(`/invoices/${inv.id}/edit`)}
                  style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155' }}
                >
                  Edit
                </button>
                <button
                  type="button"
                  onClick={() => handleSubmitDraft(inv.id)}
                  disabled={actionLoading}
                  style={{ ...btnStyle, border: 'none', backgroundColor: '#ef233c', color: '#ffffff' }}
                >
                  Submit
                </button>
                <button
                  type="button"
                  onClick={() => handleDiscardDraft(inv.id)}
                  title="Discard Draft"
                  style={{ border: 'none', background: 'none', color: '#dc2626', padding: '2px 4px', cursor: 'pointer', display: 'inline-flex', alignItems: 'center' }}
                >
                  <IconTrash size={12} />
                </button>
              </>
            )}

            {inv.status === 'pending_approval' && (
              <button
                type="button"
                onClick={() => setApprovalModalInvoice(inv)}
                style={{ ...btnStyle, border: 'none', backgroundColor: '#d97706', color: '#ffffff' }}
              >
                Review
              </button>
            )}

            {inv.status === 'approved' && (
              <>
                <button
                  type="button"
                  onClick={() => setPreviewInvoice(inv)}
                  style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155' }}
                >
                  View
                </button>
                <a
                  href={api.getSalesInvoicePdfUrl(inv.id, true)}
                  download={`sales_invoice_${inv.invoice_number ? inv.invoice_number.replace(/\//g, '_') : inv.id}.pdf`}
                  target="_blank"
                  rel="noreferrer"
                  style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#ef233c', textDecoration: 'none', display: 'inline-block' }}
                >
                  Download
                </a>
                <button
                  type="button"
                  onClick={() => setCancelModalInvoice(inv)}
                  style={{ border: 'none', background: 'none', color: '#dc2626', fontSize: 10.5, fontWeight: 600, cursor: 'pointer', padding: '2px 4px' }}
                >
                  Cancel
                </button>
              </>
            )}

            {inv.status === 'cancelled' && (
              <button
                type="button"
                onClick={() => setPreviewInvoice(inv)}
                style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155' }}
              >
                View
              </button>
            )}
          </>
        )}

        {allowMoveInvoices && (
          <button
            type="button"
            onClick={() => setMoveInvoicesTarget([inv])}
            style={{ ...btnStyle, border: '1px solid #cbd5e1', backgroundColor: '#f8fafc', color: '#334155' }}
            title="Move to folder or Unfiled"
          >
            Move
          </button>
        )}
      </div>
    );
  };

  return (
    <div className="page-content" style={{ paddingBottom: '1.5rem' }}>
      {/* Page Header Bar */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10, marginBottom: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <h2 className="page-title" style={{ fontSize: '19px', fontWeight: 700, margin: 0, color: '#0f172a', letterSpacing: '-0.01em' }}>
            This PC — Generated Invoices
          </h2>
          <div style={{ display: 'inline-flex', background: '#f1f5f9', padding: 3, borderRadius: 7, border: '1px solid #e2e8f0', gap: 2 }}>
            <button
              type="button"
              onClick={() => setActiveTab('all')}
              style={{
                padding: '4px 10px',
                borderRadius: 5,
                border: 'none',
                fontSize: 12,
                fontWeight: activeTab === 'all' ? 700 : 500,
                backgroundColor: activeTab === 'all' ? '#ffffff' : 'transparent',
                color: activeTab === 'all' ? '#0f172a' : '#64748b',
                boxShadow: activeTab === 'all' ? '0 1px 2px rgba(15,23,42,0.08)' : 'none',
                cursor: 'pointer',
              }}
            >
              All ({totalCount})
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('copy')}
              style={{
                padding: '4px 10px',
                borderRadius: 5,
                border: 'none',
                fontSize: 12,
                fontWeight: activeTab === 'copy' ? 700 : 500,
                backgroundColor: activeTab === 'copy' ? '#ffffff' : 'transparent',
                color: activeTab === 'copy' ? '#0f172a' : '#64748b',
                boxShadow: activeTab === 'copy' ? '0 1px 2px rgba(15,23,42,0.08)' : 'none',
                cursor: 'pointer',
              }}
            >
              Standardised Copies ({copiesCount})
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('generated')}
              style={{
                padding: '4px 10px',
                borderRadius: 5,
                border: 'none',
                fontSize: 12,
                fontWeight: activeTab === 'generated' ? 700 : 500,
                backgroundColor: activeTab === 'generated' ? '#ffffff' : 'transparent',
                color: activeTab === 'generated' ? '#0f172a' : '#64748b',
                boxShadow: activeTab === 'generated' ? '0 1px 2px rgba(15,23,42,0.08)' : 'none',
                cursor: 'pointer',
              }}
            >
              Sales Invoices ({salesCount})
            </button>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <div style={{ fontSize: 11.5, color: '#475569', backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 6, padding: '4px 10px' }}>
            Billed Value: <strong style={{ color: '#ef233c' }}>{formatCurrency(totalBilledValue)}</strong>
            {pendingCount > 0 && <span style={{ marginLeft: 8, color: '#d97706', fontWeight: 600 }}>· {pendingCount} Pending</span>}
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => navigate('/documents')}
            style={{ fontSize: 12, padding: '5px 10px' }}
          >
            View Documents
          </button>
          {hasPermission('invoice.sales_create') && (
            <button
              type="button"
              className="btn btn-primary btn-sm"
              onClick={() => navigate(createInvoiceTargetUrl)}
              style={{ fontSize: 12, padding: '5px 12px', fontWeight: 600 }}
            >
              + Create Sales Invoice
            </button>
          )}
        </div>
      </div>

      {actionSuccess && <div className="alert alert-success" style={{ marginBottom: 10 }}>{actionSuccess}</div>}
      {error && <div className="alert alert-error" style={{ marginBottom: 10 }}>{error}</div>}

      {/* Windows "My Computer" Explorer Window */}
      <div className="win-explorer-window">
        {/* 1. Navigation & Address Bar */}
        <div className="win-title-bar">
          <div className="win-nav-btns">
            <button
              type="button"
              className="win-nav-btn"
              disabled={navIndex <= 0}
              onClick={handleHistoryBack}
              title="Back"
              aria-label="Back"
            >
              <IconArrowBack />
            </button>
            <button
              type="button"
              className="win-nav-btn"
              disabled={navIndex >= navHistory.length - 1}
              onClick={handleHistoryForward}
              title="Forward"
              aria-label="Forward"
            >
              <IconArrowFwd />
            </button>
            <button
              type="button"
              className="win-nav-btn"
              disabled={folderMode === 'all'}
              onClick={() => {
                if (folderMode === 'folder' && selectedFolderDetail?.parent_folder_id) {
                  applyNavigationParams('folder', selectedFolderDetail.parent_folder_id);
                } else {
                  applyNavigationParams('all', null);
                }
              }}
              title="Up one level"
              aria-label="Up one level"
            >
              <IconArrowUp />
            </button>
          </div>

          <nav aria-label="Invoice folder breadcrumbs" className="win-address-well">
            <IconThisPC />
            <span style={{ color: '#94a3b8', fontSize: 12 }}>›</span>
            <button
              type="button"
              className={`win-address-crumb${folderMode === 'all' ? ' current' : ''}`}
              onClick={() => applyNavigationParams('all', null)}
            >
              All Invoices
            </button>

            {foldersEnabled && folderMode === 'unfiled' && (
              <>
                <span style={{ color: '#94a3b8', fontSize: 12 }}>›</span>
                <span className="win-address-crumb current" style={{ cursor: 'default' }}>
                  Unfiled ({unfiledInvoiceCount})
                </span>
              </>
            )}

            {foldersEnabled && folderMode === 'folder' && (
              loadingFolderDetail && !selectedFolderDetail ? (
                <>
                  <span style={{ color: '#94a3b8', fontSize: 12 }}>›</span>
                  <span style={{ fontSize: 12, color: '#64748b' }}>Loading…</span>
                </>
              ) : selectedFolderDetail ? (
                <>
                  {(selectedFolderDetail.breadcrumbs || []).map((crumb, idx, arr) => {
                    const isLast = idx === arr.length - 1;
                    return (
                      <span key={crumb.id} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                        <span style={{ color: '#94a3b8', fontSize: 12 }}>›</span>
                        {isLast ? (
                          <span className="win-address-crumb current" style={{ cursor: 'default' }}>{crumb.name}</span>
                        ) : (
                          <button
                            type="button"
                            className="win-address-crumb"
                            onClick={() => applyNavigationParams('folder', crumb.id)}
                          >
                            {crumb.name}
                          </button>
                        )}
                      </span>
                    );
                  })}
                  <span
                    style={{
                      marginLeft: 'auto',
                      fontSize: 10.5,
                      fontWeight: 600,
                      padding: '1px 7px',
                      borderRadius: 4,
                      backgroundColor: selectedFolderDetail.branch_id === null ? '#e0f2fe' : '#f1f5f9',
                      color: selectedFolderDetail.branch_id === null ? '#0369a1' : '#334155',
                    }}
                  >
                    {selectedFolderDetail.branch_id === null ? 'Company-Wide' : selectedFolderDetail.branch_name || `Branch #${selectedFolderDetail.branch_id}`}
                  </span>
                </>
              ) : null
            )}
          </nav>

          {/* Explorer Search Box */}
          <form onSubmit={handleSearch} className="win-search-box">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" strokeWidth="2.2" style={{ flexShrink: 0 }}>
              <circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>
            </svg>
            <input
              type="text"
              placeholder={folderMode === 'folder' && selectedFolderDetail ? `Search ${selectedFolderDetail.name}…` : 'Search invoice #, seller, buyer…'}
              value={inputVal}
              onChange={(e) => setInputVal(e.target.value)}
            />
            {inputVal && (
              <button
                type="button"
                onClick={() => { setInputVal(''); setSearch(''); }}
                style={{ border: 'none', background: 'none', color: '#64748b', cursor: 'pointer', fontSize: 12, padding: '0 2px' }}
                title="Clear search"
              >
                ×
              </button>
            )}
            <button
              type="submit"
              style={{ border: 'none', background: '#f1f5f9', color: '#334155', fontSize: 11, fontWeight: 600, padding: '2px 7px', borderRadius: 4, cursor: 'pointer' }}
            >
              Go
            </button>
          </form>
        </div>

        {/* 2. Windows Explorer Command Ribbon */}
        <div className="win-ribbon-bar">
          <div className="win-cmd-group">
            {canCreateHere && (
              <button
                type="button"
                className="win-cmd-btn win-cmd-btn-primary"
                onClick={() => setCreateFolderParent(folderMode === 'folder' && selectedFolderDetail ? selectedFolderDetail : null)}
              >
                <IconFolderPlus />
                <span>{folderMode === 'folder' && selectedFolderDetail ? 'New subfolder' : 'New folder'}</span>
              </button>
            )}

            {hasPermission('invoice.sales_create') && (
              <button
                type="button"
                className="win-cmd-btn"
                style={{ borderColor: '#cbd5e1', background: '#ffffff' }}
                onClick={() => navigate(createInvoiceTargetUrl)}
              >
                <span>+ Sales Invoice{folderMode === 'folder' && selectedFolderDetail ? ' here' : ''}</span>
              </button>
            )}

            {allowMoveInvoices && selectedInvoiceObjects.length > 0 ? (
              <>
                <span className="win-cmd-sep" />
                <span style={{ fontSize: 11.5, fontWeight: 700, color: '#1d4ed8', padding: '0 4px' }}>
                  {selectedInvoiceObjects.length} selected
                </span>
                <button
                  type="button"
                  className="win-cmd-btn win-cmd-btn-active"
                  onClick={() => setMoveInvoicesTarget(selectedInvoiceObjects)}
                >
                  Move to
                </button>
                <button
                  type="button"
                  className="win-cmd-btn"
                  onClick={() => setSelectedInvoiceIds(new Set())}
                >
                  Clear selection
                </button>
              </>
            ) : (
              folderMode === 'folder' && selectedFolderDetail && (
                <>
                  <span className="win-cmd-sep" />
                  {canManageSpecificFolder(user, hasPermission, selectedFolderDetail) && (
                    <button type="button" className="win-cmd-btn" onClick={() => setRenameFolderTarget(selectedFolderDetail)}>
                      Rename
                    </button>
                  )}
                  {canManageSpecificFolder(user, hasPermission, selectedFolderDetail) && (
                    <button type="button" className="win-cmd-btn" onClick={() => setMoveFolderTarget(selectedFolderDetail)}>
                      Move folder
                    </button>
                  )}
                  {canCopySpecificFolder(user, hasPermission, selectedFolderDetail) && (
                    <button type="button" className="win-cmd-btn" onClick={() => setCopyFolderTarget(selectedFolderDetail)}>
                      Copy folder
                    </button>
                  )}
                  {canManageSpecificFolder(user, hasPermission, selectedFolderDetail) && (() => {
                    const folderEmpty = isInvoiceFolderEmpty(selectedFolderDetail, selectedFolderDetail.children, invoiceCountsByFolder) && invoices.length === 0;
                    return (
                      <button
                        type="button"
                        className="win-cmd-btn"
                        disabled={!folderEmpty}
                        style={{
                          color: folderEmpty ? '#dc2626' : '#94a3b8',
                          cursor: folderEmpty ? 'pointer' : 'not-allowed',
                          opacity: folderEmpty ? 1 : 0.6,
                        }}
                        title={folderEmpty ? 'Delete empty folder' : 'Cannot delete non-empty folder (contains items or subfolders)'}
                        onClick={() => folderEmpty && setDeleteFolderTarget(selectedFolderDetail)}
                      >
                        <IconTrash size={13} />
                        <span>Delete</span>
                      </button>
                    );
                  })()}
                </>
              )
            )}
          </div>

          <div className="win-cmd-group">
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="win-cmd-btn"
              style={{ cursor: 'pointer', padding: '4px 8px' }}
              aria-label="Filter by invoice status"
            >
              <option value="all">All Statuses</option>
              <option value="available">Available</option>
              <option value="draft">Draft</option>
              <option value="pending_approval">Pending Approval</option>
              <option value="approved">Approved</option>
              <option value="cancelled">Cancelled</option>
            </select>

            <select
              value={invoiceTypeFilter}
              onChange={(e) => setInvoiceTypeFilter(e.target.value)}
              className="win-cmd-btn"
              style={{ cursor: 'pointer', padding: '4px 8px' }}
              aria-label="Filter by invoice type"
            >
              <option value="all">All Types</option>
              {INVOICE_TYPES.map((t) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>

            {foldersEnabled && (
              <button
                type="button"
                className={`win-cmd-btn${showFolderTree ? ' win-cmd-btn-active' : ''}`}
                onClick={() => setShowFolderTree((v) => !v)}
                title="Toggle Left Navigation Pane"
              >
                <IconSidebar />
                <span>Navigation pane</span>
              </button>
            )}

            <div className="win-view-switch" role="group" aria-label="View layout">
              <button
                type="button"
                className={`win-view-btn${explorerViewMode === 'list' ? ' active' : ''}`}
                onClick={() => handleViewModeChange('list')}
                title="Details view"
              >
                <IconDetailsView /> Details
              </button>
              <button
                type="button"
                className={`win-view-btn${explorerViewMode === 'grid' ? ' active' : ''}`}
                onClick={() => handleViewModeChange('grid')}
                title="Icons view"
              >
                <IconGridView /> Icons
              </button>
            </div>
          </div>
        </div>

        {/* 3. Explorer Body: Optional Left Tree + Main Content Canvas */}
        <div className="win-explorer-body">
          {foldersEnabled && showFolderTree && (
            <div className="win-nav-pane">
              <FolderSidebar
                docked
                user={user}
                hasPermission={hasPermission}
                folderMode={folderMode}
                selectedFolderId={selectedFolderId}
                rootFolders={rootFolders}
                childrenByParent={childrenByParent}
                expandedIds={expandedFolderIds}
                loadingRoots={loadingFolderRoots}
                loadingNodeIds={loadingNodeIds}
                unfiledCount={unfiledInvoiceCount}
                customCountsByFolder={invoiceCountsByFolder}
                rootLabel="All Invoices"
                folderError={folderError}
                onSelectAll={() => applyNavigationParams('all', null)}
                onSelectUnfiled={() => applyNavigationParams('unfiled', null)}
                onSelectFolder={(fld) => applyNavigationParams('folder', fld.id)}
                onToggleExpand={toggleExpandFolder}
                onCreateFolder={(parentFld) => setCreateFolderParent(parentFld || null)}
                onRenameFolder={(fld) => setRenameFolderTarget(fld)}
                onMoveFolder={(fld) => setMoveFolderTarget(fld)}
                onCopyFolder={(fld) => setCopyFolderTarget(fld)}
                onDeleteFolder={(fld) => setDeleteFolderTarget(fld)}
                onRetry={loadFolderTreeAndSummary}
              />
            </div>
          )}

          <div className="win-main-pane" onClick={() => openFolderMenuId && setOpenFolderMenuId(null)}>
            {/* Active Search / Filter notice banner */}
            {hasActiveSearchOrFilter && (
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, padding: '6px 10px', marginBottom: 10, backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 6, fontSize: 12, color: '#475569' }}>
                <span>
                  Showing matching invoices {folderMode === 'folder' && selectedFolderDetail ? `inside "${selectedFolderDetail.name}"` : folderMode === 'unfiled' ? 'in Unfiled' : 'across all folders'}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setSearch('');
                    setInputVal('');
                    setActiveTab('all');
                    setStatusFilter('all');
                    setInvoiceTypeFilter('all');
                  }}
                  style={{ border: 'none', background: 'none', color: '#ef233c', fontWeight: 600, fontSize: 11.5, cursor: 'pointer', padding: 0 }}
                >
                  Reset filters
                </button>
              </div>
            )}

            {/* ═══ STATE 1: ROOT "ALL INVOICES" -> ONLY FOLDERS & UNFILED ═══ */}
            {showRootFoldersOnly ? (
              loadingFolderRoots && rootFolders.length === 0 ? (
                <div className="loading-state" style={{ padding: '44px 16px' }}>
                  <div className="spinner" />
                  <p style={{ fontSize: '13px' }}>Loading folders…</p>
                </div>
              ) : explorerViewMode === 'list' ? (
                <div style={{ overflowX: 'auto', width: '100%' }}>
                  <table className="doc-table" style={{ width: '100%', tableLayout: 'auto' }}>
                    <thead>
                      <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0' }}>
                        <th style={{ width: '30%', padding: '7px 10px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Name</th>
                        <th style={{ width: '19%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Scope / Branch</th>
                        <th style={{ width: '11%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Invoices</th>
                        <th style={{ width: '12%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Type</th>
                        <th style={{ width: '13%', whiteSpace: 'nowrap', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Date created</th>
                        <th style={{ width: '15%', whiteSpace: 'nowrap', textAlign: 'center', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      {rootFolders.map((fld) => {
                        const isCW = fld.branch_id === null || fld.branch_id === undefined;
                        const canManageFld = canManageSpecificFolder(user, hasPermission, fld);
                        const canCopyFld = canCopySpecificFolder(user, hasPermission, fld);
                        const itemSummary = formatFolderInvoiceSummary(fld, childrenByParent[fld.id], invoiceCountsByFolder);
                        const folderEmpty = isInvoiceFolderEmpty(fld, childrenByParent[fld.id], invoiceCountsByFolder);

                        return (
                          <tr
                            key={`inv-root-fld-${fld.id}`}
                            className="od-folder-row"
                            onClick={() => applyNavigationParams('folder', fld.id)}
                            style={{ borderBottom: '1px solid #f1f5f9' }}
                          >
                            <td style={{ verticalAlign: 'middle', padding: '8px 10px' }}>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, maxWidth: 260 }}>
                                <IconOneDriveFolder isCompanyWide={isCW} size={24} />
                                <span style={{ fontWeight: 600, fontSize: 13, color: '#0f172a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                  {fld.name}
                                </span>
                              </div>
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '8px 8px', fontSize: 12, color: isCW ? '#0369a1' : '#334155', whiteSpace: 'nowrap' }}>
                              {isCW ? 'Company-Wide' : (fld.branch_name || `Branch #${fld.branch_id}`)}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '8px 8px', fontSize: 12, color: '#475569', whiteSpace: 'nowrap' }}>
                              {itemSummary}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '8px 8px', whiteSpace: 'nowrap' }}>
                              <span style={{ fontSize: 10.5, fontWeight: 600, color: '#1e3a8a', backgroundColor: '#eff6ff', padding: '2px 7px', borderRadius: 4 }}>
                                File folder
                              </span>
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '8px 8px', fontSize: 11.5, color: '#64748b', whiteSpace: 'nowrap' }}>
                              {formatDate(fld.created_at)}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '8px 8px', textAlign: 'center', whiteSpace: 'nowrap' }} onClick={(e) => e.stopPropagation()}>
                              <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                                {canManageFld && (
                                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => setRenameFolderTarget(fld)} style={{ fontSize: 10, padding: '2px 5px' }}>
                                    Rename
                                  </button>
                                )}
                                {canCopyFld && (
                                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => setCopyFolderTarget(fld)} style={{ fontSize: 10, padding: '2px 5px' }}>
                                    Copy
                                  </button>
                                )}
                                {canManageFld && (
                                  <button
                                    type="button"
                                    className="btn btn-secondary btn-sm"
                                    disabled={!folderEmpty}
                                    onClick={() => folderEmpty && setDeleteFolderTarget(fld)}
                                    style={{
                                      display: 'inline-flex',
                                      alignItems: 'center',
                                      justifyContent: 'center',
                                      padding: '3px 6px',
                                      color: folderEmpty ? '#dc2626' : '#94a3b8',
                                      cursor: folderEmpty ? 'pointer' : 'not-allowed',
                                      opacity: folderEmpty ? 1 : 0.55,
                                    }}
                                    title={folderEmpty ? 'Delete empty folder' : 'Cannot delete non-empty folder (contains items or subfolders)'}
                                  >
                                    <IconTrash size={12} />
                                  </button>
                                )}
                              </div>
                            </td>
                          </tr>
                        );
                      })}

                      {/* Unfiled Virtual Folder */}
                      <tr
                        className="od-folder-row"
                        onClick={() => applyNavigationParams('unfiled', null)}
                        style={{ borderBottom: '1px solid #f1f5f9' }}
                      >
                        <td style={{ verticalAlign: 'middle', padding: '8px 10px' }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, maxWidth: 260 }}>
                            <IconOneDriveFolder isUnfiled size={24} />
                            <span style={{ fontWeight: 600, fontSize: 13, color: '#0f172a' }}>Unfiled</span>
                          </div>
                        </td>
                        <td style={{ verticalAlign: 'middle', padding: '8px 8px', fontSize: 12, color: '#64748b', whiteSpace: 'nowrap' }}>Unassigned</td>
                        <td style={{ verticalAlign: 'middle', padding: '8px 8px', fontSize: 12, color: '#475569', whiteSpace: 'nowrap' }}>
                          {unfiledInvoiceCount} invoice{unfiledInvoiceCount === 1 ? '' : 's'}
                        </td>
                        <td style={{ verticalAlign: 'middle', padding: '8px 8px', whiteSpace: 'nowrap' }}>
                          <span style={{ fontSize: 10.5, fontWeight: 600, color: '#92400e', backgroundColor: '#fef3c7', padding: '2px 7px', borderRadius: 4 }}>
                            Virtual folder
                          </span>
                        </td>
                        <td style={{ verticalAlign: 'middle', padding: '8px 8px', fontSize: 11.5, color: '#94a3b8', whiteSpace: 'nowrap' }}>—</td>
                        <td style={{ verticalAlign: 'middle', padding: '8px 8px', textAlign: 'center', fontSize: 11.5, color: '#94a3b8', whiteSpace: 'nowrap' }}>—</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              ) : (
                <div>
                  <div className="win-folder-desktop-grid">
                    {rootFolders.map((fld) => {
                      const isCW = fld.branch_id === null || fld.branch_id === undefined;
                      const canManageFld = canManageSpecificFolder(user, hasPermission, fld);
                      const canCopyFld = canCopySpecificFolder(user, hasPermission, fld);
                      const hasActions = canManageFld || canCopyFld;
                      const isMenuOpen = openFolderMenuId === fld.id;
                      const itemSummary = formatFolderInvoiceSummary(fld, childrenByParent[fld.id], invoiceCountsByFolder);
                      const folderEmpty = isInvoiceFolderEmpty(fld, childrenByParent[fld.id], invoiceCountsByFolder);

                      return (
                        <div
                          key={`inv-desktop-fld-${fld.id}`}
                          className={`win-desktop-folder-tile${isMenuOpen ? ' menu-open active' : ''}`}
                          onClick={() => {
                            setOpenFolderMenuId(null);
                            applyNavigationParams('folder', fld.id);
                          }}
                          title={`${fld.name} · ${isCW ? 'Company-Wide' : (fld.branch_name || `Branch #${fld.branch_id}`)} (${itemSummary})`}
                        >
                          {hasActions && (
                            <button
                              type="button"
                              className="win-tile-menu-btn"
                              aria-label={`Folder actions for ${fld.name}`}
                              onClick={(e) => {
                                e.stopPropagation();
                                setOpenFolderMenuId((prev) => (prev === fld.id ? null : fld.id));
                              }}
                            >
                              ⋯
                            </button>
                          )}

                          {isMenuOpen && hasActions && (
                            <div className="win-tile-popover" onClick={(e) => e.stopPropagation()}>
                              {canManageFld && (
                                <button type="button" onClick={() => { setOpenFolderMenuId(null); setRenameFolderTarget(fld); }}>
                                  Rename
                                </button>
                              )}
                              {canManageFld && (
                                <button type="button" onClick={() => { setOpenFolderMenuId(null); setMoveFolderTarget(fld); }}>
                                  Move folder
                                </button>
                              )}
                              {canCopyFld && (
                                <button type="button" onClick={() => { setOpenFolderMenuId(null); setCopyFolderTarget(fld); }}>
                                  Copy folder
                                </button>
                              )}
                              {canManageFld && (
                                <button
                                  type="button"
                                  disabled={!folderEmpty}
                                  style={{
                                    display: 'inline-flex',
                                    alignItems: 'center',
                                    gap: 6,
                                    color: folderEmpty ? '#dc2626' : '#94a3b8',
                                    cursor: folderEmpty ? 'pointer' : 'not-allowed',
                                    opacity: folderEmpty ? 1 : 0.65,
                                  }}
                                  onClick={() => {
                                    if (!folderEmpty) return;
                                    setOpenFolderMenuId(null);
                                    setDeleteFolderTarget(fld);
                                  }}
                                >
                                  <IconTrash size={12} />
                                  <span>{folderEmpty ? 'Delete' : 'Not empty'}</span>
                                </button>
                              )}
                            </div>
                          )}

                          <IconOneDriveFolder isCompanyWide={isCW} size={60} />
                          <div className="win-desktop-folder-name">{fld.name}</div>
                          <div className="win-desktop-folder-meta">{itemSummary}</div>
                        </div>
                      );
                    })}

                    {/* Unfiled Virtual Folder Tile */}
                    <div
                      className="win-desktop-folder-tile"
                      onClick={() => applyNavigationParams('unfiled', null)}
                      title={`Unfiled invoices (${unfiledInvoiceCount})`}
                    >
                      <IconOneDriveFolder isUnfiled size={60} />
                      <div className="win-desktop-folder-name">Unfiled</div>
                      <div className="win-desktop-folder-meta">
                        {unfiledInvoiceCount} invoice{unfiledInvoiceCount === 1 ? '' : 's'}
                      </div>
                    </div>
                  </div>
                </div>
              )
            ) : loading && invoices.length === 0 && visibleSubfolders.length === 0 ? (
              <div className="loading-state" style={{ padding: '42px 16px' }}>
                <div className="spinner" />
                <p style={{ fontSize: '13px' }}>Loading invoices &amp; folders…</p>
              </div>
            ) : invoices.length === 0 && visibleSubfolders.length === 0 ? (
              <div className="empty-state" style={{ padding: '44px 16px' }}>
                <div className="empty-icon"><IconOneDriveFolder size={48} /></div>
                <h3 style={{ fontSize: '15px', fontWeight: 600, color: '#0f172a', margin: '10px 0 4px 0' }}>
                  {hasActiveSearchOrFilter
                    ? 'No invoices match your filters'
                    : folderMode === 'unfiled'
                    ? 'No Unfiled invoices'
                    : 'This folder has no invoices yet'}
                </h3>
                <p style={{ fontSize: '12.5px', color: '#64748b', marginBottom: 14 }}>
                  {hasActiveSearchOrFilter
                    ? 'Try clearing your search or changing filters.'
                    : 'Create a Sales Invoice here or move an existing invoice into this folder.'}
                </p>
                {hasPermission('invoice.sales_create') && (
                  <button type="button" className="btn btn-primary btn-sm" onClick={() => navigate(createInvoiceTargetUrl)}>
                    + Create Sales Invoice
                  </button>
                )}
              </div>
            ) : explorerViewMode === 'grid' ? (
              <div>
                {visibleSubfolders.length > 0 && (
                  <div style={{ marginBottom: 16 }}>
                    <div className="win-group-header">
                      <span>▾ Subfolders ({visibleSubfolders.length})</span>
                    </div>
                    <div className="win-folder-desktop-grid" style={{ padding: '4px 0' }}>
                      {visibleSubfolders.map((fld) => {
                        const isCW = fld.branch_id === null || fld.branch_id === undefined;
                        const itemSummary = formatFolderInvoiceSummary(fld, childrenByParent[fld.id], invoiceCountsByFolder);
                        return (
                          <div
                            key={`inv-sub-tile-${fld.id}`}
                            className="win-desktop-folder-tile"
                            onClick={() => applyNavigationParams('folder', fld.id)}
                            title={`${fld.name} (${itemSummary})`}
                          >
                            <IconOneDriveFolder isCompanyWide={isCW} size={54} />
                            <div className="win-desktop-folder-name">{fld.name}</div>
                            <div className="win-desktop-folder-meta">{itemSummary}</div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}

                {visibleSubfolders.length > 0 && (
                  <div className="win-group-header">
                    <span>▾ Invoices ({invoices.length})</span>
                  </div>
                )}

                {invoices.length === 0 ? (
                  <div style={{ padding: '14px 10px', textAlign: 'center', fontSize: 12, color: '#94a3b8' }}>
                    No invoices directly inside this folder.
                  </div>
                ) : (
                  <div className="win-tile-grid">
                    {invoices.map((inv) => {
                      const isCopy = inv.kind === 'copy';
                      return (
                        <div key={`inv-tile-${inv.id}`} className="win-item-tile" style={{ padding: 12, display: 'flex', flexDirection: 'column', gap: 6 }}>
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                            <span style={{ fontFamily: 'monospace', fontWeight: 700, fontSize: 11.5, color: inv.invoice_number ? '#ef233c' : '#64748b', backgroundColor: inv.invoice_number ? '#fff1f2' : '#f8fafc', padding: '1px 6px', borderRadius: 4, border: inv.invoice_number ? '1px solid #fecdd3' : '1px solid #e2e8f0' }}>
                              {inv.invoice_number || `(Draft #${inv.id})`}
                            </span>
                            <span style={{ fontSize: 10, fontWeight: 700, color: isCopy ? '#0284c7' : '#16a34a' }}>
                              {isCopy ? 'Standardised' : 'Sales Invoice'}
                            </span>
                          </div>
                          <div style={{ fontSize: 12, fontWeight: 600, color: '#0f172a', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                            {inv.buyer_name || inv.seller_name || '—'}
                          </div>
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: 11.5 }}>
                            <strong style={{ color: '#166534' }}>{formatCurrency(inv.grand_total, inv.currency)}</strong>
                            <span style={{ color: '#64748b' }}>{inv.invoice_date || formatDate(inv.created_at)}</span>
                          </div>
                          <div style={{ fontSize: 10.5, color: '#475569' }}>
                            Status: <strong style={{ textTransform: 'capitalize' }}>{inv.status?.replace('_', ' ') || 'available'}</strong>
                          </div>
                          <div style={{ marginTop: 4 }}>{renderInvoiceActions(inv, true)}</div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            ) : (
              /* Details View inside opened folder / Unfiled / Search */
              <div style={{ overflowX: 'auto', width: '100%' }}>
                <table className="doc-table" style={{ width: '100%', tableLayout: 'auto' }}>
                  <thead>
                    <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', color: '#475569', fontSize: '11px', fontWeight: 600 }}>
                      {allowMoveInvoices && (
                        <th style={{ width: 32, padding: '7px 6px', textAlign: 'center' }}>
                          <input
                            type="checkbox"
                            aria-label="Select all invoices"
                            disabled={invoices.length === 0}
                            checked={invoices.length > 0 && invoices.every((i) => selectedInvoiceIds.has(i.id))}
                            onChange={(e) => {
                              if (e.target.checked) setSelectedInvoiceIds(new Set(invoices.map((i) => i.id)));
                              else setSelectedInvoiceIds(new Set());
                            }}
                          />
                        </th>
                      )}
                      <th style={{ padding: '7px 8px' }}>Invoice No. / Type</th>
                      <th style={{ padding: '7px 8px' }}>Seller → Buyer</th>
                      <th style={{ padding: '7px 8px' }}>Amount</th>
                      <th style={{ padding: '7px 8px', whiteSpace: 'nowrap' }}>Date</th>
                      <th style={{ padding: '7px 8px' }}>Status</th>
                      <th style={{ padding: '7px 8px' }}>Source / Folder</th>
                      <th style={{ padding: '7px 8px', textAlign: 'right', whiteSpace: 'nowrap' }}>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleSubfolders.map((fld) => {
                      const isCW = fld.branch_id === null || fld.branch_id === undefined;
                      const itemSummary = formatFolderInvoiceSummary(fld, childrenByParent[fld.id], invoiceCountsByFolder);
                      return (
                        <tr
                          key={`inv-sub-row-${fld.id}`}
                          className="od-folder-row"
                          onClick={() => applyNavigationParams('folder', fld.id)}
                          style={{ borderBottom: '1px solid #f1f5f9' }}
                        >
                          {allowMoveInvoices && <td style={{ padding: '7px 6px' }} onClick={(e) => e.stopPropagation()} />}
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle' }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                              <IconOneDriveFolder isCompanyWide={isCW} size={22} />
                              <span style={{ fontWeight: 600, fontSize: 12.5, color: '#0f172a' }}>{fld.name}</span>
                            </div>
                          </td>
                          <td style={{ padding: '7px 8px', fontSize: 11.5, color: isCW ? '#0369a1' : '#334155' }}>
                            {isCW ? 'Company-Wide Folder' : (fld.branch_name || `Branch #${fld.branch_id}`)}
                          </td>
                          <td style={{ padding: '7px 8px', fontSize: 11.5, color: '#475569' }}>{itemSummary}</td>
                          <td style={{ padding: '7px 8px', fontSize: 11.5, color: '#64748b', whiteSpace: 'nowrap' }}>{formatDate(fld.created_at)}</td>
                          <td style={{ padding: '7px 8px' }}>
                            <span style={{ fontSize: 10.5, fontWeight: 600, color: '#92400e', backgroundColor: '#fef3c7', padding: '1px 6px', borderRadius: 4 }}>File folder</span>
                          </td>
                          <td style={{ padding: '7px 8px', fontSize: 11.5, color: '#94a3b8' }}>—</td>
                          <td style={{ padding: '7px 8px', textAlign: 'right', whiteSpace: 'nowrap' }} onClick={(e) => e.stopPropagation()}>
                            <button type="button" className="btn btn-secondary btn-sm" onClick={() => applyNavigationParams('folder', fld.id)} style={{ fontSize: 10.5, padding: '2px 7px' }}>
                              Open
                            </button>
                          </td>
                        </tr>
                      );
                    })}

                    {invoices.map((inv) => {
                      const isCopy = inv.kind === 'copy';
                      return (
                        <tr key={`${inv.kind}-${inv.id}`} style={{ borderBottom: '1px solid #f1f5f9' }}>
                          {allowMoveInvoices && (
                            <td style={{ padding: '7px 6px', textAlign: 'center' }} onClick={(e) => e.stopPropagation()}>
                              <input
                                type="checkbox"
                                checked={selectedInvoiceIds.has(inv.id)}
                                onChange={(e) => {
                                  setSelectedInvoiceIds((prev) => {
                                    const next = new Set(prev);
                                    if (e.target.checked) next.add(inv.id);
                                    else next.delete(inv.id);
                                    return next;
                                  });
                                }}
                              />
                            </td>
                          )}
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle' }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                              <span style={{ fontFamily: 'monospace', fontWeight: 600, fontSize: 11, color: inv.invoice_number ? '#ef233c' : '#64748b', backgroundColor: inv.invoice_number ? '#fff1f2' : '#f8fafc', padding: '1px 5px', borderRadius: 4, border: inv.invoice_number ? '1px solid #fecdd3' : '1px solid #e2e8f0' }}>
                                {inv.invoice_number || `(Draft #${inv.id})`}
                              </span>
                            </div>
                            <div style={{ fontSize: 10.5, color: isCopy ? '#0284c7' : '#16a34a', fontWeight: 600, marginTop: 2 }}>
                              {inv.invoice_type || 'Tax Invoice'} · {isCopy ? 'Standardised' : 'Sales Invoice'}
                            </div>
                          </td>
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle', maxWidth: 240 }}>
                            <div style={{ fontWeight: 600, fontSize: 12, color: '#0f172a', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }} title={inv.seller_name}>
                              {inv.seller_name || '—'}
                            </div>
                            <div style={{ fontSize: 11, color: '#64748b', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }} title={inv.buyer_name || inv.customer_name}>
                              → {inv.buyer_name || inv.customer_name || '—'}
                            </div>
                          </td>
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle', whiteSpace: 'nowrap' }}>
                            <strong style={{ fontSize: 12, color: inv.status === 'cancelled' ? '#94a3b8' : '#166534', textDecoration: inv.status === 'cancelled' ? 'line-through' : 'none' }}>
                              {formatCurrency(inv.grand_total, inv.currency)}
                            </strong>
                          </td>
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle', fontSize: 11.5, color: '#475569', whiteSpace: 'nowrap' }}>
                            {inv.invoice_date || formatDate(inv.created_at)}
                          </td>
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle', whiteSpace: 'nowrap' }}>
                            <span
                              style={{
                                fontSize: 10.5,
                                fontWeight: 600,
                                padding: '2px 6px',
                                borderRadius: 4,
                                textTransform: 'capitalize',
                                backgroundColor: inv.status === 'approved' || inv.status === 'available' ? '#f0fdf4' : inv.status === 'pending_approval' ? '#fffbeb' : inv.status === 'cancelled' ? '#fef2f2' : '#f1f5f9',
                                color: inv.status === 'approved' || inv.status === 'available' ? '#15803d' : inv.status === 'pending_approval' ? '#b45309' : inv.status === 'cancelled' ? '#b91c1c' : '#475569',
                              }}
                            >
                              {inv.status ? inv.status.replace('_', ' ') : 'available'}
                            </span>
                          </td>
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle', fontSize: 11 }}>
                            {isCopy && inv.document_id ? (
                              <button
                                type="button"
                                onClick={() => navigate(`/documents/${inv.document_id}`)}
                                style={{ background: 'none', border: 'none', padding: 0, color: '#ef233c', cursor: 'pointer', fontSize: 11, display: 'block', maxWidth: 140, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                                title={inv.original_filename}
                              >
                                📄 {inv.original_filename || `Doc #${inv.document_id}`}
                              </button>
                            ) : null}
                            <span style={{ color: '#64748b', fontSize: 10.5 }}>
                              📁 {inv.folder_name || 'Unfiled'}
                            </span>
                          </td>
                          <td style={{ padding: '7px 8px', verticalAlign: 'middle', textAlign: 'right', whiteSpace: 'nowrap' }}>
                            {renderInvoiceActions(inv, false)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>

        {/* 4. Explorer Status Bar */}
        <div className="win-status-bar">
          <div>
            {showRootFoldersOnly ? (
              <span>{rootFolders.length + 1} folder{rootFolders.length + 1 === 1 ? '' : 's'} (open a folder to view its invoices)</span>
            ) : (
              <span>
                {visibleSubfolders.length > 0 ? `${visibleSubfolders.length} subfolder${visibleSubfolders.length === 1 ? '' : 's'}, ` : ''}
                {invoices.length} invoice{invoices.length === 1 ? '' : 's'}
              </span>
            )}
          </div>
          <div className="win-view-switch">
            <button type="button" className={`win-view-btn${explorerViewMode === 'list' ? ' active' : ''}`} onClick={() => handleViewModeChange('list')} title="Details">
              <IconDetailsView />
            </button>
            <button type="button" className={`win-view-btn${explorerViewMode === 'grid' ? ' active' : ''}`} onClick={() => handleViewModeChange('grid')} title="Icons">
              <IconGridView />
            </button>
          </div>
        </div>
      </div>

      {/* Modal Quick Preview */}
      {previewInvoice && (
        <div
          style={{ position: 'fixed', inset: 0, background: 'rgba(15, 23, 42, 0.65)', backdropFilter: 'blur(4px)', zIndex: 1000, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '1.5rem' }}
          onClick={() => setPreviewInvoice(null)}
        >
          <div
            style={{ background: '#fff', borderRadius: 'var(--radius-lg)', width: '100%', maxWidth: '960px', height: '85vh', display: 'flex', flexDirection: 'column', boxShadow: 'var(--shadow-xl)', overflow: 'hidden' }}
            onClick={(e) => e.stopPropagation()}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '1rem 1.5rem', borderBottom: '1px solid var(--border)', background: 'var(--bg-subtle)' }}>
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                  <span style={{ fontSize: '0.75rem', fontWeight: 700, padding: '0.15rem 0.45rem', borderRadius: 'var(--radius-sm)', background: previewInvoice.kind === 'copy' ? '#e0f2fe' : '#ecfdf5', color: previewInvoice.kind === 'copy' ? '#0369a1' : '#047857' }}>
                    {previewInvoice.kind === 'copy' ? 'Standardised Supplier Copy' : 'Outbound Sales Invoice'}
                  </span>
                  <h3 style={{ fontSize: '1.125rem', fontWeight: 700, color: 'var(--text-primary)', margin: 0 }}>
                    {previewInvoice.invoice_number || `Invoice #${previewInvoice.id}`}
                  </h3>
                </div>
                <p style={{ fontSize: '0.8125rem', color: 'var(--text-muted)', margin: '0.2rem 0 0 0' }}>
                  {previewInvoice.seller_name} → {previewInvoice.buyer_name || previewInvoice.customer_name} · {formatCurrency(previewInvoice.grand_total, previewInvoice.currency)}
                </p>
              </div>
              <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
                <a
                  href={previewInvoice.kind === 'copy' ? api.getDirectInvoicePdfUrl(previewInvoice.id, true) : api.getSalesInvoicePdfUrl(previewInvoice.id, true)}
                  download={`invoice_${previewInvoice.id}.pdf`}
                  target="_blank"
                  rel="noreferrer"
                  className="btn btn-primary btn-sm"
                >
                  Download PDF
                </a>
                {previewInvoice.document_id && (
                  <button className="btn btn-secondary btn-sm" onClick={() => navigate(`/documents/${previewInvoice.document_id}`)}>
                    View Document
                  </button>
                )}
                <button className="btn btn-ghost btn-sm" style={{ padding: '0.2rem 0.6rem' }} onClick={() => setPreviewInvoice(null)}>
                  Close
                </button>
              </div>
            </div>
            <div style={{ flex: 1, background: '#525659' }}>
              <iframe
                src={previewInvoice.kind === 'copy' ? `${api.getDirectInvoicePdfUrl(previewInvoice.id)}#toolbar=0` : `${api.getSalesInvoicePdfUrl(previewInvoice.id)}#toolbar=0`}
                title={`Invoice ${previewInvoice.invoice_number || previewInvoice.id}`}
                style={{ width: '100%', height: '100%', border: 'none' }}
              />
            </div>
          </div>
        </div>
      )}

      {/* Review & Approve Modal */}
      {approvalModalInvoice && (
        <div
          style={{ position: 'fixed', inset: 0, background: 'rgba(15, 23, 42, 0.65)', backdropFilter: 'blur(4px)', zIndex: 1000, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '1.5rem' }}
          onClick={() => setApprovalModalInvoice(null)}
        >
          <div
            style={{ background: '#fff', borderRadius: 'var(--radius-lg)', width: '100%', maxWidth: '600px', padding: '1.75rem', boxShadow: 'var(--shadow-xl)' }}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 style={{ fontSize: '1.25rem', fontWeight: 700, margin: '0 0 0.5rem 0', color: 'var(--text-primary)' }}>
              Approve Outbound Sales Invoice
            </h3>
            <p style={{ fontSize: '0.875rem', color: 'var(--text-muted)', marginBottom: '1.25rem' }}>
              Approval will lock the invoice, assign the next consecutive invoice number, and generate the signed PDF.
            </p>
            <div style={{ background: 'var(--bg-subtle)', padding: '1rem', borderRadius: 'var(--radius-md)', marginBottom: '1.25rem', border: '1px solid var(--border)' }}>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0.75rem', fontSize: '0.875rem' }}>
                <div>
                  <span style={{ color: 'var(--text-muted)' }}>Customer:</span>{' '}
                  <strong>{approvalModalInvoice.customer_name || approvalModalInvoice.buyer_name}</strong>
                </div>
                <div>
                  <span style={{ color: 'var(--text-muted)' }}>Grand Total:</span>{' '}
                  <strong style={{ color: 'var(--brand)' }}>{formatCurrency(approvalModalInvoice.grand_total)}</strong>
                </div>
              </div>
              {user?.id === approvalModalInvoice.created_by && (
                <div style={{ marginTop: '0.75rem', padding: '0.5rem', background: '#fef2f2', border: '1px solid #fecaca', borderRadius: 'var(--radius-sm)', color: '#b91c1c', fontSize: '0.8125rem' }}>
                  ⚠️ <strong>Separation of Duties Enforced:</strong> You created this invoice. Another authorized administrator must approve it.
                </div>
              )}
            </div>
            <div style={{ marginBottom: '1.25rem' }}>
              <label className="form-label" style={{ fontWeight: 600 }}>Rejection Reason (if rejecting)</label>
              <textarea
                className="form-control"
                rows="2"
                placeholder="Optional explanation if sending back to draft..."
                value={rejectReason}
                onChange={(e) => setRejectReason(e.target.value)}
              />
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
              <button type="button" className="btn btn-secondary" onClick={() => setApprovalModalInvoice(null)}>Close</button>
              <button type="button" className="btn btn-ghost" style={{ color: 'var(--danger)', border: '1px solid var(--border)' }} onClick={handleReject} disabled={actionLoading}>
                Reject to Draft
              </button>
              <button type="button" className="btn btn-primary" onClick={handleApprove} disabled={actionLoading || user?.id === approvalModalInvoice.created_by}>
                {actionLoading ? 'Issuing…' : 'Approve & Issue'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Cancellation Modal */}
      {cancelModalInvoice && (
        <div
          style={{ position: 'fixed', inset: 0, background: 'rgba(15, 23, 42, 0.65)', backdropFilter: 'blur(4px)', zIndex: 1000, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '1.5rem' }}
          onClick={() => setCancelModalInvoice(null)}
        >
          <div
            style={{ background: '#fff', borderRadius: 'var(--radius-lg)', width: '100%', maxWidth: '520px', padding: '1.75rem', boxShadow: 'var(--shadow-xl)' }}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 style={{ fontSize: '1.25rem', fontWeight: 700, margin: '0 0 0.5rem 0', color: 'var(--danger)' }}>
              Cancel Invoice {cancelModalInvoice.invoice_number}
            </h3>
            <p style={{ fontSize: '0.875rem', color: 'var(--text-muted)', marginBottom: '1.25rem' }}>
              Cancelled invoices remain permanently recorded for GST audit trails. A cancellation reason is mandatory.
            </p>
            <div style={{ marginBottom: '1.25rem' }}>
              <label className="form-label" style={{ fontWeight: 600 }}>Cancellation Reason *</label>
              <textarea
                className="form-control"
                rows="3"
                placeholder="State the reason..."
                value={cancelReason}
                onChange={(e) => setCancelReason(e.target.value)}
                required
              />
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
              <button type="button" className="btn btn-secondary" onClick={() => setCancelModalInvoice(null)}>Back</button>
              <button type="button" className="btn btn-primary" style={{ background: 'var(--danger)', borderColor: 'var(--danger)' }} onClick={handleCancel} disabled={actionLoading || !cancelReason.trim()}>
                {actionLoading ? 'Cancelling…' : 'Confirm Cancellation'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Folder CRUD & Invoice Move Modals */}
      <CreateFolderModal
        isOpen={createFolderParent !== undefined}
        user={user}
        parentFolder={createFolderParent || null}
        branches={branches}
        onClose={() => setCreateFolderParent(undefined)}
        onSuccess={(created) => {
          setCreateFolderParent(undefined);
          if (created.parent_folder_id) {
            setExpandedFolderIds((prev) => new Set(prev).add(Number(created.parent_folder_id)));
          }
          loadFolderTreeAndSummary();
          if (folderMode === 'folder' && selectedFolderId) loadSelectedFolderDetail(selectedFolderId);
          setActionSuccess(`Created folder "${created.name}".`);
        }}
      />

      <RenameFolderModal
        isOpen={Boolean(renameFolderTarget)}
        folder={renameFolderTarget}
        onClose={() => setRenameFolderTarget(null)}
        onSuccess={(updated) => {
          setRenameFolderTarget(null);
          refreshAll();
          setActionSuccess(`Renamed folder to "${updated.name}".`);
        }}
      />

      <MoveFolderModal
        isOpen={Boolean(moveFolderTarget)}
        user={user}
        folder={moveFolderTarget}
        onClose={() => setMoveFolderTarget(null)}
        onSuccess={(updated) => {
          setMoveFolderTarget(null);
          setChildrenByParent((prev) => {
            const next = {};
            Object.entries(prev).forEach(([pid, list]) => {
              next[pid] = Array.isArray(list) ? list.filter((f) => Number(f.id) !== Number(updated.id)) : list;
            });
            return next;
          });
          if (updated.parent_folder_id) {
            setExpandedFolderIds((prev) => new Set(prev).add(Number(updated.parent_folder_id)));
          }
          refreshAll();
          setActionSuccess(`Moved folder "${updated.name}".`);
        }}
      />

      <CopyFolderModal
        isOpen={Boolean(copyFolderTarget)}
        user={user}
        folder={copyFolderTarget}
        onClose={() => setCopyFolderTarget(null)}
        onSuccess={(result) => {
          setCopyFolderTarget(null);
          refreshAll();
          setActionSuccess(`Copied ${result?.folders_copied || 1} folder(s).`);
        }}
      />

      <DeleteFolderModal
        isOpen={Boolean(deleteFolderTarget)}
        folder={deleteFolderTarget}
        onClose={() => setDeleteFolderTarget(null)}
        onSuccess={(deleted) => {
          setDeleteFolderTarget(null);
          setChildrenByParent((prev) => {
            const next = {};
            Object.entries(prev).forEach(([pid, list]) => {
              next[pid] = Array.isArray(list) ? list.filter((f) => Number(f.id) !== Number(deleted.id)) : list;
            });
            return next;
          });
          if (folderMode === 'folder' && Number(selectedFolderId) === Number(deleted.id)) {
            if (deleted.parent_folder_id) applyNavigationParams('folder', deleted.parent_folder_id);
            else applyNavigationParams('all', null);
          } else {
            refreshAll();
          }
          setActionSuccess(`Deleted folder "${deleted.name}".`);
        }}
      />

      <MoveInvoicesModal
        isOpen={Boolean(moveInvoicesTarget)}
        user={user}
        hasPermission={hasPermission}
        invoices={moveInvoicesTarget || []}
        branches={branches}
        onClose={() => setMoveInvoicesTarget(null)}
        onFolderCreated={() => loadFolderTreeAndSummary()}
        onSuccess={({ movedCount, targetFolder }) => {
          setMoveInvoicesTarget(null);
          setSelectedInvoiceIds(new Set());
          refreshAll();
          setActionSuccess(`Moved ${movedCount} invoice${movedCount === 1 ? '' : 's'} to ${targetFolder ? `"${targetFolder.name}"` : 'Unfiled'}.`);
        }}
      />
    </div>
  );
}
