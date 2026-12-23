import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { api } from '../api';
import { useAuth } from '../context/AuthContext';
import StorageQuotaBar, { formatStorageBytes } from './StorageQuotaBar';
import CsvExportMfaModal, { useCsvExportWithMfa } from './CsvExportMfaModal';

function formatNumber(num) {
  if (num === null || num === undefined) return '0';
  return Number(num).toLocaleString('en-IN');
}

function formatCurrencyINR(amount) {
  if (amount === null || amount === undefined || isNaN(amount)) return '₹0.00';
  try {
    return new Intl.NumberFormat('en-IN', {
      style: 'currency',
      currency: 'INR',
      maximumFractionDigits: 2,
    }).format(amount);
  } catch {
    return `₹${Number(amount).toFixed(2)}`;
  }
}

function formatUSD(amount) {
  if (amount === null || amount === undefined) return '$0.00';
  return `$${Number(amount).toFixed(4)}`;
}

function formatDateTime(dateStr) {
  if (!dateStr) return '—';
  try {
    const str = String(dateStr).trim();
    const normalized = (!str.endsWith('Z') && !str.includes('+')) ? `${str}Z` : str;
    return new Date(normalized).toLocaleString();
  } catch {
    return String(dateStr);
  }
}

export default function BranchDashboardView({
  branchId: initialBranchId = null,
  branchesList: propBranchesList = null,
  showToast = null,
  onNavigateToDocs = null,
  onNavigateToUpload = null,
}) {
  const { user, hasPermission } = useAuth();

  const isCompanyAdmin =
    user?.role === 'GLOBAL_ADMIN' ||
    hasPermission('company.view') ||
    hasPermission('document.view_company');

  // Compute authorized branch IDs for the current user
  const authorizedBranchIds = useMemo(() => {
    if (!user) return [];
    if (isCompanyAdmin) return null; // null indicates unrestricted company-wide access
    const ids = new Set();
    if (user.branch_id) ids.add(Number(user.branch_id));
    if (user.tenant_id) ids.add(Number(user.tenant_id));
    if (Array.isArray(user.assigned_branch_ids)) {
      user.assigned_branch_ids.forEach((id) => ids.add(Number(id)));
    }
    if (Array.isArray(user.assignments)) {
      user.assignments.forEach((a) => {
        if (a.scope_type === 'branch' && a.scope_id) {
          ids.add(Number(a.scope_id));
        }
      });
    }
    return Array.from(ids);
  }, [user, isCompanyAdmin]);

  // Branch Selection State
  const [branches, setBranches] = useState([]);
  const [selectedBranchId, setSelectedBranchId] = useState(initialBranchId);

  // Date Filter State
  const [datePreset, setDatePreset] = useState('last30');
  const [customFrom, setCustomFrom] = useState('');
  const [customTo, setCustomTo] = useState('');

  // Dashboard Data State
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [exportingReport, setExportingReport] = useState(null);
  const [reprocessingJobId, setReprocessingJobId] = useState(null);
  const [dismissedFailureAlert, setDismissedFailureAlert] = useState(false);

  // Header & Compact Filter Popover State
  const [exportMenuOpen, setExportMenuOpen] = useState(false);
  const [filtersPinned, setFiltersPinned] = useState(false);
  const [filtersHovered, setFiltersHovered] = useState(false);

  const exportMenuRef = useRef(null);
  const filterContainerRef = useRef(null);
  const filterHoverTimeoutRef = useRef(null);
  const filtersVisible = filtersPinned || filtersHovered;

  useEffect(() => {
    const handleClickOutside = (e) => {
      if (exportMenuRef.current && !exportMenuRef.current.contains(e.target)) {
        setExportMenuOpen(false);
      }
      if (filterContainerRef.current && !filterContainerRef.current.contains(e.target)) {
        setFiltersPinned(false);
        setFiltersHovered(false);
      }
    };
    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        setExportMenuOpen(false);
        setFiltersPinned(false);
        setFiltersHovered(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', handleKeyDown);
      if (filterHoverTimeoutRef.current) clearTimeout(filterHoverTimeoutRef.current);
    };
  }, []);

  // Load available branches for selector with strict authorization filtering
  useEffect(() => {
    const processBranches = (rawList) => {
      const list = Array.isArray(rawList) ? rawList : (rawList?.items || []);
      const filtered = isCompanyAdmin
        ? list
        : list.filter((b) => authorizedBranchIds?.includes(Number(b.id)));

      // If user has a branch_id but it was not returned by list, synthesize a fallback entry
      if (!isCompanyAdmin && filtered.length === 0 && user?.branch_id) {
        filtered.push({
          id: user.branch_id,
          name: user.branch_name || user.tenant_name || 'Assigned Branch',
          code: user.branch_code || 'BR',
        });
      }

      setBranches(filtered);

      // Determine initial/default selected branch
      // Priority:
      // 1. If current selection is valid and authorized, retain it
      // 2. If initialBranchId is valid and authorized, use it
      // 3. User's own branch_id
      // 4. First authorized branch in list
      setSelectedBranchId((currentId) => {
        const isCurrentValid = currentId && (isCompanyAdmin || authorizedBranchIds?.includes(Number(currentId)));
        if (isCurrentValid) return currentId;

        if (initialBranchId && (isCompanyAdmin || authorizedBranchIds?.includes(Number(initialBranchId)))) {
          return Number(initialBranchId);
        }
        if (user?.branch_id && (isCompanyAdmin || authorizedBranchIds?.includes(Number(user.branch_id)))) {
          return Number(user.branch_id);
        }
        return filtered[0]?.id || null;
      });
    };

    if (propBranchesList && propBranchesList.length > 0) {
      processBranches(propBranchesList);
      return;
    }

    const fetchBranches = async () => {
      try {
        const res = await api.listCompanyBranches();
        processBranches(res);
      } catch (err) {
        console.error('Failed to load branches:', err);
      }
    };

    fetchBranches();
  }, [propBranchesList, initialBranchId, user, isCompanyAdmin, authorizedBranchIds]);

  // Compute UTC date strings for query params
  const calculateDateRange = useCallback(() => {
    const now = new Date();
    const toIso = (d) => d.toISOString().split('T')[0];

    if (datePreset === 'last7') {
      const from = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
      return { from: toIso(from), to: toIso(now) };
    }
    if (datePreset === 'last30') {
      const from = new Date(now.getTime() - 30 * 24 * 60 * 60 * 1000);
      return { from: toIso(from), to: toIso(now) };
    }
    if (datePreset === 'month') {
      const from = new Date(now.getFullYear(), now.getMonth(), 1);
      return { from: toIso(from), to: toIso(now) };
    }
    if (datePreset === 'custom') {
      return { from: customFrom || null, to: customTo || null };
    }
    return { from: null, to: null };
  }, [datePreset, customFrom, customTo]);

  // Load Dashboard Data for Selected Branch
  const loadDashboard = useCallback(async () => {
    if (!selectedBranchId) return;

    // Authorization safeguard: never request an unauthorized branch
    if (!isCompanyAdmin && authorizedBranchIds && !authorizedBranchIds.includes(Number(selectedBranchId))) {
      setError('You are not authorized to view metrics for this branch.');
      setLoading(false);
      return;
    }

    setLoading(true);
    setError('');
    try {
      const { from, to } = calculateDateRange();
      const res = await api.getDashboardBranch(selectedBranchId, {
        date_from: from,
        date_to: to,
      });
      setData(res);
    } catch (err) {
      setError(err.message || 'Failed to load branch operational dashboard.');
    } finally {
      setLoading(false);
    }
  }, [selectedBranchId, calculateDateRange, isCompanyAdmin, authorizedBranchIds]);

  useEffect(() => {
    if (selectedBranchId) {
      setDismissedFailureAlert(false);
      loadDashboard();
    }
  }, [selectedBranchId, loadDashboard]);

  const { triggerCsvExport, csvMfaModalProps } = useCsvExportWithMfa(showToast);

  // CSV Export Action
  const handleExportCsv = async (reportType) => {
    if (!selectedBranchId) return;
    setExportingReport(reportType);
    try {
      const { from, to } = calculateDateRange();
      await triggerCsvExport({
        exportType: reportType,
        params: {
          date_from: from,
          date_to: to,
          branch_id: selectedBranchId,
        },
        label: `Branch ${reportType} CSV`,
        successMsg: `Branch ${reportType} report exported successfully.`,
      });
    } finally {
      setExportingReport(null);
    }
  };

  // Reprocess Document Action
  const handleReprocess = async (docId, jobId) => {
    setReprocessingJobId(jobId);
    try {
      await api.reprocessDocument(docId);
      showToast?.(`Reprocessing job queued for document #${docId}.`, 'success');
      loadDashboard();
    } catch (err) {
      showToast?.(err.message || 'Failed to reprocess document.', 'error');
    } finally {
      setReprocessingJobId(null);
    }
  };

  const {
    branch_info = {},
    documents = {},
    invoices = {},
    ai_usage = {},
    jobs = {},
    recent_failed_jobs = [],
  } = data || {};

  const docStatus = documents.by_status || {};
  const docTotal = documents.total_count || 0;

  // Percentage calculations for document status bar
  const pctCompleted = docTotal > 0 ? Math.round(((docStatus.completed || 0) / docTotal) * 100) : 0;
  const pctProcessing = docTotal > 0 ? Math.round(((docStatus.processing || 0) / docTotal) * 100) : 0;
  const pctUploaded = docTotal > 0 ? Math.round(((docStatus.uploaded || 0) / docTotal) * 100) : 0;
  const pctFailed = docTotal > 0 ? Math.round(((docStatus.failed || 0) / docTotal) * 100) : 0;

  const datePresetLabels = {
    last7: 'Last 7 Days',
    last30: 'Last 30 Days',
    month: 'This Month',
    all: 'All Time',
    custom: customFrom || customTo ? `${customFrom || '…'} → ${customTo || '…'}` : 'Custom Range',
  };
  const activeBranchObj = branches.find((b) => String(b.id) === String(selectedBranchId));
  const activeBranchName = branch_info.name || activeBranchObj?.name || '';
  const activeFilterSummary = `${datePresetLabels[datePreset] || 'Last 30 Days'}${
    activeBranchName ? ` · ${activeBranchName}` : ''
  }`;

  return (
    <div style={{ width: '100%', maxWidth: '100%' }}>
      {/* ── Section Header & Top Actions ─────────────────────────────── */}
      <div style={{
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        marginBottom: '14px',
        flexWrap: 'wrap',
        gap: '12px',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
          <h2 style={{ fontSize: '20px', fontWeight: 700, margin: 0, color: '#0f172a', letterSpacing: '-0.01em' }}>
            Branch Operational Dashboard
          </h2>
          {branch_info.code && (
            <span style={{
              fontSize: '11px',
              fontWeight: 700,
              color: '#d90429',
              backgroundColor: '#ffedef',
              padding: '2px 7px',
              borderRadius: '6px',
              border: '1px solid #fcc9d0',
            }}>
              {branch_info.code}
            </span>
          )}
          <span style={{
            fontSize: '10.5px',
            fontWeight: 700,
            textTransform: 'uppercase',
            color: branch_info.status === 'active' ? '#166534' : '#991b1b',
            backgroundColor: branch_info.status === 'active' ? '#dcfce7' : '#fee2e2',
            padding: '2px 7px',
            borderRadius: '6px',
            border: `1px solid ${branch_info.status === 'active' ? '#bbf7d0' : '#fecaca'}`,
          }}>
            {branch_info.status || 'Active'}
          </span>
        </div>

        {/* Action Buttons */}
        <div className="company-dash-actions" style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
          {onNavigateToUpload && (
            <button
              type="button"
              onClick={onNavigateToUpload}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: '8px',
                backgroundColor: '#ef233c',
                color: '#ffffff',
                padding: '9px 18px',
                borderRadius: '8px',
                border: 'none',
                fontWeight: 600,
                fontSize: '13px',
                cursor: 'pointer',
                boxShadow: '0 2px 8px rgba(239, 35, 60, 0.25)',
                transition: 'background-color 0.2s',
              }}
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="16 16 12 12 8 16" /><line x1="12" y1="12" x2="12" y2="21" /><path d="M20.39 18.39A5 5 0 0 0 18 9h-1.26A8 8 0 1 0 3 16.3" />
              </svg>
              Upload Document
            </button>
          )}

          {onNavigateToDocs && (
            <button
              type="button"
              onClick={onNavigateToDocs}
              style={onNavigateToUpload ? {
                display: 'inline-flex',
                alignItems: 'center',
                gap: '7px',
                backgroundColor: '#ffffff',
                color: '#475569',
                padding: '9px 16px',
                borderRadius: '8px',
                border: '1px solid #cbd5e1',
                fontWeight: 600,
                fontSize: '13px',
                cursor: 'pointer',
                boxShadow: '0 1px 2px rgba(0,0,0,0.05)',
              } : {
                display: 'inline-flex',
                alignItems: 'center',
                gap: '7px',
                backgroundColor: '#ef233c',
                color: '#ffffff',
                padding: '9px 18px',
                borderRadius: '8px',
                border: 'none',
                fontWeight: 600,
                fontSize: '13px',
                cursor: 'pointer',
                boxShadow: '0 2px 8px rgba(239, 35, 60, 0.25)',
              }}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/>
              </svg>
              View Documents
            </button>
          )}

          {/* Export Reports Dropdown */}
          <div ref={exportMenuRef} className="company-dash-export" style={{ position: 'relative' }}>
            <button
              type="button"
              onClick={() => setExportMenuOpen((prev) => !prev)}
              disabled={exportingReport !== null || loading}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: '7px',
                backgroundColor: exportMenuOpen ? '#ffedef' : '#ffffff',
                color: exportMenuOpen ? '#d90429' : '#334155',
                padding: '9px 15px',
                borderRadius: '8px',
                border: exportMenuOpen ? '1px solid #fcc9d0' : '1px solid #cbd5e1',
                fontWeight: 600,
                fontSize: '13px',
                cursor: exportingReport || loading ? 'not-allowed' : 'pointer',
                boxShadow: '0 1px 2px rgba(0,0,0,0.05)',
              }}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" /><polyline points="7 10 12 15 17 10" /><line x1="12" y1="15" x2="12" y2="3" />
              </svg>
              {exportingReport ? 'Exporting...' : 'Export Reports'}
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" style={{ opacity: 0.7 }}>
                <polyline points="6 9 12 15 18 9" />
              </svg>
            </button>

            {exportMenuOpen && (
              <div
                style={{
                  position: 'absolute',
                  right: 0,
                  top: 'calc(100% + 6px)',
                  minWidth: '210px',
                  backgroundColor: '#ffffff',
                  border: '1px solid #e2e8f0',
                  borderRadius: '10px',
                  boxShadow: '0 10px 25px -5px rgba(15, 23, 42, 0.12), 0 4px 10px -2px rgba(15, 23, 42, 0.06)',
                  padding: '6px',
                  zIndex: 50,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: '2px',
                }}
              >
                {[
                  { id: 'documents', label: 'Documents CSV', title: 'Export branch documents matching filters' },
                  { id: 'invoices', label: 'Invoices CSV', title: 'Export branch invoices matching filters' },
                  { id: 'failed-jobs', label: 'Failed Jobs CSV', title: 'Export failed processing jobs diagnostics for this branch', danger: true },
                ].map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    disabled={exportingReport !== null}
                    title={item.title}
                    onClick={() => {
                      setExportMenuOpen(false);
                      handleExportCsv(item.id);
                    }}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: '8px',
                      width: '100%',
                      textAlign: 'left',
                      padding: '8px 10px',
                      borderRadius: '6px',
                      border: 'none',
                      backgroundColor: 'transparent',
                      color: item.danger ? '#991b1b' : '#334155',
                      fontSize: '13px',
                      fontWeight: 500,
                      cursor: exportingReport ? 'not-allowed' : 'pointer',
                    }}
                    onMouseEnter={(e) => {
                      e.currentTarget.style.backgroundColor = item.danger ? '#fef2f2' : '#f8fafc';
                    }}
                    onMouseLeave={(e) => {
                      e.currentTarget.style.backgroundColor = 'transparent';
                    }}
                  >
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" /><polyline points="7 10 12 15 17 10" /><line x1="12" y1="15" x2="12" y2="3" />
                    </svg>
                    {exportingReport === item.id ? 'Exporting...' : item.label}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* ── Compact Filter & Refresh Strip (Expands on Click/Hover) ──── */}
      <div
        className="company-dash-filter-row"
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'nowrap',
          gap: '8px',
          marginBottom: '18px',
        }}
      >
        <div
          ref={filterContainerRef}
          style={{ position: 'relative', display: 'inline-flex', alignItems: 'center', gap: '8px', flex: '1 1 auto', minWidth: 0 }}
          onMouseEnter={() => {
            if (filterHoverTimeoutRef.current) clearTimeout(filterHoverTimeoutRef.current);
            setFiltersHovered(true);
          }}
          onMouseLeave={() => {
            if (filterContainerRef.current?.contains(document.activeElement) && document.activeElement?.tagName !== 'BUTTON') {
              return;
            }
            filterHoverTimeoutRef.current = setTimeout(() => setFiltersHovered(false), 160);
          }}
        >
          <button
            type="button"
            onClick={() => setFiltersPinned((prev) => !prev)}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: '7px',
              padding: '7px 10px',
              borderRadius: '8px',
              border: filtersVisible ? '1px solid #fcc9d0' : '1px solid #dce4e9',
              backgroundColor: filtersVisible ? '#ffedef' : '#ffffff',
              color: filtersVisible ? '#d90429' : '#334155',
              fontSize: '12.5px',
              fontWeight: 600,
              cursor: 'pointer',
              boxShadow: '0 1px 2px rgba(0,0,0,0.03)',
              maxWidth: '100%',
              minWidth: 0,
            }}
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" style={{ flexShrink: 0 }}>
              <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3" />
            </svg>
            <span style={{ flexShrink: 0 }}>Filters</span>
            <span style={{ color: filtersVisible ? '#fcc9d0' : '#cbd5e1', flexShrink: 0 }}>|</span>
            <span style={{ color: filtersVisible ? '#b91c1c' : '#475569', fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{activeFilterSummary}</span>
            <svg
              width="12"
              height="12"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.2"
              style={{
                flexShrink: 0,
                opacity: 0.65,
                transform: filtersVisible ? 'rotate(180deg)' : 'rotate(0deg)',
                transition: 'transform 0.15s ease',
              }}
            >
              <polyline points="6 9 12 15 18 9" />
            </svg>
          </button>

          {filtersVisible && (
            <div
              className="company-dash-filter-popover"
              style={{
                position: 'absolute',
                left: 0,
                top: 'calc(100% + 6px)',
                minWidth: '460px',
                maxWidth: 'calc(100vw - 24px)',
                backgroundColor: '#ffffff',
                border: '1px solid #e2e8f0',
                borderRadius: '10px',
                boxShadow: '0 12px 28px -6px rgba(15, 23, 42, 0.14), 0 4px 12px -2px rgba(15, 23, 42, 0.06)',
                padding: '14px 16px',
                zIndex: 45,
                display: 'flex',
                flexDirection: 'column',
                gap: '12px',
                boxSizing: 'border-box',
              }}
            >
              <div>
                <div style={{ fontSize: '11.5px', fontWeight: 700, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.4px', marginBottom: '7px' }}>
                  Time Window
                </div>
                <div className="company-dash-time-presets" style={{ display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
                  {[
                    { id: 'last7', label: 'Last 7 Days' },
                    { id: 'last30', label: 'Last 30 Days' },
                    { id: 'month', label: 'This Month' },
                    { id: 'all', label: 'All Time' },
                    { id: 'custom', label: 'Custom' },
                  ].map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      onClick={() => setDatePreset(p.id)}
                      style={{
                        padding: '5px 11px',
                        borderRadius: '6px',
                        border: datePreset === p.id ? '1px solid #ef233c' : '1px solid #cbd5e1',
                        backgroundColor: datePreset === p.id ? '#fef2f2' : '#ffffff',
                        color: datePreset === p.id ? '#b91c1c' : '#475569',
                        fontSize: '12.5px',
                        fontWeight: 600,
                        cursor: 'pointer',
                      }}
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
              </div>

              {datePreset === 'custom' && (
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                  <input
                    type="date"
                    value={customFrom}
                    onChange={(e) => setCustomFrom(e.target.value)}
                    style={{
                      padding: '5px 8px',
                      borderRadius: '6px',
                      border: '1px solid #cbd5e1',
                      fontSize: '12px',
                      color: '#0f172a',
                    }}
                  />
                  <span style={{ color: '#94a3b8', fontSize: '12px' }}>to</span>
                  <input
                    type="date"
                    value={customTo}
                    onChange={(e) => setCustomTo(e.target.value)}
                    style={{
                      padding: '5px 8px',
                      borderRadius: '6px',
                      border: '1px solid #cbd5e1',
                      fontSize: '12px',
                      color: '#0f172a',
                    }}
                  />
                </div>
              )}

              {branches.length > 1 && (
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '10px', paddingTop: '4px', borderTop: '1px solid #f1f5f9' }}>
                  <label style={{ fontSize: '12.5px', fontWeight: 600, color: '#475569' }}>
                    Branch
                  </label>
                  <select
                    value={selectedBranchId || ''}
                    onChange={(e) => setSelectedBranchId(Number(e.target.value))}
                    style={{
                      padding: '5px 10px',
                      borderRadius: '6px',
                      border: '1px solid #cbd5e1',
                      fontSize: '12.5px',
                      color: '#0f172a',
                      backgroundColor: '#ffffff',
                      cursor: 'pointer',
                      minWidth: '200px',
                    }}
                  >
                    {branches.map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.name} ({b.code})
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>
          )}
        </div>

        <button
          onClick={loadDashboard}
          disabled={loading}
          title="Refresh"
          aria-label="Refresh"
          style={{
            width: '34px',
            height: '34px',
            padding: 0,
            borderRadius: '8px',
            border: '1px solid #e2e8f0',
            backgroundColor: '#ffffff',
            color: '#334155',
            cursor: loading ? 'not-allowed' : 'pointer',
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            flexShrink: 0,
            boxShadow: '0 1px 2px rgba(0,0,0,0.03)',
          }}
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" style={{ animation: loading ? 'spin 1s linear infinite' : 'none' }}>
            <path d="M23 4v6h-6"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>
          </svg>
        </button>
      </div>

      {/* ── Error Banner ────────────────────────────────────────────── */}
      {error && (
        <div style={{
          backgroundColor: '#fef2f2',
          border: '1px solid #fecaca',
          borderRadius: '8px',
          padding: '14px 18px',
          color: '#991b1b',
          marginBottom: '24px',
          fontSize: '14px',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
        }}>
          <div><strong>Error:</strong> {error}</div>
          <button
            onClick={loadDashboard}
            style={{
              background: 'none',
              border: 'none',
              color: '#991b1b',
              fontWeight: 700,
              cursor: 'pointer',
              textDecoration: 'underline'
            }}
          >
            Retry
          </button>
        </div>
      )}

      {/* ── Loading Spinner ─────────────────────────────────────────── */}
      {loading && !data && (
        <div style={{ display: 'flex', justifyContent: 'center', padding: '60px 0' }}>
          <div style={{ textAlign: 'center', color: '#64748b' }}>
            <div className="spinner" style={{ margin: '0 auto 12px' }} />
            Loading branch operational metrics...
          </div>
        </div>
      )}

      {/* ── Content (When Data Loaded) ──────────────────────────────── */}
      {data && (
        <>
          {/* Failed Background Jobs Alert Banner */}
          {jobs.failed > 0 && recent_failed_jobs.length > 0 && !dismissedFailureAlert && (
            <div
              role="alert"
              style={{
                backgroundColor: '#fff1f2',
                border: '1px solid #fecdd3',
                borderRadius: '10px',
                padding: '14px 20px',
                marginBottom: '24px',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                flexWrap: 'wrap',
                gap: '12px',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                <div style={{
                  width: '32px',
                  height: '32px',
                  borderRadius: '50%',
                  backgroundColor: '#fee2e2',
                  color: '#e11d48',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  flexShrink: 0,
                }}>
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5">
                    <circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>
                  </svg>
                </div>
                <div>
                  <div style={{ fontSize: '14px', fontWeight: 700, color: '#9f1239' }}>
                    {jobs.failed} Background Processing {jobs.failed === 1 ? 'Job' : 'Jobs'} Failed in this Branch
                  </div>
                  <div style={{ fontSize: '12px', color: '#be123c', marginTop: '2px' }}>
                    Review the diagnostic summaries below and reprocess affected documents.
                  </div>
                </div>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                <button
                  type="button"
                  onClick={() => {
                    const el = document.getElementById('recent-job-diagnostics');
                    if (el) el.scrollIntoView({ behavior: 'smooth' });
                  }}
                  style={{
                    padding: '7px 12px',
                    borderRadius: '6px',
                    backgroundColor: '#ffffff',
                    border: '1px solid #fecdd3',
                    color: '#9f1239',
                    fontSize: '12px',
                    fontWeight: 600,
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '4px',
                  }}
                >
                  View Diagnostics ↓
                </button>

                <button
                  type="button"
                  onClick={() => handleExportCsv('failed-jobs')}
                  disabled={exportingReport !== null}
                  style={{
                    padding: '7px 12px',
                    borderRadius: '6px',
                    backgroundColor: '#ffffff',
                    border: '1px solid #fecdd3',
                    color: '#9f1239',
                    fontSize: '12px',
                    fontWeight: 700,
                    cursor: exportingReport ? 'not-allowed' : 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '6px',
                  }}
                >
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>
                  </svg>
                  Export Failed Jobs
                </button>

                <button
                  type="button"
                  onClick={() => setDismissedFailureAlert(true)}
                  aria-label="Dismiss failure alert"
                  title="Close alert"
                  style={{
                    width: '32px',
                    height: '32px',
                    borderRadius: '6px',
                    border: '1px solid #fecdd3',
                    backgroundColor: '#ffffff',
                    color: '#9f1239',
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    fontSize: '16px',
                    fontWeight: 700,
                    lineHeight: 1,
                    transition: 'all 0.15s ease-in-out',
                  }}
                  onMouseEnter={(e) => {
                    e.currentTarget.style.backgroundColor = '#fee2e2';
                  }}
                  onMouseLeave={(e) => {
                    e.currentTarget.style.backgroundColor = '#ffffff';
                  }}
                >
                  ✕
                </button>
              </div>
            </div>
          )}

          {data?.storage_quota?.is_over_quota && (
            <StorageQuotaBar summary={data.storage_quota} compact />
          )}

          {/* ── Key KPI Cards ────────────────────────────────────────── */}
          <div className="dashboard-metrics-row" style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
            gap: '16px',
            marginBottom: '28px',
          }}>
            {/* Card 1: Documents */}
            <div style={{
              backgroundColor: '#ffffff',
              borderRadius: '12px',
              border: '1px solid #e2e8f0',
              padding: '20px',
              boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
            }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '8px' }}>
                <span style={{ fontSize: '12px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                  Branch Documents
                </span>
                <div style={{ width: '28px', height: '28px', borderRadius: '6px', backgroundColor: '#fee2e2', color: '#dc2626', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
                </div>
              </div>
              <div style={{ fontSize: '28px', fontWeight: 700, color: '#0f172a' }}>
                {formatNumber(docTotal)}
              </div>
              <div style={{ fontSize: '12px', color: '#64748b', marginTop: '4px' }}>
                <span style={{ color: '#16a34a', fontWeight: 600 }}>{docStatus.completed || 0} completed</span> &middot; {docStatus.failed || 0} failed
              </div>
            </div>

            {/* Card 2: Storage Used */}
            <div style={{
              backgroundColor: '#ffffff',
              borderRadius: '12px',
              border: data?.storage_quota?.is_over_quota ? '1px solid #fecaca' : '1px solid #e2e8f0',
              padding: '20px',
              boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
            }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '8px' }}>
                <span style={{ fontSize: '12px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                  Storage Volume
                </span>
                <div style={{ width: '28px', height: '28px', borderRadius: '6px', backgroundColor: '#fff7ed', color: '#ea580c', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>
                </div>
              </div>
              <div style={{ fontSize: '20px', fontWeight: 700, color: '#0f172a' }}>
                {formatStorageBytes(documents.storage_used_bytes || 0)}
                {data?.storage_quota?.limit_bytes ? (
                  <span style={{ fontSize: '13px', fontWeight: 500, color: '#64748b' }}> / {formatStorageBytes(data.storage_quota.limit_bytes)}</span>
                ) : null}
              </div>
              {data?.storage_quota && (
                <div style={{ marginTop: '10px', height: '5px', width: '100%', backgroundColor: '#f1f5f9', borderRadius: '3px', overflow: 'hidden' }}>
                  <div style={{ height: '100%', width: `${Math.min(data.storage_quota.usage_pct || 0, 100)}%`, backgroundColor: data.storage_quota.is_over_quota ? '#dc2626' : (data.storage_quota.usage_pct > 80 ? '#f59e0b' : '#10b981') }} />
                </div>
              )}
              <div style={{ fontSize: '11px', color: '#64748b', marginTop: '6px', display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: '4px' }}>
                <span>Branch: {formatStorageBytes(documents.storage_used_bytes || 0)}</span>
                {data?.storage_quota && (
                  <span>Quota: {data.storage_quota.usage_pct ?? 0}% used</span>
                )}
              </div>
            </div>

            {/* Card 3: Invoices Total */}
            <div style={{
              backgroundColor: '#ffffff',
              borderRadius: '12px',
              border: '1px solid #e2e8f0',
              padding: '20px',
              boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
            }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '8px' }}>
                <span style={{ fontSize: '12px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                  Invoice Volume
                </span>
                <div style={{ width: '28px', height: '28px', borderRadius: '6px', backgroundColor: '#f0fdf4', color: '#16a34a', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><rect x="2" y="3" width="20" height="14" rx="2" ry="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>
                </div>
              </div>
              <div style={{ fontSize: '20px', fontWeight: 700, color: '#0f172a' }}>
                {formatCurrencyINR(invoices.total_grand_amount || 0)}
              </div>
              <div style={{ fontSize: '12px', color: '#64748b', marginTop: '4px' }}>
                {invoices.total_invoices || 0} total invoices ({invoices.by_kind?.generated?.count || 0} outbound sales)
              </div>
            </div>

            {/* Card 4: AI Usage Spend */}
            <div style={{
              backgroundColor: '#ffffff',
              borderRadius: '12px',
              border: '1px solid #e2e8f0',
              padding: '20px',
              boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
            }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '8px' }}>
                <span style={{ fontSize: '12px', fontWeight: 600, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                  Branch AI Spend
                </span>
                <span style={{ fontSize: '11px', fontWeight: 600, color: '#0284c7', backgroundColor: '#e0f2fe', padding: '2px 7px', borderRadius: '4px', whiteSpace: 'nowrap', flexShrink: 0 }}>
                  ₹ / $ Dual
                </span>
              </div>
              <div style={{ fontSize: '22px', fontWeight: 700, color: '#0f172a' }}>
                {formatCurrencyINR(ai_usage.cost_inr !== undefined ? ai_usage.cost_inr : (ai_usage.estimated_cost_usd || 0) * (ai_usage.exchange_rate || 85))}
              </div>
              <div style={{ fontSize: '12px', fontWeight: 600, color: '#475569', marginTop: '2px' }}>
                {formatUSD(ai_usage.estimated_cost_usd || 0)} USD
              </div>
              <div style={{ fontSize: '11px', color: '#64748b', marginTop: '6px' }}>
                {formatNumber(ai_usage.total_calls || 0)} calls &middot; {formatNumber(ai_usage.total_tokens || 0)} tokens
              </div>
            </div>
          </div>

          {/* ── Document OCR Status & Progress ───────────────────────── */}
          <div className="storage-card-body" style={{
            backgroundColor: '#ffffff',
            border: '1px solid #e2e8f0',
            borderRadius: '12px',
            padding: '24px',
            marginBottom: '28px',
            boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
          }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '8px', marginBottom: '16px' }}>
              <div>
                <h3 style={{ fontSize: '16px', fontWeight: 700, margin: '0 0 4px 0', color: '#0f172a' }}>
                  Document Ingestion &amp; OCR Throughput
                </h3>
                <p style={{ margin: 0, fontSize: '13px', color: '#64748b' }}>
                  Distribution of documents by extraction pipeline status.
                </p>
              </div>

              {onNavigateToDocs && (
                <button
                  onClick={onNavigateToDocs}
                  style={{
                    fontSize: '12px',
                    fontWeight: 600,
                    color: '#ef233c',
                    background: 'none',
                    border: 'none',
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '4px',
                  }}
                >
                  View Documents &rarr;
                </button>
              )}
            </div>

            {/* Visual Stacked Progress Bar */}
            <div style={{
              height: '10px',
              width: '100%',
              backgroundColor: '#f1f5f9',
              borderRadius: '5px',
              overflow: 'hidden',
              display: 'flex',
              marginBottom: '12px',
            }}>
              {pctCompleted > 0 && (
                <div
                  style={{ width: `${pctCompleted}%`, backgroundColor: '#10b981' }}
                  title={`Completed: ${docStatus.completed || 0} (${pctCompleted}%)`}
                />
              )}
              {pctProcessing > 0 && (
                <div
                  style={{ width: `${pctProcessing}%`, backgroundColor: '#3b82f6' }}
                  title={`Processing: ${docStatus.processing || 0} (${pctProcessing}%)`}
                />
              )}
              {pctUploaded > 0 && (
                <div
                  style={{ width: `${pctUploaded}%`, backgroundColor: '#f59e0b' }}
                  title={`Uploaded: ${docStatus.uploaded || 0} (${pctUploaded}%)`}
                />
              )}
              {pctFailed > 0 && (
                <div
                  style={{ width: `${pctFailed}%`, backgroundColor: '#ef4444' }}
                  title={`Failed: ${docStatus.failed || 0} (${pctFailed}%)`}
                />
              )}
            </div>

            {/* Status Breakdown Grid */}
            <div style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(115px, 1fr))',
              gap: '10px',
            }}>
              <div style={{ padding: '10px 12px', borderRadius: '6px', backgroundColor: '#f0fdf4', border: '1px solid #bbf7d0', textAlign: 'center' }}>
                <div style={{ fontSize: '10.5px', fontWeight: 700, color: '#166534', textTransform: 'uppercase' }}>Completed</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#14532d', marginTop: '2px' }}>
                  {formatNumber(docStatus.completed || 0)}
                </div>
                <div style={{ fontSize: '10.5px', color: '#166534', marginTop: '2px' }}>
                  {pctCompleted}% of total
                </div>
              </div>

              <div style={{ padding: '10px 12px', borderRadius: '6px', backgroundColor: '#eff6ff', border: '1px solid #bfdbfe', textAlign: 'center' }}>
                <div style={{ fontSize: '10.5px', fontWeight: 700, color: '#1e40af', textTransform: 'uppercase' }}>Processing</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#1e3a8a', marginTop: '2px' }}>
                  {formatNumber(docStatus.processing || 0)}
                </div>
                <div style={{ fontSize: '10.5px', color: '#1e40af', marginTop: '2px' }}>
                  {pctProcessing}% in queue/OCR
                </div>
              </div>

              <div style={{ padding: '10px 12px', borderRadius: '6px', backgroundColor: '#fffbeb', border: '1px solid #fde68a', textAlign: 'center' }}>
                <div style={{ fontSize: '10.5px', fontWeight: 700, color: '#92400e', textTransform: 'uppercase' }}>Uploaded</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#78350f', marginTop: '2px' }}>
                  {formatNumber(docStatus.uploaded || 0)}
                </div>
                <div style={{ fontSize: '10.5px', color: '#92400e', marginTop: '2px' }}>
                  {pctUploaded}% awaiting processing
                </div>
              </div>

              <div style={{ padding: '10px 12px', borderRadius: '6px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', textAlign: 'center' }}>
                <div style={{ fontSize: '10.5px', fontWeight: 700, color: '#991b1b', textTransform: 'uppercase' }}>Failed</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#7f1d1d', marginTop: '2px' }}>
                  {formatNumber(docStatus.failed || 0)}
                </div>
                <div style={{ fontSize: '10.5px', color: '#991b1b', marginTop: '2px' }}>
                  {pctFailed}% error rate
                </div>
              </div>
            </div>
          </div>

          {/* ── Invoice Financial Summary ────────────────────────────── */}
          <div className="storage-card-body" style={{
            backgroundColor: '#ffffff',
            border: '1px solid #e2e8f0',
            borderRadius: '12px',
            padding: '24px',
            marginBottom: '28px',
            boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
          }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '16px' }}>
              <div>
                <h3 style={{ fontSize: '16px', fontWeight: 700, margin: '0 0 4px 0', color: '#0f172a' }}>
                  Branch Invoice &amp; Tax Summary
                </h3>
                <p style={{ margin: 0, fontSize: '13px', color: '#64748b' }}>
                  Financial aggregates for supplier copies and generated sales invoices.
                </p>
              </div>
            </div>

            <div className="branch-invoice-summary-grid" style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
              gap: '12px',
              marginBottom: '14px',
            }}>
              <div style={{ padding: '12px', borderRadius: '6px', backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', textAlign: 'center' }}>
                <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 600 }}>Total Taxable Value</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#0f172a', marginTop: '3px' }}>
                  {formatCurrencyINR(invoices.total_taxable_amount || 0)}
                </div>
              </div>

              <div style={{ padding: '12px', borderRadius: '6px', backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', textAlign: 'center' }}>
                <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 600 }}>Total GST Tax Amount</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#0f172a', marginTop: '3px' }}>
                  {formatCurrencyINR(invoices.total_tax_amount || 0)}
                </div>
              </div>

              <div style={{ padding: '12px', borderRadius: '6px', backgroundColor: '#f8fafc', border: '1px solid #e2e8f0', textAlign: 'center' }}>
                <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 600 }}>Total Grand Amount</div>
                <div style={{ fontSize: '18px', fontWeight: 700, color: '#0f172a', marginTop: '3px' }}>
                  {formatCurrencyINR(invoices.total_grand_amount || 0)}
                </div>
              </div>
            </div>

            {/* Breakdown by Kind Table */}
            <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
              <table style={{ width: '100%', minWidth: '580px', borderCollapse: 'collapse', fontSize: '12px', textAlign: 'left' }}>
                <thead>
                  <tr style={{ borderBottom: '1px solid #e2e8f0', color: '#64748b', fontSize: '10.5px', textTransform: 'uppercase', letterSpacing: '0.4px', backgroundColor: '#f8fafc', whiteSpace: 'nowrap' }}>
                    <th style={{ padding: '8px 10px' }}>Invoice Kind</th>
                    <th style={{ padding: '8px 10px', textAlign: 'right' }}>Count</th>
                    <th style={{ padding: '8px 10px', textAlign: 'right' }}>Taxable Value</th>
                    <th style={{ padding: '8px 10px', textAlign: 'right' }}>GST Tax</th>
                    <th style={{ padding: '8px 10px', textAlign: 'right' }}>Grand Total</th>
                  </tr>
                </thead>
                <tbody>
                  <tr style={{ borderBottom: '1px solid #f1f5f9' }}>
                    <td style={{ padding: '8px 10px', fontWeight: 600, color: '#0f172a' }}>
                      Supplier Invoices (Uploaded Copies)
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                      {formatNumber(invoices.by_kind?.copy?.count || 0)}
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right', fontFamily: 'monospace' }}>
                      {formatCurrencyINR(invoices.by_kind?.copy?.taxable || 0)}
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right', fontFamily: 'monospace' }}>
                      {formatCurrencyINR(invoices.by_kind?.copy?.tax || 0)}
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right', fontWeight: 600, fontFamily: 'monospace' }}>
                      {formatCurrencyINR(invoices.by_kind?.copy?.grand_total || 0)}
                    </td>
                  </tr>

                  <tr style={{ borderBottom: '1px solid #f1f5f9' }}>
                    <td style={{ padding: '8px 10px', fontWeight: 600, color: '#0f172a' }}>
                      Outbound Sales Invoices (Generated)
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                      {formatNumber(invoices.by_kind?.generated?.count || 0)}
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right', fontFamily: 'monospace' }}>
                      {formatCurrencyINR(invoices.by_kind?.generated?.taxable || 0)}
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right', fontFamily: 'monospace' }}>
                      {formatCurrencyINR(invoices.by_kind?.generated?.tax || 0)}
                    </td>
                    <td style={{ padding: '8px 10px', textAlign: 'right', fontWeight: 600, fontFamily: 'monospace' }}>
                      {formatCurrencyINR(invoices.by_kind?.generated?.grand_total || 0)}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          {/* ── Recent Failed Background Jobs Diagnostic ──────────────── */}
          <div
            id="recent-job-diagnostics"
            className="storage-card-body"
            style={{
            backgroundColor: '#ffffff',
            border: '1px solid #e2e8f0',
            borderRadius: '12px',
            padding: '24px',
            marginBottom: '28px',
            boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
          }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '8px', marginBottom: '16px' }}>
              <div>
                <h3 style={{ fontSize: '16px', fontWeight: 700, margin: '0 0 4px 0', color: '#0f172a' }}>
                  Recent Background Job Diagnostics
                </h3>
                <p style={{ margin: 0, fontSize: '13px', color: '#64748b' }}>
                  Safe, sanitized failure reasons and one-click reprocessing for this branch.
                </p>
              </div>

              {recent_failed_jobs.length > 0 && (
                <button
                  onClick={() => handleExportCsv('failed-jobs')}
                  disabled={exportingReport !== null}
                  style={{
                    fontSize: '12px',
                    fontWeight: 600,
                    color: '#ef233c',
                    background: 'none',
                    border: 'none',
                    cursor: 'pointer',
                  }}
                >
                  Export Diagnostic Report &rarr;
                </button>
              )}
            </div>

            {recent_failed_jobs.length === 0 ? (
              <div style={{
                padding: '24px 0',
                textAlign: 'center',
                color: '#16a34a',
                fontSize: '13px',
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: '6px',
              }}>
                <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>
                </svg>
                <span style={{ fontWeight: 600 }}>All background jobs completed successfully!</span>
                <span style={{ color: '#64748b', fontSize: '11.5px' }}>No failed jobs recorded for this branch.</span>
              </div>
            ) : (
              <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
                <table style={{ width: '100%', minWidth: '640px', borderCollapse: 'collapse', fontSize: '12px', textAlign: 'left' }}>
                  <thead>
                    <tr style={{ borderBottom: '1px solid #e2e8f0', color: '#64748b', fontSize: '10.5px', textTransform: 'uppercase', letterSpacing: '0.4px', backgroundColor: '#f8fafc', whiteSpace: 'nowrap' }}>
                      <th style={{ padding: '8px 10px' }}>Job ID</th>
                      <th style={{ padding: '8px 10px' }}>Document</th>
                      <th style={{ padding: '8px 10px' }}>Attempts</th>
                      <th style={{ padding: '8px 10px' }}>Error Diagnostic</th>
                      <th style={{ padding: '8px 10px' }}>Last Updated</th>
                      <th style={{ padding: '8px 10px', textAlign: 'right' }}>Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {recent_failed_jobs.map((job) => (
                      <tr key={job.job_id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                        <td style={{ padding: '8px 10px', fontFamily: 'monospace', fontWeight: 600, color: '#0f172a' }}>
                          #{job.job_id}
                        </td>
                        <td style={{ padding: '8px 10px', color: '#334155' }}>
                          {job.document_filename || (job.document_id ? `Document #${job.document_id}` : '—')}
                        </td>
                        <td style={{ padding: '8px 10px', color: '#64748b' }}>
                          <span style={{
                            padding: '1px 6px',
                            borderRadius: '4px',
                            fontSize: '10.5px',
                            fontWeight: 700,
                            backgroundColor: job.attempts >= job.max_attempts ? '#fee2e2' : '#fef3c7',
                            color: job.attempts >= job.max_attempts ? '#991b1b' : '#92400e',
                          }}>
                            {job.attempts} / {job.max_attempts}
                          </span>
                        </td>
                        <td style={{ padding: '8px 10px', color: '#991b1b', maxWidth: '380px' }}>
                          <div style={{ fontWeight: 600, fontSize: '11.5px' }}>{job.error_code}</div>
                          <div style={{
                            fontSize: '11px',
                            color: '#64748b',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                            maxWidth: '380px',
                          }} title={job.error_summary}>
                            {job.error_summary || 'Processing terminated unexpectedly.'}
                          </div>
                        </td>
                        <td style={{ padding: '8px 10px', color: '#64748b', fontSize: '11.5px' }}>
                          {formatDateTime(job.updated_at)}
                        </td>
                        <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                          {job.can_reprocess && job.document_id ? (
                            <button
                              onClick={() => handleReprocess(job.document_id, job.job_id)}
                              disabled={reprocessingJobId === job.job_id}
                              style={{
                                padding: '4px 10px',
                                borderRadius: '5px',
                                border: '1px solid #cbd5e1',
                                backgroundColor: '#ffffff',
                                color: '#0f172a',
                                fontSize: '11.5px',
                                fontWeight: 600,
                                cursor: reprocessingJobId === job.job_id ? 'not-allowed' : 'pointer',
                                display: 'inline-flex',
                                alignItems: 'center',
                                gap: '4px',
                              }}
                            >
                              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" style={{ animation: reprocessingJobId === job.job_id ? 'spin 1s linear infinite' : 'none' }}>
                                <polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>
                              </svg>
                              {reprocessingJobId === job.job_id ? 'Queuing...' : 'Reprocess'}
                            </button>
                          ) : (
                            <span style={{ fontSize: '11px', color: '#94a3b8' }}>N/A</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </>
      )}
      <CsvExportMfaModal {...csvMfaModalProps} />
    </div>
  );
}
