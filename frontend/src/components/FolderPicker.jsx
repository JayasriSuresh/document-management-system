import React, { useState, useEffect, useCallback } from 'react';
import { api } from '../api';

/**
 * Reusable lazy-loaded hierarchical folder picker.
 *
 * Uses GET /api/folders?root_only=true / ?parent_folder_id=<id>&include_counts=false
 * so selecting a folder remains responsive even on companies with thousands of folders.
 */
export default function FolderPicker({
  value = null, // folder id (number) or null (Unfiled / Root)
  onChange,
  allowNullOption = true,
  nullLabel = 'Unfiled (No Folder)',
  nullDescription = 'Keep outside any folder',
  evaluateFolder = null, // optional (folder) => { allowed: boolean, reason?: string }
  scopeFilter = 'all',
  excludeFolderId = null, // useful for move-folder to disable subtree rooted at excludeFolderId
  disabled = false,
  refreshKey = 0,
  emptyMessage = 'No folders available yet.',
  maxHeight = 240,
  ariaLabel = 'Destination folder picker',
}) {
  const [rootFolders, setRootFolders] = useState([]);
  const [childrenByParent, setChildrenByParent] = useState({});
  const [expandedIds, setExpandedIds] = useState(() => new Set());
  const [loadingRoots, setLoadingRoots] = useState(true);
  const [loadingChildrenIds, setLoadingChildrenIds] = useState(() => new Set());
  const [error, setError] = useState('');

  const loadRoots = useCallback(async () => {
    setLoadingRoots(true);
    setError('');
    try {
      const data = await api.listFolders({
        rootOnly: true,
        scope: scopeFilter,
        includeCounts: false,
      });
      setRootFolders(Array.isArray(data) ? data : []);
    } catch (err) {
      setError(err.message || 'Failed to load folders.');
      setRootFolders([]);
    } finally {
      setLoadingRoots(false);
    }
  }, [scopeFilter, refreshKey]);

  useEffect(() => {
    loadRoots();
  }, [loadRoots]);

  const toggleExpand = async (folder) => {
    const fid = Number(folder.id);
    if (expandedIds.has(fid)) {
      setExpandedIds((prev) => {
        const next = new Set(prev);
        next.delete(fid);
        return next;
      });
      return;
    }

    setExpandedIds((prev) => new Set(prev).add(fid));
    if (!childrenByParent[fid]) {
      setLoadingChildrenIds((prev) => new Set(prev).add(fid));
      try {
        const kids = await api.listFolders({
          parentFolderId: fid,
          includeCounts: false,
        });
        setChildrenByParent((prev) => ({
          ...prev,
          [fid]: Array.isArray(kids) ? kids : [],
        }));
      } catch (err) {
        setError(err.message || 'Failed to load subfolders.');
      } finally {
        setLoadingChildrenIds((prev) => {
          const next = new Set(prev);
          next.delete(fid);
          return next;
        });
      }
    }
  };

  const renderNode = (folder, level = 0, ancestorExcluded = false) => {
    const fid = Number(folder.id);
    const isExcludedSubtree = ancestorExcluded || (excludeFolderId !== null && Number(excludeFolderId) === fid);
    const hasChildren = Number(folder.child_folder_count || 0) > 0;
    const isExpanded = expandedIds.has(fid);
    const isLoadingKids = loadingChildrenIds.has(fid);
    const kids = childrenByParent[fid] || [];

    const check = isExcludedSubtree
      ? { allowed: false, reason: 'Cannot select the folder itself or its descendant.' }
      : evaluateFolder
      ? evaluateFolder(folder)
      : { allowed: true, reason: null };

    const isSelected = value !== null && value !== undefined && Number(value) === fid;
    const isCompanyWide = folder.branch_id === null || folder.branch_id === undefined;

    return (
      <div key={fid}>
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 6,
            padding: '6px 10px',
            paddingLeft: `${10 + level * 18}px`,
            borderRadius: 6,
            backgroundColor: isSelected ? '#eff6ff' : 'transparent',
            border: isSelected ? '1px solid #93c5fd' : '1px solid transparent',
            opacity: check.allowed ? 1 : 0.55,
            cursor: disabled || !check.allowed ? 'not-allowed' : 'pointer',
            marginBottom: 2,
          }}
          title={check.reason || `${folder.name} (${isCompanyWide ? 'Company-Wide' : folder.branch_name || `Branch #${folder.branch_id}`})`}
          onClick={() => {
            if (disabled || !check.allowed) return;
            onChange?.(folder);
          }}
        >
          {hasChildren && !isExcludedSubtree ? (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                if (!disabled) toggleExpand(folder);
              }}
              aria-label={isExpanded ? `Collapse ${folder.name}` : `Expand ${folder.name}`}
              style={{
                width: 18,
                height: 18,
                border: 'none',
                background: '#f1f5f9',
                borderRadius: 4,
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                cursor: 'pointer',
                fontSize: 10,
                color: '#475569',
                flexShrink: 0,
              }}
            >
              {isLoadingKids ? '…' : isExpanded ? '▾' : '▸'}
            </button>
          ) : (
            <span style={{ width: 18, flexShrink: 0 }} />
          )}

          <span style={{ color: isCompanyWide ? '#0369a1' : '#b45309', fontSize: 13, flexShrink: 0 }}>
            📁
          </span>

          <span
            style={{
              fontSize: 13,
              fontWeight: isSelected ? 600 : 500,
              color: '#0f172a',
              flex: 1,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {folder.name}
          </span>

          <span
            style={{
              fontSize: 10.5,
              fontWeight: 600,
              padding: '1px 6px',
              borderRadius: 4,
              backgroundColor: isCompanyWide ? '#e0f2fe' : '#fef3c7',
              color: isCompanyWide ? '#0369a1' : '#92400e',
              flexShrink: 0,
            }}
          >
            {isCompanyWide ? 'Company-Wide' : folder.branch_name || `Branch #${folder.branch_id}`}
          </span>
        </div>

        {!check.allowed && check.reason && (
          <div style={{ fontSize: 11, color: '#94a3b8', paddingLeft: `${36 + level * 18}px`, marginBottom: 4 }}>
            {check.reason}
          </div>
        )}

        {isExpanded && !isExcludedSubtree && kids.length > 0 && (
          <div>
            {kids.map((child) => renderNode(child, level + 1, isExcludedSubtree))}
          </div>
        )}
      </div>
    );
  };

  const nullSelected = value === null || value === undefined || value === '';

  return (
    <div
      role="listbox"
      aria-label={ariaLabel}
      style={{
        border: '1px solid #cbd5e1',
        borderRadius: 8,
        backgroundColor: '#ffffff',
        maxHeight,
        overflowY: 'auto',
        padding: 6,
      }}
    >
      {allowNullOption && (
        <div
          role="option"
          aria-selected={nullSelected}
          onClick={() => {
            if (!disabled) onChange?.(null);
          }}
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 8,
            padding: '7px 10px',
            borderRadius: 6,
            backgroundColor: nullSelected ? '#eff6ff' : 'transparent',
            border: nullSelected ? '1px solid #93c5fd' : '1px solid transparent',
            cursor: disabled ? 'not-allowed' : 'pointer',
            marginBottom: 4,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <span style={{ fontSize: 13 }}>🗂️</span>
            <div>
              <div style={{ fontSize: 13, fontWeight: nullSelected ? 600 : 500, color: '#0f172a' }}>
                {nullLabel}
              </div>
              {nullDescription && (
                <div style={{ fontSize: 11, color: '#64748b' }}>{nullDescription}</div>
              )}
            </div>
          </div>
        </div>
      )}

      {error && (
        <div style={{ fontSize: 12, color: '#dc2626', padding: '6px 10px' }}>{error}</div>
      )}

      {loadingRoots ? (
        <div style={{ fontSize: 12, color: '#64748b', padding: '10px' }}>Loading folders…</div>
      ) : rootFolders.length === 0 ? (
        <div style={{ fontSize: 12, color: '#64748b', padding: '10px' }}>{emptyMessage}</div>
      ) : (
        rootFolders.map((folder) => renderNode(folder, 0, false))
      )}
    </div>
  );
}
