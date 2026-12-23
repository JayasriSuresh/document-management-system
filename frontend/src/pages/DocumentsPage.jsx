import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useNavigate, useSearchParams, useLocation } from 'react-router-dom';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import ConfirmModal from '../components/ConfirmModal';
import BranchDashboardView from '../components/BranchDashboardView';
import StorageQuotaBar, { formatStorageBytes } from '../components/StorageQuotaBar';
import FolderSidebar from '../components/FolderSidebar';
import {
  CreateFolderModal,
  RenameFolderModal,
  MoveFolderModal,
  CopyFolderModal,
  DeleteFolderModal,
} from '../components/FolderManagementModals';
import {
  MoveDocumentsModal,
  CopyDocumentModal,
} from '../components/DocumentOrganizeModals';
import QuickFolderUploadModal from '../components/QuickFolderUploadModal';
import { INVOICE_TYPES } from '../constants/invoiceTypes';
import {
  canViewFolders,
  canManageFolders,
  canManageSpecificFolder,
  canCopySpecificFolder,
  canMoveDocuments,
  canInitiateDocumentMove,
  canInitiateDocumentCopy,
  isDocumentCopyReady,
  canUploadDocuments,
  isUploadableFolder,
  isFolderVisiblyEmpty,
  isBranchAdmin,
  isMasterAdmin,
} from '../utils/folderPermissions';
import { getRetentionWarning } from '../utils/retentionWarning';

export { INVOICE_TYPES };

const STATUS_COLORS = {
  UPLOADED:   'status-uploaded',
  PROCESSING: 'status-processing',
  COMPLETED:  'status-completed',
  FAILED:     'status-failed',
};

const STATUS_LABELS = {
  UPLOADED:   'Uploaded',
  PROCESSING: 'Processing',
  COMPLETED:  'Completed',
  FAILED:     'Failed',
};

function formatBytes(bytes) {
  if (!bytes) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDate(isoStr) {
  if (!isoStr) return '—';
  try {
    return new Date(isoStr).toLocaleDateString('en-IN', {
      day: '2-digit', month: 'short', year: 'numeric',
    });
  } catch {
    return isoStr;
  }
}

function formatFolderItemsSummary(folder, childList = null) {
  const docCount = Number(folder?.visible_document_count || 0);
  const subCount = Math.max(
    Number(folder?.child_folder_count || 0),
    Array.isArray(childList) ? childList.length : 0
  );
  if (subCount > 0 && docCount > 0) {
    return `${subCount} subfolder${subCount === 1 ? '' : 's'}, ${docCount} file${docCount === 1 ? '' : 's'}`;
  }
  if (subCount > 0) {
    return `${subCount} subfolder${subCount === 1 ? '' : 's'}`;
  }
  return `${docCount} file${docCount === 1 ? '' : 's'}`;
}

function getNonEmptyDeleteTooltip(folder, childList = null) {
  const docCount = Number(folder?.visible_document_count || 0);
  const subCount = Math.max(
    Number(folder?.child_folder_count || 0),
    Array.isArray(childList) ? childList.length : 0
  );
  const parts = [];
  if (subCount > 0) parts.push(`${subCount} subfolder${subCount === 1 ? '' : 's'}`);
  if (docCount > 0) parts.push(`${docCount} file${docCount === 1 ? '' : 's'}`);
  return parts.length > 0
    ? `Cannot delete: contains ${parts.join(' and ')}`
    : 'Cannot delete non-empty folder (contains files or subfolders)';
}

function formatIndianCurrency(amount, currency = 'INR') {
  if (amount === null || amount === undefined || isNaN(amount)) return null;
  try {
    return new Intl.NumberFormat('en-IN', {
      style: 'currency',
      currency: currency || 'INR',
      maximumFractionDigits: 2,
    }).format(amount);
  } catch {
    return `₹${Number(amount).toFixed(2)}`;
  }
}

/**
 * Safely parses and renders search snippets without dangerouslySetInnerHTML.
 * Backend emits snippets with [[HL]]matched term[[/HL]].
 */
function SearchSnippet({ snippet }) {
  if (!snippet) return null;

  const parts = [];
  const regex = /\[\[HL\]\](.*?)\[\[\/HL\]\]/g;
  let lastIndex = 0;
  let match;

  while ((match = regex.exec(snippet)) !== null) {
    if (match.index > lastIndex) {
      parts.push(snippet.substring(lastIndex, match.index));
    }
    parts.push(
      <mark
        key={match.index}
        style={{
          backgroundColor: '#fef08a',
          color: '#854d0e',
          fontWeight: 600,
          padding: '1px 3px',
          borderRadius: 2,
        }}
      >
        {match[1]}
      </mark>
    );
    lastIndex = regex.lastIndex;
  }
  if (lastIndex < snippet.length) {
    parts.push(snippet.substring(lastIndex));
  }

  return (
    <div
      style={{
        fontSize: 12,
        color: '#475569',
        marginTop: 5,
        lineHeight: 1.4,
        background: '#f8fafc',
        padding: '4px 8px',
        borderRadius: 4,
        borderLeft: '3px solid #3b82f6',
      }}
    >
      <span style={{ color: '#94a3b8', marginRight: 4 }}>Snippet:</span>
      "{parts}"
    </div>
  );
}

// SVG icons
const IconSearch = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>
  </svg>
);
const IconFilter = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3" />
  </svg>
);
const IconFilePdf = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/>
  </svg>
);
const IconFileImg = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/>
  </svg>
);
const IconFolder = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>
  </svg>
);
const IconArrow = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>
  </svg>
);
const IconRestore = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>
  </svg>
);
const IconOneDriveFolder = ({ isCompanyWide = false, isUnfiled = false, size = 56 }) => {
  const height = Math.round(size * 0.84);
  const tabFill = isUnfiled ? '#d97706' : (isCompanyWide ? '#0284c7' : '#0b69d4');
  const bodyFill = isUnfiled ? '#94a3b8' : (isCompanyWide ? '#4b749f' : '#6b7280');
  const bodyStroke = isUnfiled ? '#64748b' : (isCompanyWide ? '#3b5d82' : '#525866');
  return (
    <svg width={size} height={height} viewBox="0 0 64 54" fill="none" style={{ flexShrink: 0 }}>
      {/* Back Folder Tab */}
      <path
        d="M4 9C4 5.68629 6.68629 3 10 3H23.2C25.1 3 26.88 3.9 28.02 5.42L30.2 8.3C30.77 9.06 31.66 9.5 32.6 9.5H54C57.3137 9.5 60 12.1863 60 15.5V22H4V9Z"
        fill={tabFill}
      />
      {/* Front Folder Body */}
      <rect
        x="4"
        y="14"
        width="56"
        height="36"
        rx="5"
        fill={bodyFill}
        stroke={bodyStroke}
        strokeWidth="0.75"
      />
      {/* Subtle Top Edge Highlight */}
      <path
        d="M8 14.75H56"
        stroke="#ffffff"
        strokeOpacity="0.22"
        strokeWidth="1.2"
        strokeLinecap="round"
      />
    </svg>
  );
};
const IconFolderPlus = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M12 10v6"/><path d="M9 13h6"/><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>
  </svg>
);
const IconUpload = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>
  </svg>
);
const IconListView = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>
  </svg>
);
const IconGridView = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>
  </svg>
);
const IconSidebarTree = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/>
  </svg>
);
const IconArrowLeft = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>
  </svg>
);
const IconArrowRight = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>
  </svg>
);
const IconArrowUp = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/>
  </svg>
);
const IconThisPC = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#0284c7" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
  </svg>
);
const IconDrive = ({ color = '#0284c7' }) => (
  <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <rect x="2" y="5" width="20" height="14" rx="2" fill="#f8fafc"/><line x1="2" y1="14" x2="22" y2="14"/><circle cx="18" cy="16.5" r="0.9" fill={color}/>
  </svg>
);
const IconTrash = ({ size = 13 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <polyline points="3 6 5 6 21 6" />
    <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
    <path d="M10 11v6" />
    <path d="M14 11v6" />
    <path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2" />
  </svg>
);
const IconRecycleBin = () => (
  <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="#64748b" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>
  </svg>
);

const EMPTY_FILTERS = {
  dateFrom: '',
  dateTo: '',
  vendorName: '',
  invoiceNumber: '',
  gstin: '',
  amountMin: '',
  amountMax: '',
  documentTypeId: '',
  documentType: '',
  invoiceType: '',
  branchId: '',
  status: '',
};

export default function DocumentsPage({ isArchiveView = false }) {
  const { user, hasPermission } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();

  const [docs, setDocs] = useState([]);
  const [totalCount, setTotalCount] = useState(0);
  const [totalPages, setTotalPages] = useState(1);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const [search, setSearch] = useState('');
  const [inputVal, setInputVal] = useState('');
  
  const tabFromUrl = searchParams.get('tab');
  const urlFolderIdRaw = searchParams.get('folder_id');
  const urlUnfiledRaw = searchParams.get('unfiled');
  const urlFolderId = urlFolderIdRaw && /^\d+$/.test(urlFolderIdRaw) ? Number(urlFolderIdRaw) : null;
  const urlFolderMode = urlUnfiledRaw === 'true' ? 'unfiled' : (urlFolderId !== null ? 'folder' : 'all');

  const [viewTab, setViewTab] = useState(
    tabFromUrl === 'dashboard' ? 'dashboard' : (tabFromUrl === 'trash' ? 'trash' : 'active')
  );
  const [folderMode, setFolderMode] = useState(urlFolderMode);
  const [selectedFolderId, setSelectedFolderId] = useState(urlFolderId);

  useEffect(() => {
    const t = searchParams.get('tab');
    if (t === 'dashboard') {
      navigate('/branch-dashboard', { replace: true });
      return;
    }
    if (t === 'trash' && viewTab !== 'trash') {
      setViewTab('trash');
    } else if (!t && viewTab !== 'active') {
      setViewTab('active');
    }

    const fidRaw = searchParams.get('folder_id');
    const ufRaw = searchParams.get('unfiled');
    const nextTab = t === 'trash' ? 'trash' : 'active';
    const nextFid = fidRaw && /^\d+$/.test(fidRaw) ? Number(fidRaw) : null;
    const nextMode = ufRaw === 'true' ? 'unfiled' : (nextFid !== null ? 'folder' : 'all');
    if (nextMode !== folderMode || nextFid !== selectedFolderId) {
      setFolderMode(nextMode);
      setSelectedFolderId(nextFid);
      setPage(1);
    }
    // Keep Explorer history state synchronized with URL changes (including browser Back/Forward)
    setNavHistory((prev) => {
      const existingIdx = prev.findIndex(
        (item) => item.tab === nextTab && item.mode === nextMode && item.fid === nextFid
      );
      if (existingIdx !== -1) {
        setNavIndex(existingIdx);
        return prev;
      }
      const next = [...prev, { tab: nextTab, mode: nextMode, fid: nextFid }];
      setNavIndex(next.length - 1);
      return next;
    });
  }, [searchParams, navigate, viewTab, folderMode, selectedFolderId]);

  // Filter Panel state
  const [filterPanelOpen, setFilterPanelOpen] = useState(false);
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [activeFilters, setActiveFilters] = useState(EMPTY_FILTERS);
  const [branches, setBranches] = useState([]);
  const [companyDocTypes, setCompanyDocTypes] = useState([]);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [toast, setToast] = useState(null);
  const [restoreDocTarget, setRestoreDocTarget] = useState(null);
  const [restoring, setRestoring] = useState(false);
  const [permDeleteTarget, setPermDeleteTarget] = useState(null);
  const [permDeleting, setPermDeleting] = useState(false);
  const [storageSummary, setStorageSummary] = useState(null);

  // Track 2 Phase 2C Folder Navigation & Actions state
  const foldersEnabled = useMemo(() => canViewFolders(user, hasPermission) && !isMasterAdmin(user), [user, hasPermission]);
  const [rootFolders, setRootFolders] = useState([]);
  const [childrenByParent, setChildrenByParent] = useState({});
  const [expandedFolderIds, setExpandedFolderIds] = useState(() => new Set());
  const [loadingFolderRoots, setLoadingFolderRoots] = useState(false);
  const [loadingNodeIds, setLoadingNodeIds] = useState(() => new Set());
  const [unfiledCount, setUnfiledCount] = useState(0);
  const [trashUnfiledCount, setTrashUnfiledCount] = useState(null);
  const [trashCountsByFolder, setTrashCountsByFolder] = useState(null);
  const [resolvedFolderCache, setResolvedFolderCache] = useState({});
  const [folderError, setFolderError] = useState('');
  const [selectedFolderDetail, setSelectedFolderDetail] = useState(null);
  const failedFolderRecoveryRef = useRef(new Set());
  const [loadingFolderDetail, setLoadingFolderDetail] = useState(false);

  // Folder modals state
  const [createFolderParent, setCreateFolderParent] = useState(undefined); // undefined=closed, null=root, object=subfolder
  const [renameFolderTarget, setRenameFolderTarget] = useState(null);
  const [moveFolderTarget, setMoveFolderTarget] = useState(null);
  const [copyFolderTarget, setCopyFolderTarget] = useState(null);
  const [deleteFolderTarget, setDeleteFolderTarget] = useState(null);

  // Document organization state (selection + single/bulk move + copy)
  const [selectedDocIds, setSelectedDocIds] = useState(() => new Set());
  const [moveDocsTarget, setMoveDocsTarget] = useState(null); // array of Document objects
  const [copyDocTarget, setCopyDocTarget] = useState(null);
  const [quickUploadFolder, setQuickUploadFolder] = useState(null);

  // Windows "My Computer" Explorer UI preferences & Back/Forward history
  const [explorerViewMode, setExplorerViewMode] = useState(() => {
    try {
      return window?.localStorage?.getItem('dms_docs_view_v2') || 'grid';
    } catch {
      return 'grid';
    }
  });
  const [showFolderTree, setShowFolderTree] = useState(false);
  const [openFolderMenuId, setOpenFolderMenuId] = useState(null);
  const [navHistory, setNavHistory] = useState(() => [{ tab: viewTab, mode: folderMode, fid: selectedFolderId }]);
  const [navIndex, setNavIndex] = useState(0);

  const handleViewModeChange = (mode) => {
    setExplorerViewMode(mode);
    try {
      window?.localStorage?.setItem('dms_docs_view_v2', mode);
    } catch {
      // Ignore storage failures
    }
  };

  const showToast = useCallback((message, type = 'success') => {
    setToast({ message, type });
    setTimeout(() => setToast(null), 4000);
  }, []);

  const folderLookup = useMemo(() => {
    const map = { ...resolvedFolderCache };
    rootFolders.forEach((f) => { map[f.id] = f; });
    Object.values(childrenByParent).forEach((arr) => {
      (arr || []).forEach((f) => { map[f.id] = f; });
    });
    if (selectedFolderDetail) {
      map[selectedFolderDetail.id] = selectedFolderDetail;
    }
    return map;
  }, [resolvedFolderCache, rootFolders, childrenByParent, selectedFolderDetail]);

  const folderLookupRef = useRef({});
  folderLookupRef.current = folderLookup;
  const viewTabRef = useRef(viewTab);
  viewTabRef.current = viewTab;
  const applyNavRef = useRef(null);

  const loadStorageQuota = useCallback(() => {
    api.getCompanyStorage().then(setStorageSummary).catch(() => {});
  }, []);

  useEffect(() => {
    loadStorageQuota();
    api.getCompanyDocumentTypes('all')
      .then((res) => {
        if (Array.isArray(res)) setCompanyDocTypes(res);
      })
      .catch(() => {});
  }, [loadStorageQuota]);

  // Load branches for filter if admin
  useEffect(() => {
    if (user?.role === 'GLOBAL_ADMIN' || user?.role === 'ADMIN') {
      api.listCompanyBranches().then(data => {
        if (Array.isArray(data)) setBranches(data);
        else if (data?.items) setBranches(data.items);
      }).catch(() => {});
    }
  }, [user]);

  const loadFolderTreeAndUnfiled = useCallback(async () => {
    if (!foldersEnabled) return;
    setLoadingFolderRoots(true);
    setFolderError('');
    try {
      const [roots, unfiled] = await Promise.all([
        api.listFolders({ rootOnly: true, includeCounts: true }),
        api.getUnfiledSummary(),
      ]);
      setRootFolders(Array.isArray(roots) ? roots : []);
      setUnfiledCount(unfiled?.visible_document_count ?? 0);

      // Refresh any currently expanded folder children so counts stay accurate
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
  }, [foldersEnabled, expandedFolderIds]);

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
      // Ensure ancestors are expanded cleanly so deep-linked folders highlight in the tree
      const ancestorIds = (detail.breadcrumbs || []).slice(0, -1).map((b) => Number(b.id));
      if (ancestorIds.length > 0) {
        setExpandedFolderIds((prev) => {
          const next = new Set(prev);
          ancestorIds.forEach((aid) => next.add(aid));
          return next;
        });
        const missingAncestors = ancestorIds.filter((aid) => !childrenByParent[aid]);
        if (missingAncestors.length > 0) {
          const fetched = await Promise.all(
            missingAncestors.map(async (aid) => {
              try {
                const kids = await api.listFolders({ parentFolderId: aid, includeCounts: true });
                return [aid, Array.isArray(kids) ? kids : []];
              } catch {
                return null;
              }
            })
          );
          setChildrenByParent((prev) => {
            const next = { ...prev };
            fetched.forEach((entry) => {
              if (entry) next[entry[0]] = entry[1];
            });
            return next;
          });
        }
      }
    } catch (err) {
      setSelectedFolderDetail(null);
      if (err?.status === 404 || err?.status === 403) {
        const failedId = Number(fid);
        failedFolderRecoveryRef.current.add(failedId);
        const cachedNode = folderLookupRef.current[failedId];
        const fallbackParentId = cachedNode?.parent_folder_id ? Number(cachedNode.parent_folder_id) : null;
        const currentTab = viewTabRef.current;
        if (fallbackParentId && !failedFolderRecoveryRef.current.has(fallbackParentId)) {
          showToast('Selected folder is no longer available. Returned to parent folder.', 'warning');
          applyNavRef.current?.(currentTab, 'folder', fallbackParentId, false, true);
        } else {
          showToast('Selected folder is no longer available. Returned to All Documents.', 'warning');
          applyNavRef.current?.(currentTab, 'all', null, false, true);
        }
        setError('');
      } else {
        setError(err.message || 'Selected folder could not be opened.');
      }
    } finally {
      setLoadingFolderDetail(false);
    }
  }, [foldersEnabled, showToast]);

  const loadTrashCounts = useCallback(async () => {
    if (!foldersEnabled || viewTab !== 'trash') return;
    try {
      const data = await api.listDocuments({
        page: 1,
        pageSize: 100,
        includeDeleted: true,
        paginate: true,
      });
      const total = data?.total ?? 0;
      const items = Array.isArray(data?.items) ? data.items : [];
      if (total <= 100) {
        let uf = 0;
        const map = { __complete: true };
        items.forEach((d) => {
          if (d.folder_id === null || d.folder_id === undefined) {
            uf += 1;
          } else {
            const fid = Number(d.folder_id);
            map[fid] = (map[fid] || 0) + 1;
          }
        });
        setTrashUnfiledCount(uf);
        setTrashCountsByFolder(map);
        return;
      }

      // Large Trash (> 100 deleted docs): query exact Unfiled total + per-visible folder totals
      const visibleIds = new Set();
      rootFolders.forEach((f) => visibleIds.add(Number(f.id)));
      Object.values(childrenByParent).forEach((arr) => {
        (arr || []).forEach((f) => visibleIds.add(Number(f.id)));
      });
      if (selectedFolderId) visibleIds.add(Number(selectedFolderId));

      const [unfiledRes, ...folderResList] = await Promise.all([
        api.listDocuments({ page: 1, pageSize: 1, unfiledOnly: true, includeDeleted: true, paginate: true }),
        ...Array.from(visibleIds).map(async (fid) => {
          try {
            const r = await api.listDocuments({ page: 1, pageSize: 1, folderId: fid, includeDeleted: true, paginate: true });
            return [fid, r?.total ?? 0];
          } catch {
            return null;
          }
        }),
      ]);
      const map = { __complete: false };
      folderResList.forEach((entry) => {
        if (entry) map[entry[0]] = entry[1];
      });
      setTrashUnfiledCount(unfiledRes?.total ?? 0);
      setTrashCountsByFolder(map);
    } catch {
      // Reset on error so stale or active counts are never shown as Trash counts
      setTrashUnfiledCount(null);
      setTrashCountsByFolder(null);
    }
  }, [foldersEnabled, viewTab, rootFolders, childrenByParent, selectedFolderId]);

  useEffect(() => {
    if (viewTab === 'dashboard' || !foldersEnabled) return;
    loadFolderTreeAndUnfiled();
  }, [foldersEnabled, viewTab]);

  useEffect(() => {
    if (!foldersEnabled || viewTab !== 'trash') return;
    loadTrashCounts();
  }, [foldersEnabled, viewTab, loadTrashCounts]);

  // For Branch Admins viewing All Documents / Search, resolve any unloaded folder IDs in background
  // so nested branch folders become verified while nested Company-Wide folders remain disabled.
  useEffect(() => {
    if (!foldersEnabled || !isBranchAdmin(user) || docs.length === 0) return;
    const missingIds = [];
    const seen = new Set();
    docs.forEach((d) => {
      if (d.folder_id !== null && d.folder_id !== undefined) {
        const fid = Number(d.folder_id);
        if (!folderLookup[fid] && !seen.has(fid)) {
          seen.add(fid);
          missingIds.push(fid);
        }
      }
    });
    if (missingIds.length === 0) return;
    let cancelled = false;
    Promise.all(
      missingIds.slice(0, 20).map(async (fid) => {
        try {
          const detail = await api.getFolderDetail(fid);
          return detail ? [fid, detail] : null;
        } catch {
          return null;
        }
      })
    ).then((entries) => {
      if (cancelled) return;
      const valid = entries.filter(Boolean);
      if (valid.length === 0) return;
      setResolvedFolderCache((prev) => {
        const next = { ...prev };
        valid.forEach(([fid, detail]) => {
          next[fid] = detail;
        });
        return next;
      });
    });
    return () => {
      cancelled = true;
    };
  }, [foldersEnabled, user, docs, folderLookup]);

  useEffect(() => {
    if (viewTab === 'dashboard' || !foldersEnabled) return;
    if (folderMode === 'folder' && selectedFolderId) {
      loadSelectedFolderDetail(selectedFolderId);
    } else {
      setSelectedFolderDetail(null);
    }
  }, [foldersEnabled, viewTab, folderMode, selectedFolderId, loadSelectedFolderDetail]);

  const handleToggleExpandFolder = async (folder) => {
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
        setChildrenByParent((prev) => ({
          ...prev,
          [fid]: Array.isArray(kids) ? kids : [],
        }));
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

  const applyNavigationParams = useCallback((nextTab, nextMode, nextFid, recordHistory = true, replaceUrl = false) => {
    const params = {};
    if (nextTab === 'trash') params.tab = 'trash';
    if (nextMode === 'unfiled') {
      params.unfiled = 'true';
    } else if (nextMode === 'folder' && nextFid !== null && nextFid !== undefined) {
      params.folder_id = String(nextFid);
    }
    const normalizedFid = nextMode === 'folder' ? Number(nextFid) : null;
    if (normalizedFid !== null && !failedFolderRecoveryRef.current.has(normalizedFid)) {
      failedFolderRecoveryRef.current.clear();
    } else if (nextMode !== 'folder') {
      failedFolderRecoveryRef.current.clear();
    }
    if (recordHistory) {
      setNavHistory((prev) => {
        const sliced = prev.slice(0, navIndex + 1);
        const last = sliced[sliced.length - 1];
        if (last && last.tab === nextTab && last.mode === nextMode && last.fid === normalizedFid) {
          return sliced;
        }
        const updated = [...sliced, { tab: nextTab, mode: nextMode, fid: normalizedFid }];
        setNavIndex(updated.length - 1);
        return updated;
      });
    }
    setPage(1);
    setSelectedDocIds(new Set());
    setFolderMode(nextMode);
    setSelectedFolderId(normalizedFid);
    setSearchParams(params, { replace: replaceUrl });
  }, [setSearchParams, navIndex]);
  applyNavRef.current = applyNavigationParams;

  const handleExplorerBack = () => {
    if (navIndex <= 0) return;
    navigate(-1);
  };

  const handleExplorerForward = () => {
    if (navIndex >= navHistory.length - 1) return;
    navigate(1);
  };

  const fetchDocs = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const data = await api.listDocuments({
        page,
        pageSize,
        search,
        status: activeFilters.status || undefined,
        branchId: activeFilters.branchId || undefined,
        dateFrom: activeFilters.dateFrom || undefined,
        dateTo: activeFilters.dateTo || undefined,
        vendorName: activeFilters.vendorName || undefined,
        invoiceNumber: activeFilters.invoiceNumber || undefined,
        gstin: activeFilters.gstin || undefined,
        amountMin: activeFilters.amountMin || undefined,
        amountMax: activeFilters.amountMax || undefined,
        documentTypeId: activeFilters.documentTypeId || undefined,
        documentType: activeFilters.documentType || undefined,
        invoiceType: activeFilters.invoiceType || undefined,
        folderId: folderMode === 'folder' ? selectedFolderId : undefined,
        unfiledOnly: folderMode === 'unfiled',
        includeDeleted: viewTab === 'trash',
        paginate: true,
      });

      if (data && data.items) {
        setDocs(data.items);
        setTotalCount(data.total);
        setTotalPages(data.total_pages || 1);
      } else if (Array.isArray(data)) {
        setDocs(data);
        setTotalCount(data.length);
        setTotalPages(1);
      }
    } catch (err) {
      if ((err?.status === 404 || err?.status === 403) && folderMode === 'folder' && selectedFolderId) {
        failedFolderRecoveryRef.current.add(Number(selectedFolderId));
        setSelectedFolderDetail(null);
        setError('');
        applyNavigationParams(viewTab, 'all', null, false, true);
      } else {
        setError(err.message || 'Failed to fetch documents.');
      }
    } finally {
      setLoading(false);
    }
  }, [page, pageSize, search, activeFilters, viewTab, folderMode, selectedFolderId, applyNavigationParams]);

  useEffect(() => {
    if (viewTab === 'dashboard') return;
    fetchDocs();
    const interval = setInterval(() => {
      fetchDocs();
    }, 5000);
    return () => clearInterval(interval);
  }, [fetchDocs, viewTab]);

  const handleSearchSubmit = (e) => {
    e.preventDefault();
    setPage(1);
    setSearch(inputVal);
  };

  const handleApplyFilters = () => {
    setActiveFilters({ ...filters });
    setPage(1);
  };

  const handleResetFilters = () => {
    setFilters(EMPTY_FILTERS);
    setActiveFilters(EMPTY_FILTERS);
    setInputVal('');
    setSearch('');
    setPage(1);
  };

  const handleRemoveSingleFilter = (key) => {
    const updated = { ...activeFilters, [key]: '' };
    setFilters(prev => ({ ...prev, [key]: '' }));
    setActiveFilters(updated);
    setPage(1);
  };

  const handleTabChange = (newTab) => {
    if (newTab === 'dashboard') {
      navigate('/branch-dashboard');
      return;
    }
    if (newTab === 'trash' && (filters.status || activeFilters.status)) {
      setFilters((prev) => ({ ...prev, status: '' }));
      setActiveFilters((prev) => ({ ...prev, status: '' }));
    }
    setViewTab(newTab);
    setDocs([]);
    applyNavigationParams(newTab, folderMode, selectedFolderId);
  };

  const handleRestore = async () => {
    if (!restoreDocTarget) return;
    setRestoring(true);
    try {
      await api.restoreDocument(restoreDocTarget.id);
      setRestoreDocTarget(null);
      fetchDocs();
      loadStorageQuota();
      loadFolderTreeAndUnfiled();
      loadTrashCounts();
      if (folderMode === 'folder' && selectedFolderId) {
        loadSelectedFolderDetail(selectedFolderId);
      }
      showToast('Document restored successfully.', 'success');
    } catch (err) {
      setError(err.message || 'Failed to restore document.');
      setRestoreDocTarget(null);
    } finally {
      setRestoring(false);
    }
  };

  const handlePermanentDelete = async () => {
    if (!permDeleteTarget) return;
    setPermDeleting(true);
    setError('');
    try {
      await api.permanentlyDeleteDocument(permDeleteTarget.id);
      setPermDeleteTarget(null);
      fetchDocs();
      loadStorageQuota();
      loadFolderTreeAndUnfiled();
      loadTrashCounts();
      if (folderMode === 'folder' && selectedFolderId) {
        loadSelectedFolderDetail(selectedFolderId);
      }
      showToast('Document permanently deleted.', 'success');
    } catch (err) {
      setError(err.message || 'Failed to permanently delete document.');
      setPermDeleteTarget(null);
    } finally {
      setPermDeleting(false);
    }
  };

  const canPermanentDelete = hasPermission('document.permanent_delete');
  const allowMoveDocs = viewTab === 'active' && canMoveDocuments(user, hasPermission);

  const selectedDocObjects = useMemo(
    () =>
      docs.filter((d) => {
        if (!selectedDocIds.has(d.id)) return false;
        const srcFld = d.folder_id ? (folderLookup[d.folder_id] || null) : null;
        return canInitiateDocumentMove(user, hasPermission, d, srcFld);
      }),
    [docs, selectedDocIds, folderLookup, user, hasPermission]
  );

  const activeFilterCount = Object.entries(activeFilters).filter(([_, v]) => Boolean(v)).length;
  const canViewBranchDashboard = hasPermission('branch.view') || user?.role === 'ADMIN' || user?.role === 'GLOBAL_ADMIN';

  const uploadTargetUrl = folderMode === 'folder' && selectedFolderId && isUploadableFolder(user, selectedFolderDetail)
    ? `/upload?folder_id=${selectedFolderId}`
    : '/upload';

  const visibleSubfolders = useMemo(() => {
    if (!foldersEnabled || viewTab !== 'active' || search || activeFilterCount > 0 || page !== 1) {
      return [];
    }
    if (folderMode === 'all') {
      return rootFolders;
    }
    if (folderMode === 'folder' && selectedFolderId) {
      return Array.isArray(selectedFolderDetail?.children)
        ? selectedFolderDetail.children
        : (childrenByParent[Number(selectedFolderId)] || []);
    }
    return [];
  }, [
    foldersEnabled,
    viewTab,
    search,
    activeFilterCount,
    page,
    folderMode,
    selectedFolderId,
    selectedFolderDetail,
    rootFolders,
    childrenByParent,
  ]);

  const canCreateHere = useMemo(() => {
    if (!foldersEnabled || viewTab !== 'active') return false;
    if (folderMode === 'folder' && selectedFolderDetail) {
      return canManageSpecificFolder(user, hasPermission, selectedFolderDetail) && (selectedFolderDetail.depth || 1) < 10;
    }
    return canManageFolders(user, hasPermission);
  }, [foldersEnabled, viewTab, folderMode, selectedFolderDetail, user, hasPermission]);

  const quotaLimit = Number(storageSummary?.limit_bytes || 0);
  const quotaUsed = Number(storageSummary?.used_bytes || 0) + Number(storageSummary?.reserved_bytes || 0);
  const quotaPct = quotaLimit > 0 ? Math.min(100, (quotaUsed / quotaLimit) * 100) : 0;

  return (
    <div className="page-content">
      {toast && (
        <div
          role="status"
          style={{
            position: 'fixed',
            top: 20,
            right: 24,
            zIndex: 10001,
            padding: '10px 16px',
            borderRadius: 8,
            backgroundColor: toast.type === 'error' ? '#dc2626' : '#16a34a',
            color: '#ffffff',
            fontSize: 13,
            fontWeight: 600,
            boxShadow: '0 4px 12px rgba(0,0,0,0.15)',
          }}
        >
          {toast.message}
        </div>
      )}

      {/* Windows "My Computer" Header + Tabs */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap', marginBottom: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' }}>
          <h2 className="page-title" style={{ fontSize: '19px', fontWeight: 700, margin: 0, color: '#0f172a', letterSpacing: '-0.015em' }}>
            {viewTab === 'dashboard'
              ? 'Branch Operational Dashboard'
              : (isArchiveView || location.pathname.startsWith('/company/documents'))
              ? 'Company Document Archive'
              : (user?.role === 'GLOBAL_ADMIN' ? 'Documents' : user?.role === 'ADMIN' ? `${user?.tenant_name} — Documents` : 'My Documents')}
          </h2>

          <div className="docs-tabs-bar" style={{ display: 'flex', gap: 2, backgroundColor: '#f1f5f9', padding: 3, borderRadius: 7, border: '1px solid #e2e8f0' }}>
            <button
              onClick={() => handleTabChange('active')}
              style={{
                padding: '4px 11px',
                border: 'none',
                borderRadius: 5,
                background: viewTab === 'active' ? '#ffffff' : 'transparent',
                boxShadow: viewTab === 'active' ? '0 1px 2px rgba(15,23,42,0.08)' : 'none',
                fontWeight: 600,
                fontSize: '12px',
                cursor: 'pointer',
                color: viewTab === 'active' ? '#0f172a' : '#64748b',
              }}
            >
              Active Documents
            </button>
            <button
              onClick={() => handleTabChange('trash')}
              style={{
                padding: '4px 11px',
                border: 'none',
                borderRadius: 5,
                background: viewTab === 'trash' ? '#ffffff' : 'transparent',
                boxShadow: viewTab === 'trash' ? '0 1px 2px rgba(15,23,42,0.08)' : 'none',
                fontWeight: 600,
                fontSize: '12px',
                cursor: 'pointer',
                color: viewTab === 'trash' ? '#0f172a' : '#64748b',
              }}
            >
              Recycle Bin / Trash
            </button>
          </div>
        </div>

        {/* Inline Storage Pill when healthy */}
        {viewTab !== 'dashboard' && storageSummary && !(storageSummary.is_warning || storageSummary.is_over_quota) && (
          <div
            className="docs-quota-pill"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 8,
              backgroundColor: '#ffffff',
              border: '1px solid #cbd5e1',
              borderRadius: 6,
              padding: '4px 10px',
              fontSize: '11.5px',
              color: '#334155',
            }}
            title={
              storageSummary?.trash_retention_days
                ? `Trash auto-purges after ${storageSummary.trash_retention_days} days`
                : 'Trash auto-purges after configured retention period'
            }
          >
            <span style={{ fontWeight: 600, color: '#0f172a' }}>Drive Quota:</span>
            <div style={{ width: 64, height: 6, backgroundColor: '#e2e8f0', borderRadius: 2, overflow: 'hidden' }}>
              <div style={{ width: `${Math.max(quotaUsed > 0 ? 3 : 0, quotaPct)}%`, height: '100%', backgroundColor: '#0284c7' }} />
            </div>
            <span style={{ fontWeight: 600 }}>{formatStorageBytes(quotaUsed)}</span>
            <span style={{ color: '#94a3b8' }}>/ {formatStorageBytes(quotaLimit)}</span>
          </div>
        )}
      </div>

      {/* Prominent Quota Banner only when Warning or Over Quota */}
      {viewTab !== 'dashboard' && storageSummary && (storageSummary.is_warning || storageSummary.is_over_quota) && (
        <StorageQuotaBar summary={storageSummary} compact />
      )}

      {viewTab === 'dashboard' ? (
        <BranchDashboardView
          branchesList={branches}
          onNavigateToDocs={() => handleTabChange('active')}
        />
      ) : (
        <div className="win-explorer-window" onClick={() => openFolderMenuId && setOpenFolderMenuId(null)}>
          {/* 1. Windows File Explorer Address & Search Bar */}
          <div className="win-address-bar">
            <div className="win-nav-btns">
              <button
                type="button"
                className="win-icon-btn"
                onClick={handleExplorerBack}
                disabled={navIndex <= 0}
                title="Back"
                aria-label="Back"
              >
                <IconArrowLeft />
              </button>
              <button
                type="button"
                className="win-icon-btn"
                onClick={handleExplorerForward}
                disabled={navIndex >= navHistory.length - 1}
                title="Forward"
                aria-label="Forward"
              >
                <IconArrowRight />
              </button>
              <button
                type="button"
                className="win-icon-btn"
                disabled={folderMode === 'all' && viewTab === 'active'}
                onClick={() => {
                  if (folderMode === 'folder' && selectedFolderDetail?.parent_folder_id) {
                    applyNavigationParams(viewTab, 'folder', selectedFolderDetail.parent_folder_id);
                  } else {
                    applyNavigationParams(viewTab, 'all', null);
                  }
                }}
                title="Up one level"
                aria-label="Up one level"
              >
                <IconArrowUp />
              </button>
            </div>

            {/* Classic Address Well */}
            <nav aria-label="Folder breadcrumbs" className="win-address-well">
              <IconThisPC />
              <span style={{ color: '#94a3b8', fontSize: 12 }}>›</span>
              <button
                type="button"
                className={`win-address-crumb${folderMode === 'all' ? ' current' : ''}`}
                onClick={() => applyNavigationParams(viewTab, 'all', null)}
              >
                {viewTab === 'trash' ? 'Recycle Bin' : 'All Documents'}
              </button>

              {foldersEnabled && folderMode === 'unfiled' && (
                <>
                  <span style={{ color: '#94a3b8', fontSize: 12 }}>›</span>
                  <span className="win-address-crumb current" style={{ cursor: 'default' }}>
                    Unfiled ({viewTab === 'trash' ? (trashUnfiledCount ?? '…') : unfiledCount})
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
                              onClick={() => applyNavigationParams(viewTab, 'folder', crumb.id)}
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
                        padding: '1px 6px',
                        borderRadius: 4,
                        backgroundColor: selectedFolderDetail.branch_id === null ? '#e0f2fe' : '#fef3c7',
                        color: selectedFolderDetail.branch_id === null ? '#0369a1' : '#92400e',
                      }}
                    >
                      {selectedFolderDetail.branch_id === null
                        ? 'Company-Wide'
                        : selectedFolderDetail.branch_name || `Branch #${selectedFolderDetail.branch_id}`}
                    </span>
                  </>
                ) : null
              )}
            </nav>

            {/* Explorer Search Box */}
            <form onSubmit={handleSearchSubmit} className="win-search-box">
              <span style={{ color: '#64748b', display: 'inline-flex', marginRight: 6 }}><IconSearch /></span>
              <input
                type="text"
                value={inputVal}
                onChange={e => setInputVal(e.target.value)}
                placeholder={
                  folderMode === 'folder' && selectedFolderDetail
                    ? `Search ${selectedFolderDetail.name}…`
                    : 'Search files, invoice #, GSTIN'
                }
                style={{
                  border: 'none',
                  background: 'transparent',
                  outline: 'none',
                  fontSize: '12px',
                  flex: 1,
                  minWidth: 0,
                  color: '#0f172a',
                }}
              />
              {inputVal && (
                <button
                  type="button"
                  onClick={() => { setInputVal(''); setSearch(''); setPage(1); }}
                  style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#64748b', fontSize: 14, padding: '0 4px' }}
                  title="Clear search"
                >
                  ×
                </button>
              )}
              <button
                type="submit"
                style={{
                  border: 'none',
                  background: '#e2e8f0',
                  color: '#334155',
                  borderRadius: 4,
                  fontSize: '11px',
                  fontWeight: 600,
                  padding: '2px 7px',
                  cursor: 'pointer',
                }}
              >
                Go
              </button>
            </form>
          </div>

          {/* 2. Windows Explorer Command Ribbon */}
          <div className="win-ribbon-bar">
            <div className="win-cmd-group win-ribbon-actions">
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

              {canUploadDocuments(user, hasPermission) && viewTab === 'active' && (() => {
                const insideUploadableFolder = Boolean(
                  folderMode === 'folder' && selectedFolderDetail && isUploadableFolder(user, selectedFolderDetail)
                );
                return (
                  <button
                    type="button"
                    className="win-cmd-btn"
                    style={{ borderColor: '#cbd5e1', background: '#ffffff' }}
                    onClick={() => {
                      if (insideUploadableFolder) {
                        setQuickUploadFolder(selectedFolderDetail);
                      } else {
                        navigate(uploadTargetUrl);
                      }
                    }}
                  >
                    <IconUpload />
                    <span>{insideUploadableFolder ? 'Upload here' : 'Upload'}</span>
                  </button>
                );
              })()}

              {allowMoveDocs && selectedDocObjects.length > 0 ? (
                <>
                  <span className="win-cmd-sep" />
                  <span style={{ fontSize: 11.5, fontWeight: 700, color: '#1d4ed8', padding: '0 4px' }}>
                    {selectedDocObjects.length} selected
                  </span>
                  <button
                    type="button"
                    className="win-cmd-btn win-cmd-btn-active"
                    onClick={() => setMoveDocsTarget(selectedDocObjects)}
                  >
                    Move to
                  </button>
                  <button
                    type="button"
                    className="win-cmd-btn"
                    onClick={() => setSelectedDocIds(new Set())}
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
                      const folderEmpty = isFolderVisiblyEmpty(selectedFolderDetail, selectedFolderDetail.children) && totalCount === 0 && docs.length === 0;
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
                          title={folderEmpty ? 'Delete empty folder' : getNonEmptyDeleteTooltip(selectedFolderDetail, selectedFolderDetail.children)}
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

            <div className="win-cmd-group win-ribbon-controls" style={{ marginLeft: 'auto' }}>
              <span className="win-mobile-break" aria-hidden="true" />
              <button
                type="button"
                onClick={() => setFilterPanelOpen(open => !open)}
                className={`win-cmd-btn win-cmd-filter${filterPanelOpen || activeFilterCount > 0 ? ' win-cmd-btn-active' : ''}`}
                style={{ borderColor: '#cbd5e1' }}
              >
                <IconFilter />
                <span>Filters{activeFilterCount > 0 ? ` (${activeFilterCount})` : ''}</span>
              </button>

              {viewTab === 'active' && (
                <select
                  className="win-cmd-select-status"
                  value={activeFilters.status}
                  onChange={(e) => {
                    const val = e.target.value;
                    setFilters(f => ({ ...f, status: val }));
                    setActiveFilters(f => ({ ...f, status: val }));
                    setPage(1);
                  }}
                  style={{
                    padding: '0 7px',
                    borderRadius: 4,
                    border: '1px solid #cbd5e1',
                    background: '#fff',
                    fontSize: '12px',
                    cursor: 'pointer',
                    height: '28px',
                  }}
                >
                  <option value="">All Statuses</option>
                  <option value="COMPLETED">Completed</option>
                  <option value="PROCESSING">Processing</option>
                  <option value="UPLOADED">Uploaded</option>
                  <option value="FAILED">Failed</option>
                </select>
              )}

              <select
                className="win-cmd-select-pagesize"
                value={pageSize}
                onChange={(e) => { setPageSize(Number(e.target.value)); setPage(1); }}
                style={{
                  padding: '0 7px',
                  borderRadius: 4,
                  border: '1px solid #cbd5e1',
                  background: '#fff',
                  fontSize: '12px',
                  cursor: 'pointer',
                  height: '28px',
                }}
              >
                <option value="10">10 / pg</option>
                <option value="20">20 / pg</option>
                <option value="50">50 / pg</option>
                <option value="100">100 / pg</option>
              </select>

              {foldersEnabled && (
                <button
                  type="button"
                  className={`win-cmd-btn win-cmd-navpane${showFolderTree ? ' win-cmd-btn-active' : ''}`}
                  style={{ borderColor: '#cbd5e1' }}
                  onClick={() => setShowFolderTree((v) => !v)}
                  title="Toggle Navigation Pane"
                >
                  <IconSidebarTree />
                  <span className="win-navpane-label">Navigation pane</span>
                </button>
              )}

              <div className="win-view-switch" role="group" aria-label="Explorer layout mode">
                <button
                  type="button"
                  className={explorerViewMode === 'list' ? 'active' : ''}
                  onClick={() => handleViewModeChange('list')}
                  title="Details list view"
                >
                  <IconListView />
                  <span>Details</span>
                </button>
                <button
                  type="button"
                  className={explorerViewMode === 'grid' ? 'active' : ''}
                  onClick={() => handleViewModeChange('grid')}
                  title="Large icons view"
                >
                  <IconGridView />
                  <span>Icons</span>
                </button>
              </div>
            </div>
          </div>

          {/* 3. Windows Split Explorer Frame: Left Navigation Pane + Main File Pane */}
          <div className={foldersEnabled ? `folders-workspace-grid${showFolderTree ? ' tree-open' : ''}` : undefined}>
            {foldersEnabled && showFolderTree && (
              <div className="win-nav-pane">
                <FolderSidebar
                  docked={true}
                  user={user}
                  hasPermission={hasPermission}
                  folderMode={folderMode}
                  selectedFolderId={selectedFolderId}
                  rootFolders={rootFolders}
                  childrenByParent={childrenByParent}
                  expandedIds={expandedFolderIds}
                  loadingRoots={loadingFolderRoots}
                  loadingNodeIds={loadingNodeIds}
                  unfiledCount={viewTab === 'trash' ? trashUnfiledCount : unfiledCount}
                  countMode={viewTab === 'trash' ? 'trash' : 'active'}
                  trashCountsByFolder={trashCountsByFolder}
                  folderError={folderError}
                  onSelectAll={() => applyNavigationParams(viewTab, 'all', null)}
                  onSelectUnfiled={() => applyNavigationParams(viewTab, 'unfiled', null)}
                  onSelectFolder={(fld) => applyNavigationParams(viewTab, 'folder', fld.id)}
                  onToggleExpand={handleToggleExpandFolder}
                  onCreateFolder={(parent) => setCreateFolderParent(parent)}
                  onRenameFolder={(fld) => setRenameFolderTarget(fld)}
                  onMoveFolder={(fld) => setMoveFolderTarget(fld)}
                  onCopyFolder={(fld) => setCopyFolderTarget(fld)}
                  onDeleteFolder={(fld) => setDeleteFolderTarget(fld)}
                  onRetry={loadFolderTreeAndUnfiled}
                />
              </div>
            )}

            <div className="win-main-pane">
              <div style={{ padding: '10px 14px', flex: 1 }}>

      {/* Expandable Advanced Filters Panel */}
      {filterPanelOpen && (
        <div
          style={{
            backgroundColor: '#ffffff',
            border: '1px solid #cbd5e1',
            borderRadius: 6,
            padding: 12,
            marginBottom: 12,
            boxShadow: '0 2px 4px -1px rgba(0, 0, 0, 0.05)',
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
            <h4 style={{ margin: 0, fontSize: 13, fontWeight: 600, color: '#1e293b' }}>Structured Filters</h4>
            <span style={{ fontSize: 11.5, color: '#64748b' }}>Combine multiple filters to refine your search</span>
          </div>

          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fill, minmax(180px, 1fr))',
              gap: 10,
              marginBottom: 10,
            }}
          >
            {/* Vendor Name */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Vendor / Seller Name
              </label>
              <input
                type="text"
                placeholder="e.g. Lucky Computers"
                value={filters.vendorName}
                onChange={e => setFilters({ ...filters, vendorName: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* Invoice Number */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Invoice Number
              </label>
              <input
                type="text"
                placeholder="e.g. LC-25-26/4280"
                value={filters.invoiceNumber}
                onChange={e => setFilters({ ...filters, invoiceNumber: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* GSTIN */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                GSTIN
              </label>
              <input
                type="text"
                placeholder="e.g. 33BLAPS0819R1ZQ"
                value={filters.gstin}
                onChange={e => setFilters({ ...filters, gstin: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* Amount Min */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Min Amount (₹)
              </label>
              <input
                type="text"
                placeholder="e.g. 50,000"
                value={filters.amountMin}
                onChange={e => setFilters({ ...filters, amountMin: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* Amount Max */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Max Amount (₹)
              </label>
              <input
                type="text"
                placeholder="e.g. 1,00,000"
                value={filters.amountMax}
                onChange={e => setFilters({ ...filters, amountMax: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* Date From */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Date From
              </label>
              <input
                type="date"
                value={filters.dateFrom}
                onChange={e => setFilters({ ...filters, dateFrom: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* Date To */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Date To
              </label>
              <input
                type="date"
                value={filters.dateTo}
                onChange={e => setFilters({ ...filters, dateTo: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1' }}
              />
            </div>

            {/* Company Document Type */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Document Type
              </label>
              <select
                value={filters.documentTypeId}
                onChange={e => setFilters({ ...filters, documentTypeId: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1', background: '#fff' }}
              >
                <option value="">All Document Types</option>
                {companyDocTypes.map(dt => (
                  <option key={dt.id} value={dt.id}>
                    {dt.name}{!dt.is_active ? ' (Inactive)' : ''}
                  </option>
                ))}
              </select>
            </div>

            {/* Invoice Type */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                Invoice Type
              </label>
              <select
                value={filters.invoiceType}
                onChange={e => setFilters({ ...filters, invoiceType: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1', background: '#fff' }}
              >
                <option value="">All Invoice Types</option>
                {INVOICE_TYPES.map(t => (
                  <option key={t} value={t}>{t}</option>
                ))}
              </select>
            </div>

            {/* Document / File Format */}
            <div>
              <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                File Format
              </label>
              <select
                value={filters.documentType}
                onChange={e => setFilters({ ...filters, documentType: e.target.value })}
                style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1', background: '#fff' }}
              >
                <option value="">All Formats</option>
                <option value="pdf">PDF Documents</option>
                <option value="image">Image Files</option>
              </select>
            </div>

            {/* Branch Selector (for Admins with branches) */}
            {branches.length > 0 && (
              <div>
                <label style={{ display: 'block', fontSize: 11, fontWeight: 500, color: '#475569', marginBottom: 3 }}>
                  Branch
                </label>
                <select
                  value={filters.branchId}
                  onChange={e => setFilters({ ...filters, branchId: e.target.value })}
                  style={{ width: '100%', padding: '5px 8px', fontSize: 12, borderRadius: 5, border: '1px solid #cbd5e1', background: '#fff' }}
                >
                  <option value="">All Assigned Branches</option>
                  {branches.map(b => (
                    <option key={b.id} value={b.id}>{b.name}</option>
                  ))}
                </select>
              </div>
            )}
          </div>

          <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end', borderTop: '1px solid #f1f5f9', paddingTop: 10 }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={handleResetFilters}
              style={{ fontSize: '11.5px', padding: '4px 10px' }}
            >
              Reset All
            </button>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              onClick={handleApplyFilters}
              style={{ fontSize: '11.5px', padding: '4px 10px' }}
            >
              Apply Filters
            </button>
          </div>
        </div>
      )}

      {/* Active Filter Chips */}
      {activeFilterCount > 0 && (
        <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap', marginBottom: 10 }}>
          <span style={{ fontSize: 11.5, color: '#64748b', fontWeight: 600 }}>Active Filters:</span>
          {activeFilters.vendorName && (
            <span className="badge" style={{ backgroundColor: '#e0f2fe', color: '#0369a1', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Vendor: {activeFilters.vendorName}
              <button type="button" onClick={() => handleRemoveSingleFilter('vendorName')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#0369a1', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.invoiceNumber && (
            <span className="badge" style={{ backgroundColor: '#e0f2fe', color: '#0369a1', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Invoice #: {activeFilters.invoiceNumber}
              <button type="button" onClick={() => handleRemoveSingleFilter('invoiceNumber')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#0369a1', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.gstin && (
            <span className="badge" style={{ backgroundColor: '#e0f2fe', color: '#0369a1', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              GSTIN: {activeFilters.gstin}
              <button type="button" onClick={() => handleRemoveSingleFilter('gstin')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#0369a1', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.amountMin && (
            <span className="badge" style={{ backgroundColor: '#fef3c7', color: '#92400e', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Min: ₹{activeFilters.amountMin}
              <button type="button" onClick={() => handleRemoveSingleFilter('amountMin')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#92400e', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.amountMax && (
            <span className="badge" style={{ backgroundColor: '#fef3c7', color: '#92400e', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Max: ₹{activeFilters.amountMax}
              <button type="button" onClick={() => handleRemoveSingleFilter('amountMax')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#92400e', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.dateFrom && (
            <span className="badge" style={{ backgroundColor: '#f1f5f9', color: '#334155', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              From: {activeFilters.dateFrom}
              <button type="button" onClick={() => handleRemoveSingleFilter('dateFrom')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#334155', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.dateTo && (
            <span className="badge" style={{ backgroundColor: '#f1f5f9', color: '#334155', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              To: {activeFilters.dateTo}
              <button type="button" onClick={() => handleRemoveSingleFilter('dateTo')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#334155', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.documentTypeId && (
            <span className="badge" style={{ backgroundColor: '#eff6ff', color: '#1d4ed8', border: '1px solid #bfdbfe', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Doc Type: {companyDocTypes.find(dt => String(dt.id) === String(activeFilters.documentTypeId))?.name || `#${activeFilters.documentTypeId}`}
              <button type="button" onClick={() => handleRemoveSingleFilter('documentTypeId')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#1d4ed8', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.invoiceType && (
            <span className="badge" style={{ backgroundColor: '#fef2f2', color: '#b91c1c', border: '1px solid #fecaca', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Invoice Type: {activeFilters.invoiceType}
              <button type="button" onClick={() => handleRemoveSingleFilter('invoiceType')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#b91c1c', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          {activeFilters.documentType && (
            <span className="badge" style={{ backgroundColor: '#f1f5f9', color: '#334155', display: 'inline-flex', alignItems: 'center', gap: 3, padding: '2px 7px', borderRadius: 4, fontSize: 11 }}>
              Format: {activeFilters.documentType.toUpperCase()}
              <button type="button" onClick={() => handleRemoveSingleFilter('documentType')} style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#334155', fontWeight: 'bold', fontSize: 12 }}>×</button>
            </span>
          )}
          <button
            type="button"
            onClick={handleResetFilters}
            style={{ border: 'none', background: 'none', color: 'var(--brand, #ef233c)', fontSize: 11.5, textDecoration: 'underline', cursor: 'pointer' }}
          >
            Clear All
          </button>
        </div>
      )}

      {foldersEnabled && folderMode === 'folder' && selectedFolderDetail && selectedFolderDetail.description && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 10,
            padding: '7px 12px',
            marginBottom: 10,
            borderRadius: 6,
            backgroundColor: '#f8fafc',
            border: '1px solid #e2e8f0',
            fontSize: 12.5,
            color: '#475569',
          }}
        >
          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
            {selectedFolderDetail.description}
          </span>
          {canManageSpecificFolder(user, hasPermission, selectedFolderDetail) && (
            <button
              type="button"
              onClick={() => setRenameFolderTarget(selectedFolderDetail)}
              style={{
                border: 'none',
                background: 'none',
                color: '#2563eb',
                fontSize: 11.5,
                fontWeight: 600,
                cursor: 'pointer',
                flexShrink: 0,
              }}
            >
              Edit details
            </button>
          )}
        </div>
      )}

      {error && <div className="alert alert-error" style={{ fontSize: '12.5px', padding: '8px 12px', marginBottom: 12 }}>{error}</div>}

              {/* Root "My Computer" View: Show Folders ONLY (Details table OR Icons grid) — files open when a folder (or Unfiled) is opened */}
              {foldersEnabled && folderMode === 'all' && viewTab === 'active' && !search && activeFilterCount === 0 ? (
                loadingFolderRoots && rootFolders.length === 0 ? (
                  <div className="loading-state" style={{ padding: '42px 16px' }}>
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
                          <th style={{ width: '10%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Items</th>
                          <th style={{ width: '13%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Type</th>
                          <th style={{ width: '13%', whiteSpace: 'nowrap', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Date created</th>
                          <th style={{ width: '15%', whiteSpace: 'nowrap', textAlign: 'center', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Actions</th>
                        </tr>
                      </thead>
                      <tbody>
                        {rootFolders.map((fld) => {
                          const isCW = fld.branch_id === null || fld.branch_id === undefined;
                          const canManageFld = canManageSpecificFolder(user, hasPermission, fld);
                          const canCopyFld = canCopySpecificFolder(user, hasPermission, fld);
                          const itemSummary = formatFolderItemsSummary(fld, childrenByParent[fld.id]);

                          return (
                            <tr
                              key={`root-fld-row-${fld.id}`}
                              className="od-folder-row"
                              onClick={() => applyNavigationParams(viewTab, 'folder', fld.id)}
                              style={{ borderBottom: '1px solid #f1f5f9' }}
                            >
                              <td style={{ verticalAlign: 'middle', padding: '8px 10px' }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, maxWidth: 260 }}>
                                  <IconOneDriveFolder isCompanyWide={isCW} size={24} />
                                  <div style={{ minWidth: 0 }}>
                                    <div style={{ fontWeight: 600, fontSize: 13, color: '#0f172a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                      {fld.name}
                                    </div>
                                    {fld.description && (
                                      <div style={{ fontSize: 11, color: '#64748b', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={fld.description}>
                                        {fld.description}
                                      </div>
                                    )}
                                  </div>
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
                                    <button type="button" className="btn btn-secondary btn-sm" onClick={() => setRenameFolderTarget(fld)} style={{ fontSize: 10, padding: '2px 5px' }} title="Rename folder">
                                      Rename
                                    </button>
                                  )}
                                  {canCopyFld && (
                                    <button type="button" className="btn btn-secondary btn-sm" onClick={() => setCopyFolderTarget(fld)} style={{ fontSize: 10, padding: '2px 5px' }} title="Copy folder">
                                      Copy
                                    </button>
                                  )}
                                  {canManageFld && (() => {
                                    const folderEmpty = isFolderVisiblyEmpty(fld, childrenByParent[fld.id]);
                                    return (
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
                                        aria-label={folderEmpty ? `Delete empty folder ${fld.name}` : `Cannot delete non-empty folder ${fld.name}`}
                                        title={folderEmpty ? 'Delete empty folder' : getNonEmptyDeleteTooltip(fld, childrenByParent[fld.id])}
                                      >
                                        <IconTrash size={12} />
                                      </button>
                                    );
                                  })()}
                                </div>
                              </td>
                            </tr>
                          );
                        })}

                        <tr
                          className="od-folder-row"
                          onClick={() => applyNavigationParams(viewTab, 'unfiled', null)}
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
                            {unfiledCount} file{unfiledCount === 1 ? '' : 's'}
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
                      {/* Root User/Company Folders */}
                      {rootFolders.map((fld) => {
                        const isCW = fld.branch_id === null || fld.branch_id === undefined;
                        const canManageFld = canManageSpecificFolder(user, hasPermission, fld);
                        const canCopyFld = canCopySpecificFolder(user, hasPermission, fld);
                        const hasActions = canManageFld || canCopyFld;
                        const isMenuOpen = openFolderMenuId === fld.id;
                        const itemSummary = formatFolderItemsSummary(fld, childrenByParent[fld.id]);

                        return (
                          <div
                            key={`desktop-fld-${fld.id}`}
                            className={`win-desktop-folder-tile${isMenuOpen ? ' menu-open active' : ''}`}
                            onClick={() => {
                              setOpenFolderMenuId(null);
                              applyNavigationParams(viewTab, 'folder', fld.id);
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
                                {canManageFld && (() => {
                                  const folderEmpty = isFolderVisiblyEmpty(fld, childrenByParent[fld.id]);
                                  return (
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
                                      title={folderEmpty ? 'Delete empty folder' : getNonEmptyDeleteTooltip(fld, childrenByParent[fld.id])}
                                      onClick={() => {
                                        if (!folderEmpty) return;
                                        setOpenFolderMenuId(null);
                                        setDeleteFolderTarget(fld);
                                      }}
                                    >
                                      <IconTrash size={12} />
                                      <span>{folderEmpty ? 'Delete' : 'Not empty'}</span>
                                    </button>
                                  );
                                })()}
                              </div>
                            )}

                            <IconOneDriveFolder isCompanyWide={isCW} size={60} />
                            <div className="win-desktop-folder-name">{fld.name}</div>
                            <div className="win-desktop-folder-meta">
                              {itemSummary}
                            </div>
                          </div>
                        );
                      })}

                      {/* Unfiled Virtual Folder Tile */}
                      <div
                        className="win-desktop-folder-tile"
                        onClick={() => applyNavigationParams(viewTab, 'unfiled', null)}
                        title={`Unfiled documents not inside a folder (${unfiledCount})`}
                      >
                        <IconOneDriveFolder isUnfiled size={60} />
                        <div className="win-desktop-folder-name">Unfiled</div>
                        <div className="win-desktop-folder-meta">
                          {unfiledCount} file{unfiledCount === 1 ? '' : 's'}
                        </div>
                      </div>
                    </div>

                    {rootFolders.length === 0 && (
                      <div style={{ textAlign: 'center', marginTop: 14, fontSize: 12.5, color: '#64748b' }}>
                        No folders created yet — click <strong>Unfiled</strong> above to view unfiled documents, or click <strong>New folder</strong>.
                      </div>
                    )}
                  </div>
                )
              ) : loading && docs.length === 0 && visibleSubfolders.length === 0 ? (
                <div className="loading-state" style={{ padding: '42px 16px' }}><div className="spinner" /><p style={{ fontSize: '13px' }}>Loading files &amp; folders…</p></div>
              ) : docs.length === 0 && visibleSubfolders.length === 0 ? (
                <div className="empty-state" style={{ padding: '44px 16px' }}>
                  <div className="empty-icon"><IconOneDriveFolder size={48} /></div>
                  <h3 style={{ fontSize: '15px', fontWeight: 600, color: '#0f172a', margin: '10px 0 4px 0' }}>
                    {viewTab === 'trash'
                      ? 'Recycle Bin is empty'
                      : search || activeFilterCount > 0
                      ? 'No items match your search'
                      : folderMode === 'unfiled'
                      ? 'No Unfiled documents'
                      : 'This folder is empty'}
                  </h3>
                  <p style={{ fontSize: '12.5px', color: '#64748b', maxWidth: 460, margin: '0 auto 14px auto' }}>
                    {viewTab === 'trash'
                      ? 'No soft-deleted documents match this view in your organization.'
                      : search || activeFilterCount > 0
                      ? 'No documents match the specified search or filter criteria. Try adjusting your query.'
                      : folderMode === 'folder'
                      ? 'Upload files or create subfolders here to organize this directory.'
                      : folderMode === 'unfiled'
                      ? 'All accessible documents are currently organized inside folders.'
                      : 'Upload your first document or create a folder to get started.'}
                  </p>
                  <div style={{ display: 'flex', gap: 8, justifyContent: 'center', flexWrap: 'wrap' }}>
                    {canCreateHere && (
                      <button
                        type="button"
                        className="btn btn-secondary"
                        onClick={() => setCreateFolderParent(folderMode === 'folder' && selectedFolderDetail ? selectedFolderDetail : null)}
                        style={{ fontSize: '12px', padding: '5px 12px' }}
                      >
                        + New folder
                      </button>
                    )}
                    {viewTab === 'active' && !search && activeFilterCount === 0 && canUploadDocuments(user, hasPermission) && (
                      <button className="btn btn-primary" onClick={() => navigate(uploadTargetUrl)} style={{ fontSize: '12px', padding: '5px 12px' }}>
                        Upload Documents
                      </button>
                    )}
                    {(search || activeFilterCount > 0) && (
                      <button className="btn btn-secondary" onClick={handleResetFilters} style={{ fontSize: '12px', padding: '5px 12px' }}>
                        Reset Search &amp; Filters
                      </button>
                    )}
                  </div>
                </div>
              ) : explorerViewMode === 'grid' ? (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  {/* Icons View: Subfolders inside the opened folder */}
                  {visibleSubfolders.length > 0 && (
                    <div>
                      <div className="win-group-header">
                        <span>▾ Subfolders ({visibleSubfolders.length})</span>
                      </div>
                      <div className="win-folder-desktop-grid">
                        {visibleSubfolders.map((fld) => {
                          const isCW = fld.branch_id === null || fld.branch_id === undefined;
                          const canManageFld = canManageSpecificFolder(user, hasPermission, fld);
                          const canCopyFld = canCopySpecificFolder(user, hasPermission, fld);
                          const hasActions = canManageFld || canCopyFld;
                          const isMenuOpen = openFolderMenuId === fld.id;
                          const itemSummary = formatFolderItemsSummary(fld, childrenByParent[fld.id]);

                          return (
                            <div
                              key={`grid-fld-${fld.id}`}
                              className={`win-desktop-folder-tile${isMenuOpen ? ' menu-open active' : ''}`}
                              onClick={() => {
                                setOpenFolderMenuId(null);
                                applyNavigationParams(viewTab, 'folder', fld.id);
                              }}
                              title={`${fld.name} (${itemSummary})`}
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
                                  {canManageFld && (() => {
                                    const folderEmpty = isFolderVisiblyEmpty(fld, childrenByParent[fld.id]);
                                    return (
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
                                        title={folderEmpty ? 'Delete empty folder' : getNonEmptyDeleteTooltip(fld, childrenByParent[fld.id])}
                                        onClick={() => {
                                          if (!folderEmpty) return;
                                          setOpenFolderMenuId(null);
                                          setDeleteFolderTarget(fld);
                                        }}
                                      >
                                        <IconTrash size={12} />
                                        <span>{folderEmpty ? 'Delete' : 'Not empty'}</span>
                                      </button>
                                    );
                                  })()}
                                </div>
                              )}

                              <IconOneDriveFolder isCompanyWide={isCW} size={56} />
                              <div className="win-desktop-folder-name">{fld.name}</div>
                              <div className="win-desktop-folder-meta">
                                {itemSummary}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Icons View: Files inside opened folder / Unfiled / Search */}
                  <div>
                    {visibleSubfolders.length > 0 && (
                      <div className="win-group-header">
                        <span>▾ Files ({totalCount})</span>
                      </div>
                    )}

                    {docs.length === 0 ? (
                      <div style={{ padding: '14px 10px', textAlign: 'center', fontSize: 12, color: '#94a3b8' }}>
                        No loose files in this directory.
                      </div>
                    ) : (
                      <div className="win-tile-grid">
                        {docs.map((doc) => {
                          const isPdf = doc.mime_type === 'application/pdf' || (doc.original_filename && doc.original_filename.toLowerCase().endsWith('.pdf'));
                          const docSrcFolder = doc.folder_id ? (folderLookup[doc.folder_id] || null) : null;
                          const rowCanMove = allowMoveDocs && canInitiateDocumentMove(user, hasPermission, doc, docSrcFolder);
                          const rowCanCopy = viewTab === 'active' && canInitiateDocumentCopy(user, hasPermission, doc, docSrcFolder);

                          return (
                            <div
                              key={`grid-doc-${doc.id}`}
                              className="win-item-tile"
                              onClick={() => viewTab === 'active' && navigate(`/documents/${doc.id}`)}
                              style={{ padding: 0, overflow: 'hidden', cursor: viewTab === 'active' ? 'pointer' : 'default' }}
                            >
                              <div style={{ position: 'relative', height: 96, backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', display: 'flex', alignItems: 'center', justifyContent: 'center', overflow: 'hidden' }}>
                                {doc.storage_status === 'automatically_deleted' ? (
                                  <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 4, color: '#991b1b', padding: '0 8px', textAlign: 'center' }} title={doc.storage_deletion_reason || 'Automatically deleted'}>
                                    <div style={{ width: 28, height: 28, display: 'flex', alignItems: 'center', justifyContent: 'center', opacity: 0.75 }}>
                                      {isPdf ? <IconFilePdf /> : <IconFileImg />}
                                    </div>
                                    <span style={{ fontSize: '10px', fontWeight: 600 }}>File Removed</span>
                                  </div>
                                ) : (
                                  <>
                                    <img
                                      src={api.getThumbnailUrl(doc.id)}
                                      alt={doc.original_filename}
                                      style={{ width: '100%', height: '100%', objectFit: 'cover' }}
                                      onError={(e) => {
                                        e.target.style.display = 'none';
                                        if (e.target.nextSibling) e.target.nextSibling.style.display = 'flex';
                                      }}
                                    />
                                    <div style={{ display: 'none', width: 38, height: 38, alignItems: 'center', justifyContent: 'center', color: isPdf ? '#dc2626' : '#2563eb' }}>
                                      {isPdf ? <IconFilePdf /> : <IconFileImg />}
                                    </div>
                                  </>
                                )}
                                {allowMoveDocs && (
                                  <div style={{ position: 'absolute', top: 6, left: 6 }} onClick={(e) => e.stopPropagation()}>
                                    <input
                                      type="checkbox"
                                      aria-label={`Select ${doc.original_filename}`}
                                      disabled={!rowCanMove}
                                      checked={rowCanMove && selectedDocIds.has(doc.id)}
                                      onChange={(e) => {
                                        if (!rowCanMove) return;
                                        setSelectedDocIds((prev) => {
                                          const next = new Set(prev);
                                          if (e.target.checked) next.add(doc.id);
                                          else next.delete(doc.id);
                                          return next;
                                        });
                                      }}
                                    />
                                  </div>
                                )}
                                {doc.storage_status === 'automatically_deleted' ? (
                                  <span
                                    className="status-badge"
                                    title={doc.storage_deletion_reason || 'Automatically deleted'}
                                    style={{ position: 'absolute', top: 6, right: 6, fontSize: '9.5px', padding: '1px 6px', backgroundColor: '#fef2f2', color: '#991b1b', border: '1px solid #fecaca' }}
                                  >
                                    Automatically Deleted
                                  </span>
                                ) : (
                                  <span
                                    className={`status-badge ${STATUS_COLORS[doc.ocr_status] || ''}`}
                                    style={{ position: 'absolute', top: 6, right: 6, fontSize: '9.5px', padding: '1px 6px' }}
                                  >
                                    {STATUS_LABELS[doc.ocr_status] || doc.ocr_status}
                                  </span>
                                )}
                              </div>
                              <div style={{ padding: '8px 10px', display: 'flex', flexDirection: 'column', gap: 4, flex: 1 }}>
                                <div style={{ fontSize: 12.5, fontWeight: 600, color: '#0f172a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={doc.original_filename}>
                                  {doc.original_filename}
                                </div>
                                <div style={{ fontSize: 10.5, color: '#64748b', display: 'flex', justifyContent: 'space-between' }}>
                                  <span>{doc.folder_name || 'Unfiled'}</span>
                                  <span>{formatBytes(doc.file_size)}</span>
                                </div>
                                {(() => {
                                  const rw = getRetentionWarning(doc);
                                  if (!rw) return null;
                                  return (
                                    <div
                                      style={{
                                        fontSize: 10.5,
                                        fontWeight: 600,
                                        color: rw.urgent ? '#b91c1c' : '#b45309',
                                        lineHeight: 1.3,
                                      }}
                                      title={doc.retention_expires_at ? `Retention expires ${formatDate(doc.retention_expires_at)}` : undefined}
                                    >
                                      {rw.text}
                                    </div>
                                  );
                                })()}
                                {viewTab === 'trash' && (
                                  <div style={{ fontSize: 10, color: '#94a3b8', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 4 }}>
                                    <span>
                                      {doc.scheduled_purge_at ? `Purges ${formatDate(doc.scheduled_purge_at)}` : 'Scheduled purge'}
                                    </span>
                                    {doc.permanent_delete_status === 'delete_failed' && (
                                      <span style={{ color: '#dc2626', fontWeight: 600 }}>Retry Pending</span>
                                    )}
                                  </div>
                                )}
                                <div style={{ display: 'flex', gap: 4, borderTop: '1px solid #f1f5f9', paddingTop: 6, marginTop: 'auto' }} onClick={(e) => e.stopPropagation()}>
                                  {viewTab === 'trash' ? (
                                    <>
                                      <button type="button" className="btn btn-secondary btn-sm" onClick={() => setRestoreDocTarget(doc)} style={{ fontSize: 10.5, padding: '2px 7px' }}>Restore</button>
                                      {canPermanentDelete && (
                                        <button type="button" className="btn btn-sm" onClick={() => setPermDeleteTarget(doc)} style={{ fontSize: 10.5, padding: '2px 7px', backgroundColor: '#fee2e2', color: '#b91c1c', border: '1px solid #fecaca' }}>Delete</button>
                                      )}
                                    </>
                                  ) : (
                                    <>
                                      {rowCanMove && (
                                        <button type="button" className="btn btn-secondary btn-sm" onClick={() => setMoveDocsTarget([doc])} style={{ fontSize: 10.5, padding: '1px 7px' }}>Move</button>
                                      )}
                                      {rowCanCopy && (() => {
                                        const copyReady = isDocumentCopyReady(doc);
                                        return (
                                          <button
                                            type="button"
                                            className="btn btn-secondary btn-sm"
                                            disabled={!copyReady}
                                            onClick={() => copyReady && setCopyDocTarget(doc)}
                                            style={{
                                              fontSize: 10.5,
                                              padding: '1px 7px',
                                              opacity: copyReady ? 1 : 0.5,
                                              cursor: copyReady ? 'pointer' : 'not-allowed',
                                            }}
                                            title={copyReady ? 'Create logical copy' : 'Copy is available once OCR processing completes'}
                                          >
                                            Copy
                                          </button>
                                        );
                                      })()}
                                    </>
                                  )}
                                </div>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </div>
              ) : (
                /* Details View: Classic Windows Explorer Table */
                <div style={{ overflowX: 'auto', width: '100%' }}>
                  <table className="doc-table" style={{ width: '100%', tableLayout: 'auto' }}>
                    <thead>
                      <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0' }}>
                        {allowMoveDocs && (
                          <th style={{ width: 32, padding: '7px 6px', textAlign: 'center' }}>
                            {(() => {
                              const selectableDocs = docs.filter((d) => {
                                const srcFld = d.folder_id ? (folderLookup[d.folder_id] || null) : null;
                                return canInitiateDocumentMove(user, hasPermission, d, srcFld);
                              });
                              return (
                                <input
                                  type="checkbox"
                                  aria-label="Select all documents on page"
                                  disabled={selectableDocs.length === 0}
                                  checked={selectableDocs.length > 0 && selectableDocs.every((d) => selectedDocIds.has(d.id))}
                                  onChange={(e) => {
                                    if (e.target.checked) {
                                      setSelectedDocIds(new Set(selectableDocs.map((d) => d.id)));
                                    } else {
                                      setSelectedDocIds(new Set());
                                    }
                                  }}
                                />
                              );
                            })()}
                          </th>
                        )}
                        <th style={{ width: viewTab === 'trash' ? '28%' : '30%', padding: '7px 10px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Name</th>
                        <th style={{ width: '15%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Branch</th>
                        <th style={{ width: '9%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Size</th>
                        <th style={{ width: '13%', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Type / Status</th>
                        <th style={{ width: viewTab === 'trash' ? '15%' : '13%', whiteSpace: 'nowrap', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>{viewTab === 'trash' ? 'Deleted' : 'Date modified'}</th>
                        <th style={{ width: viewTab === 'trash' ? '20%' : (allowMoveDocs ? '16%' : '8%'), whiteSpace: 'nowrap', textAlign: 'center', padding: '7px 8px', fontSize: '11px', fontWeight: 600, color: '#475569' }}>Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      {visibleSubfolders.map((fld) => {
                        const isCW = fld.branch_id === null || fld.branch_id === undefined;
                        const canManageFld = canManageSpecificFolder(user, hasPermission, fld);
                        const canCopyFld = canCopySpecificFolder(user, hasPermission, fld);
                        const itemSummary = formatFolderItemsSummary(fld, childrenByParent[fld.id]);

                        return (
                          <tr
                            key={`fld-row-${fld.id}`}
                            className="od-folder-row"
                            onClick={() => applyNavigationParams(viewTab, 'folder', fld.id)}
                            style={{ borderBottom: '1px solid #f1f5f9' }}
                          >
                            {allowMoveDocs && <td style={{ padding: '7px 6px' }} onClick={(e) => e.stopPropagation()} />}
                            <td style={{ verticalAlign: 'middle', padding: '7px 10px' }}>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, maxWidth: 260 }}>
                                <IconOneDriveFolder isCompanyWide={isCW} size={22} />
                                <div style={{ minWidth: 0 }}>
                                  <div style={{ fontWeight: 600, fontSize: 12.5, color: '#0f172a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                    {fld.name}
                                  </div>
                                  {isCW && (
                                    <span style={{ fontSize: 10, fontWeight: 600, color: '#0369a1' }}>Company-Wide Folder</span>
                                  )}
                                </div>
                              </div>
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', fontSize: 11.5, color: isCW ? '#0369a1' : '#334155', whiteSpace: 'nowrap' }}>
                              {isCW ? 'All Branches' : (fld.branch_name || `Branch #${fld.branch_id}`)}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', fontSize: 11.5, color: '#475569', whiteSpace: 'nowrap' }}>
                              {itemSummary}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', whiteSpace: 'nowrap' }}>
                              <span style={{ fontSize: 10.5, fontWeight: 600, color: '#92400e', backgroundColor: '#fef3c7', padding: '1px 6px', borderRadius: 4 }}>
                                File folder
                              </span>
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', fontSize: 11.5, color: '#64748b', whiteSpace: 'nowrap' }}>
                              {formatDate(fld.created_at)}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', textAlign: 'center', whiteSpace: 'nowrap' }} onClick={(e) => e.stopPropagation()}>
                              <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                                {canManageFld && (
                                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => setRenameFolderTarget(fld)} style={{ fontSize: 10, padding: '2px 5px' }} title="Rename folder">
                                    Rename
                                  </button>
                                )}
                                {canCopyFld && (
                                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => setCopyFolderTarget(fld)} style={{ fontSize: 10, padding: '2px 5px' }} title="Copy folder">
                                    Copy
                                  </button>
                                )}
                                {canManageFld && (() => {
                                  const folderEmpty = isFolderVisiblyEmpty(fld, childrenByParent[fld.id]);
                                  return (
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
                                      aria-label={folderEmpty ? `Delete empty folder ${fld.name}` : `Cannot delete non-empty folder ${fld.name}`}
                                      title={folderEmpty ? 'Delete empty folder' : getNonEmptyDeleteTooltip(fld, childrenByParent[fld.id])}
                                    >
                                      <IconTrash size={12} />
                                    </button>
                                  );
                                })()}
                              </div>
                            </td>
                          </tr>
                        );
                      })}

                      {docs.map((doc) => {
                        const isPdf = doc.mime_type === 'application/pdf' || (doc.original_filename && doc.original_filename.toLowerCase().endsWith('.pdf'));
                        const vendor = doc.vendor_name || doc.seller_name;
                        const totalFormatted = formatIndianCurrency(doc.grand_total ?? doc.invoice_amount, doc.currency);
                        const docSrcFolder = doc.folder_id ? (folderLookup[doc.folder_id] || null) : null;
                        const rowCanMove = allowMoveDocs && canInitiateDocumentMove(user, hasPermission, doc, docSrcFolder);
                        const rowCanCopy = viewTab === 'active' && canInitiateDocumentCopy(user, hasPermission, doc, docSrcFolder);

                        return (
                          <tr
                            key={doc.id}
                            className="doc-row"
                            onClick={() => viewTab === 'active' && navigate(`/documents/${doc.id}`)}
                            style={{ cursor: viewTab === 'active' ? 'pointer' : 'default' }}
                          >
                            {allowMoveDocs && (
                              <td
                                style={{ verticalAlign: 'middle', padding: '7px 6px', textAlign: 'center' }}
                                onClick={(e) => e.stopPropagation()}
                              >
                                <input
                                  type="checkbox"
                                  aria-label={`Select ${doc.original_filename}`}
                                  disabled={!rowCanMove}
                                  title={!rowCanMove ? 'Company-wide or unverified folder scope cannot be moved by Branch Admins' : undefined}
                                  checked={rowCanMove && selectedDocIds.has(doc.id)}
                                  onChange={(e) => {
                                    if (!rowCanMove) return;
                                    setSelectedDocIds((prev) => {
                                      const next = new Set(prev);
                                      if (e.target.checked) next.add(doc.id);
                                      else next.delete(doc.id);
                                      return next;
                                    });
                                  }}
                                />
                              </td>
                            )}

                            {/* Name + Inline Thumbnail Icon + Concise Metadata */}
                            <td style={{ verticalAlign: 'middle', padding: '7px 10px' }}>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, maxWidth: 300 }}>
                                <div
                                  style={{
                                    width: 28,
                                    height: 28,
                                    borderRadius: 4,
                                    overflow: 'hidden',
                                    backgroundColor: '#f8fafc',
                                    display: 'flex',
                                    alignItems: 'center',
                                    justifyContent: 'center',
                                    border: '1px solid #e2e8f0',
                                    flexShrink: 0,
                                  }}
                                >
                                  <img
                                    src={api.getThumbnailUrl(doc.id)}
                                    alt={doc.original_filename}
                                    style={{ width: '100%', height: '100%', objectFit: 'cover' }}
                                    onError={(e) => {
                                      e.target.style.display = 'none';
                                      if (e.target.nextSibling) e.target.nextSibling.style.display = 'flex';
                                    }}
                                  />
                                  <div style={{ display: 'none', width: 16, height: 16, alignItems: 'center', justifyContent: 'center', color: isPdf ? '#dc2626' : '#2563eb' }}>
                                    {isPdf ? <IconFilePdf /> : <IconFileImg />}
                                  </div>
                                </div>

                                <div style={{ minWidth: 0, flex: 1 }}>
                                  <span
                                    className="filename"
                                    style={{
                                      fontWeight: 600,
                                      color: '#0f172a',
                                      fontSize: '12.5px',
                                      display: 'block',
                                      overflow: 'hidden',
                                      textOverflow: 'ellipsis',
                                      whiteSpace: 'nowrap',
                                    }}
                                    title={doc.original_filename}
                                  >
                                    {doc.original_filename}
                                  </span>

                                  <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginTop: 2, alignItems: 'center' }}>
                                    <span
                                      onClick={(e) => {
                                        if (!foldersEnabled) return;
                                        e.stopPropagation();
                                        if (doc.folder_id) applyNavigationParams(viewTab, 'folder', doc.folder_id);
                                        else applyNavigationParams(viewTab, 'unfiled', null);
                                      }}
                                      style={{
                                        fontSize: '10px',
                                        fontWeight: 600,
                                        padding: '0 5px',
                                        borderRadius: 3,
                                        backgroundColor: doc.folder_id ? '#f0fdf4' : '#f8fafc',
                                        color: doc.folder_id ? '#166534' : '#64748b',
                                        border: doc.folder_id ? '1px solid #bbf7d0' : '1px solid #e2e8f0',
                                        cursor: foldersEnabled ? 'pointer' : 'default',
                                      }}
                                    >
                                      {doc.folder_name ? `📁 ${doc.folder_name}` : (doc.folder_id ? `📁 Folder #${doc.folder_id}` : 'Unfiled')}
                                    </span>
                                    {doc.copied_from_document_id && (
                                      <span style={{ fontSize: '10px', fontWeight: 600, padding: '0 5px', borderRadius: 3, backgroundColor: '#eff6ff', color: '#1d4ed8' }}>
                                        Copy #{doc.copied_from_document_id}
                                      </span>
                                    )}
                                    {doc.document_type_name && (
                                      <span style={{ fontSize: '10px', fontWeight: 600, padding: '0 5px', borderRadius: 3, backgroundColor: '#fff1f2', color: '#9f1239' }}>
                                        {doc.document_type_name}
                                      </span>
                                    )}
                                    {doc.invoice_type && (
                                      <span style={{ fontSize: '10px', fontWeight: 600, padding: '0 5px', borderRadius: 3, backgroundColor: '#fef2f2', color: '#b91c1c' }}>
                                        {doc.invoice_type}
                                      </span>
                                    )}
                                    {vendor && (
                                      <span style={{ fontSize: '10px', color: '#065f46' }}>{vendor}</span>
                                    )}
                                    {totalFormatted && (
                                      <span style={{ fontSize: '10px', fontWeight: 700, color: '#1d4ed8' }}>{totalFormatted}</span>
                                    )}
                                    {doc.uploader_name && (
                                      <span style={{ fontSize: '10px', color: '#64748b' }}>· by {doc.uploader_name}</span>
                                    )}
                                  </div>
                                  <SearchSnippet snippet={doc.snippet} />
                                  {(() => {
                                    const rw = getRetentionWarning(doc);
                                    if (!rw) return null;
                                    return (
                                      <div
                                        style={{
                                          fontSize: '10.5px',
                                          fontWeight: 600,
                                          color: rw.urgent ? '#b91c1c' : '#b45309',
                                          marginTop: 2,
                                        }}
                                        title={doc.retention_expires_at ? `Retention expires ${formatDate(doc.retention_expires_at)}` : undefined}
                                      >
                                        {rw.text}
                                      </div>
                                    );
                                  })()}
                                </div>
                              </div>
                            </td>

                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', fontSize: '11.5px', color: '#334155', whiteSpace: 'nowrap' }}>
                              {doc.branch_name || 'Main'}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', fontSize: '11.5px', color: '#64748b', whiteSpace: 'nowrap' }}>
                              {formatBytes(doc.file_size)}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', whiteSpace: 'nowrap' }}>
                              {doc.storage_status === 'automatically_deleted' ? (
                                <div>
                                  <span
                                    className="status-badge"
                                    title={doc.storage_deletion_reason || 'Automatically deleted'}
                                    style={{ fontSize: '10px', padding: '2px 6px', backgroundColor: '#fef2f2', color: '#991b1b', border: '1px solid #fecaca' }}
                                  >
                                    Automatically Deleted
                                  </span>
                                  {doc.storage_deleted_at && (
                                    <div style={{ fontSize: '10px', color: '#991b1b', marginTop: 2 }}>
                                      {formatDate(doc.storage_deleted_at)}
                                    </div>
                                  )}
                                </div>
                              ) : (
                                <span className={`status-badge ${STATUS_COLORS[doc.ocr_status] || ''}`} style={{ fontSize: '10px', padding: '2px 6px' }}>
                                  {STATUS_LABELS[doc.ocr_status] || doc.ocr_status}
                                </span>
                              )}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', fontSize: '11.5px', color: '#475569', whiteSpace: 'nowrap' }}>
                              <div>{formatDate(viewTab === 'trash' ? doc.deleted_at : (doc.invoice_date || doc.created_at))}</div>
                              {viewTab === 'trash' && doc.scheduled_purge_at && (
                                <div style={{ fontSize: '10px', color: '#b45309' }}>Purges {formatDate(doc.scheduled_purge_at)}</div>
                              )}
                              {viewTab === 'trash' && doc.permanent_delete_status === 'delete_failed' && (
                                <div style={{ fontSize: '10px', color: '#dc2626', fontWeight: 600 }}>Retry Pending</div>
                              )}
                            </td>
                            <td style={{ verticalAlign: 'middle', padding: '7px 8px', textAlign: 'center', whiteSpace: 'nowrap' }}>
                              {viewTab === 'trash' ? (
                                <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4, flexWrap: 'wrap', justifyContent: 'center' }}>
                                  <button
                                    className="btn btn-secondary btn-sm"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      setRestoreDocTarget(doc);
                                    }}
                                    style={{ display: 'inline-flex', alignItems: 'center', gap: 3, fontSize: '10.5px', padding: '2px 7px' }}
                                    title="Restore document (allowed even if company is over quota)"
                                  >
                                    <IconRestore /> Restore
                                  </button>
                                  {canPermanentDelete && (
                                    <button
                                      className="btn btn-sm"
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        setPermDeleteTarget(doc);
                                      }}
                                      style={{
                                        display: 'inline-flex',
                                        alignItems: 'center',
                                        fontSize: '10.5px',
                                        padding: '2px 7px',
                                        backgroundColor: '#fee2e2',
                                        color: '#b91c1c',
                                        border: '1px solid #fecaca',
                                      }}
                                      title="Permanently delete file and release unshared storage quota"
                                    >
                                      Delete
                                    </button>
                                  )}
                                </div>
                              ) : (
                                <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                                  {rowCanMove && (
                                    <button
                                      type="button"
                                      className="btn btn-secondary btn-sm"
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        setMoveDocsTarget([doc]);
                                      }}
                                      style={{ fontSize: 10, padding: '2px 6px' }}
                                      title="Move to folder or Unfiled"
                                    >
                                      Move
                                    </button>
                                  )}
                                  {rowCanCopy && (() => {
                                    const copyReady = isDocumentCopyReady(doc);
                                    return (
                                      <button
                                        type="button"
                                        className="btn btn-secondary btn-sm"
                                        disabled={!copyReady}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          if (copyReady) setCopyDocTarget(doc);
                                        }}
                                        style={{
                                          fontSize: 10,
                                          padding: '2px 6px',
                                          opacity: copyReady ? 1 : 0.5,
                                          cursor: copyReady ? 'pointer' : 'not-allowed',
                                        }}
                                        title={copyReady ? 'Create logical copy' : 'Copy is available once OCR processing completes'}
                                      >
                                        Copy
                                      </button>
                                    );
                                  })()}
                                  <span
                                    style={{
                                      display: 'inline-flex',
                                      alignItems: 'center',
                                      justifyContent: 'center',
                                      width: 22,
                                      height: 22,
                                      borderRadius: '50%',
                                      backgroundColor: '#f1f5f9',
                                      color: '#64748b',
                                    }}
                                    title="Open document"
                                  >
                                    <IconArrow />
                                  </span>
                                </div>
                              )}
                            </td>
                          </tr>
                        );
                      })}

                      {docs.length === 0 && visibleSubfolders.length > 0 && (
                        <tr>
                          <td colSpan={allowMoveDocs ? 7 : 6} style={{ textAlign: 'center', padding: '14px 10px', fontSize: 12, color: '#94a3b8' }}>
                            No loose files in this folder.
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              )}
              </div>

              {/* 4. Classic Windows Explorer Bottom Status Bar */}
              <div className="win-status-bar">
                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <span>
                    {foldersEnabled && folderMode === 'all' && viewTab === 'active' && !search && activeFilterCount === 0
                      ? `${rootFolders.length + 1} folders (open a folder to view its files)`
                      : `${visibleSubfolders.length > 0 ? `${visibleSubfolders.length} folder${visibleSubfolders.length === 1 ? '' : 's'}, ` : ''}${totalCount} file${totalCount === 1 ? '' : 's'}`}
                  </span>
                  {selectedDocObjects.length > 0 && (
                    <span style={{ color: '#1d4ed8', fontWeight: 600 }}>
                      | {selectedDocObjects.length} item{selectedDocObjects.length === 1 ? '' : 's'} selected
                    </span>
                  )}
                </div>

                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  {!(foldersEnabled && folderMode === 'all' && viewTab === 'active' && !search && activeFilterCount === 0) && docs.length > 0 && (
                    <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                      <span>Page {page} of {totalPages}</span>
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => setPage(p => Math.max(1, p - 1))}
                        disabled={page <= 1}
                        style={{ fontSize: '11px', padding: '2px 8px' }}
                      >
                        Prev
                      </button>
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => setPage(p => Math.min(totalPages, p + 1))}
                        disabled={page >= totalPages}
                        style={{ fontSize: '11px', padding: '2px 8px' }}
                      >
                        Next
                      </button>
                    </div>
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Restore Confirmation Modal */}
      {restoreDocTarget && (
        <ConfirmModal
          isOpen={!!restoreDocTarget}
          title="Restore Document"
          message={`Are you sure you want to restore "${restoreDocTarget.original_filename}"? It will be returned to active status${restoreDocTarget.folder_name ? ` inside "${restoreDocTarget.folder_name}"` : restoreDocTarget.folder_id ? ` inside Folder #${restoreDocTarget.folder_id}` : ' as Unfiled'} and made available to authorized users.`}
          confirmText={restoring ? 'Restoring...' : 'Restore Document'}
          variant="primary"
          loading={restoring}
          onConfirm={handleRestore}
          onCancel={() => setRestoreDocTarget(null)}
        />
      )}

      {/* Permanent Delete Confirmation Modal */}
      {permDeleteTarget && (
        <ConfirmModal
          isOpen={!!permDeleteTarget}
          title="Permanently Delete Document"
          message={`Permanently delete "${permDeleteTarget.original_filename}" (${formatBytes(permDeleteTarget.file_size)})? This removes the physical file, cached thumbnails, and derived copies and frees unshared company storage quota. This cannot be undone.`}
          confirmText={permDeleting ? 'Deleting Forever...' : 'Delete Forever'}
          variant="danger"
          loading={permDeleting}
          onConfirm={handlePermanentDelete}
          onCancel={() => setPermDeleteTarget(null)}
        />
      )}

      {/* Folder Management & Document Organization Modals */}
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
          loadFolderTreeAndUnfiled();
          if (folderMode === 'folder' && selectedFolderId) {
            loadSelectedFolderDetail(selectedFolderId);
          }
          showToast(`Created folder "${created.name}".`);
        }}
      />

      <RenameFolderModal
        isOpen={Boolean(renameFolderTarget)}
        folder={renameFolderTarget}
        onClose={() => setRenameFolderTarget(null)}
        onSuccess={(updated) => {
          setRenameFolderTarget(null);
          loadFolderTreeAndUnfiled();
          if (folderMode === 'folder' && selectedFolderId === updated.id) {
            loadSelectedFolderDetail(updated.id);
          }
          fetchDocs();
          showToast(`Renamed folder to "${updated.name}".`);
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
          loadFolderTreeAndUnfiled();
          if (folderMode === 'folder' && selectedFolderId) {
            loadSelectedFolderDetail(selectedFolderId);
          }
          showToast(`Moved folder "${updated.name}".`);
        }}
      />

      <CopyFolderModal
        isOpen={Boolean(copyFolderTarget)}
        user={user}
        folder={copyFolderTarget}
        onClose={() => setCopyFolderTarget(null)}
        onSuccess={(result) => {
          setCopyFolderTarget(null);
          loadFolderTreeAndUnfiled();
          if (folderMode === 'folder' && selectedFolderId) {
            loadSelectedFolderDetail(selectedFolderId);
          }
          fetchDocs();
          const docsNote = result?.documents_copied > 0
            ? ` and ${result.documents_copied} document(s)`
            : ' (structure only)';
          showToast(`Copied ${result?.folders_copied || 1} folder(s)${docsNote}.`);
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
            if (deleted.parent_folder_id) {
              applyNavigationParams(viewTab, 'folder', deleted.parent_folder_id);
            } else {
              applyNavigationParams(viewTab, 'all', null);
            }
          } else if (folderMode === 'folder' && selectedFolderId) {
            loadSelectedFolderDetail(selectedFolderId);
          }
          loadFolderTreeAndUnfiled();
          showToast(`Deleted folder "${deleted.name}".`);
        }}
      />

      <MoveDocumentsModal
        isOpen={Boolean(moveDocsTarget)}
        user={user}
        hasPermission={hasPermission}
        docs={moveDocsTarget || []}
        folderLookup={folderLookup}
        branches={branches}
        onClose={() => setMoveDocsTarget(null)}
        onFolderCreated={() => loadFolderTreeAndUnfiled()}
        onSuccess={(res) => {
          setMoveDocsTarget(null);
          setSelectedDocIds(new Set());
          fetchDocs();
          loadFolderTreeAndUnfiled();
          if (folderMode === 'folder' && selectedFolderId) {
            loadSelectedFolderDetail(selectedFolderId);
          }
          showToast(`Moved ${res?.movedCount || 1} document(s).`);
        }}
      />

      <CopyDocumentModal
        isOpen={Boolean(copyDocTarget)}
        user={user}
        hasPermission={hasPermission}
        doc={copyDocTarget}
        sourceFolder={copyDocTarget?.folder_id ? (folderLookup[copyDocTarget.folder_id] || null) : null}
        branches={branches}
        onClose={() => setCopyDocTarget(null)}
        onFolderCreated={() => loadFolderTreeAndUnfiled()}
        onSuccess={(copied) => {
          setCopyDocTarget(null);
          fetchDocs();
          loadFolderTreeAndUnfiled();
          if (folderMode === 'folder' && selectedFolderId) {
            loadSelectedFolderDetail(selectedFolderId);
          }
          showToast(`Created logical copy "${copied.original_filename}" (#${copied.id}).`);
        }}
      />

      <QuickFolderUploadModal
        isOpen={Boolean(quickUploadFolder)}
        folder={quickUploadFolder}
        storageSummary={storageSummary}
        onClose={() => setQuickUploadFolder(null)}
        onOpenFullUploader={(fld) => {
          setQuickUploadFolder(null);
          navigate(`/upload?folder_id=${fld.id}`);
        }}
        onSuccess={({ count, folder }) => {
          setQuickUploadFolder(null);
          fetchDocs();
          loadStorageQuota();
          loadFolderTreeAndUnfiled();
          if (folder?.id) {
            loadSelectedFolderDetail(folder.id);
          }
          showToast(`Uploaded ${count} file${count === 1 ? '' : 's'} to "${folder?.name || 'folder'}".`);
        }}
      />
    </div>
  );
}
