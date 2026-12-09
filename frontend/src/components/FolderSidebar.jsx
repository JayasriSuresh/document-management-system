import React from 'react';
import {
  canManageFolders,
  canManageSpecificFolder,
  canCopySpecificFolder,
  isFolderVisiblyEmpty,
} from '../utils/folderPermissions';

const TreeTrashIcon = () => (
  <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <polyline points="3 6 5 6 21 6" />
    <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
    <path d="M10 11v6" />
    <path d="M14 11v6" />
    <path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2" />
  </svg>
);

const TreeFolderIcon = ({ isCompanyWide }) => (
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" style={{ flexShrink: 0 }}>
    <path
      d="M3 6.5A2.5 2.5 0 0 1 5.5 4H9.6a2 2 0 0 1 1.56.75L12.4 6.3A1.5 1.5 0 0 0 13.57 6.85H18.5A2.5 2.5 0 0 1 21 9.35V17.5A2.5 2.5 0 0 1 18.5 20h-13A2.5 2.5 0 0 1 3 17.5V6.5Z"
      fill={isCompanyWide ? '#bae6fd' : '#fde68a'}
      stroke={isCompanyWide ? '#0284c7' : '#d97706'}
      strokeWidth="1.6"
    />
  </svg>
);

const TreeAllFilesIcon = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.93a2 2 0 0 1-1.66-.9l-.82-1.2A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13c0 1.1.9 2 2 2Z" />
  </svg>
);

const TreeUnfiledIcon = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
    <polyline points="22 12 16 12 14 15 10 15 8 12 2 12" />
    <path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z" />
  </svg>
);

/**
 * Hierarchical folder navigation sidebar with All Documents, Unfiled Documents,
 * lazy-expanded folder nodes, backend visible_document_count pills, and
 * role-gated folder management actions.
 */
export default function FolderSidebar({
  user,
  hasPermission,
  folderMode = 'all', // 'all' | 'unfiled' | 'folder'
  selectedFolderId = null,
  rootFolders = [],
  childrenByParent = {},
  expandedIds = new Set(),
  loadingRoots = false,
  loadingNodeIds = new Set(),
  unfiledCount = 0,
  countMode = 'active', // 'active' | 'trash'
  trashCountsByFolder = null,
  customCountsByFolder = null,
  rootLabel = 'All Documents',
  folderError = '',
  onSelectAll,
  onSelectUnfiled,
  onSelectFolder,
  onToggleExpand,
  onCreateFolder,
  onRenameFolder,
  onMoveFolder,
  onCopyFolder,
  onDeleteFolder,
  onRetry,
  docked = false,
}) {
  const showManageRoot = canManageFolders(user, hasPermission);

  const renderTreeNodes = (folders, level = 0) => {
    if (!folders || folders.length === 0) return null;

    return folders.map((folder) => {
      const fid = Number(folder.id);
      const isSelected = folderMode === 'folder' && Number(selectedFolderId) === fid;
      const hasKids = Number(folder.child_folder_count || 0) > 0 || (childrenByParent[fid] && childrenByParent[fid].length > 0);
      const isExpanded = expandedIds.has(fid);
      const isLoadingKids = loadingNodeIds.has(fid);
      const isCompanyWide = folder.branch_id === null || folder.branch_id === undefined;
      const canManageNode = canManageSpecificFolder(user, hasPermission, folder);
      const canCopyNode = canCopySpecificFolder(user, hasPermission, folder);
      const kids = childrenByParent[fid] || [];

      return (
        <div key={fid} style={{ marginBottom: 2 }}>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '6px 8px',
              paddingLeft: `${8 + level * 14}px`,
              borderRadius: 6,
              backgroundColor: isSelected ? '#fff1f2' : 'transparent',
              border: isSelected ? '1px solid #fecdd3' : '1px solid transparent',
              cursor: 'pointer',
              transition: 'background-color 0.12s',
            }}
            onClick={() => onSelectFolder?.(folder)}
            title={`${folder.name} (${isCompanyWide ? 'Company-Wide' : folder.branch_name || `Branch #${folder.branch_id}`})${folder.description ? ` — ${folder.description}` : ''}`}
          >
            {hasKids ? (
              <button
                type="button"
                aria-label={isExpanded ? `Collapse ${folder.name}` : `Expand ${folder.name}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onToggleExpand?.(folder);
                }}
                style={{
                  width: 18,
                  height: 18,
                  border: 'none',
                  borderRadius: 4,
                  background: '#f1f5f9',
                  color: '#475569',
                  fontSize: 10,
                  cursor: 'pointer',
                  display: 'inline-flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  flexShrink: 0,
                }}
              >
                {isLoadingKids ? '…' : isExpanded ? '▾' : '▸'}
              </button>
            ) : (
              <span style={{ width: 18, flexShrink: 0 }} />
            )}

            <TreeFolderIcon isCompanyWide={isCompanyWide} />

            <div style={{ flex: 1, minWidth: 0 }}>
              <div
                style={{
                  fontSize: 12.5,
                  fontWeight: isSelected ? 700 : 500,
                  color: isSelected ? '#9f1239' : '#0f172a',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                {folder.name}
              </div>
              <div
                style={{
                  fontSize: 10,
                  color: isCompanyWide ? '#0369a1' : '#64748b',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                {isCompanyWide ? 'Company-Wide' : (folder.branch_name || `Branch #${folder.branch_id}`)}
              </div>
            </div>

            <span
              style={{
                fontSize: 10.5,
                fontWeight: 600,
                padding: '1px 6px',
                borderRadius: 10,
                backgroundColor: isSelected ? '#ffe4e6' : '#f1f5f9',
                color: isSelected ? '#9f1239' : '#475569',
                flexShrink: 0,
              }}
              title={countMode === 'trash' ? 'Deleted documents in this folder' : (customCountsByFolder ? 'Items in this folder' : 'Visible documents in this folder')}
            >
              {countMode === 'trash'
                ? (trashCountsByFolder && Object.prototype.hasOwnProperty.call(trashCountsByFolder, fid)
                  ? trashCountsByFolder[fid]
                  : (trashCountsByFolder && trashCountsByFolder.__complete ? 0 : '…'))
                : customCountsByFolder
                ? (customCountsByFolder[fid] ?? 0)
                : (folder.visible_document_count ?? 0)}
            </span>
          </div>

          {/* Inline quick actions when selected or hovered cleanly inside selected row */}
          {isSelected && (canManageNode || canCopyNode) && (
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                gap: 4,
                paddingLeft: `${28 + level * 14}px`,
                paddingRight: 6,
                paddingTop: 3,
                paddingBottom: 4,
              }}
            >
              {canManageNode && (folder.depth || 1) < 10 && (
                <button
                  type="button"
                  onClick={() => onCreateFolder?.(folder)}
                  style={{ fontSize: 10.5, padding: '2px 6px', borderRadius: 4, border: '1px solid #cbd5e1', background: '#fff', color: '#334155', cursor: 'pointer', fontWeight: 500 }}
                  title="Create subfolder"
                >
                  + Subfolder
                </button>
              )}
              {canManageNode && (
                <button
                  type="button"
                  onClick={() => onRenameFolder?.(folder)}
                  style={{ fontSize: 10.5, padding: '2px 6px', borderRadius: 4, border: '1px solid #cbd5e1', background: '#fff', color: '#334155', cursor: 'pointer', fontWeight: 500 }}
                  title="Rename folder"
                >
                  Rename
                </button>
              )}
              {canManageNode && (
                <button
                  type="button"
                  onClick={() => onMoveFolder?.(folder)}
                  style={{ fontSize: 10.5, padding: '2px 6px', borderRadius: 4, border: '1px solid #cbd5e1', background: '#fff', color: '#334155', cursor: 'pointer', fontWeight: 500 }}
                  title="Move folder"
                >
                  Move
                </button>
              )}
              {canCopyNode && (
                <button
                  type="button"
                  onClick={() => onCopyFolder?.(folder)}
                  style={{ fontSize: 10.5, padding: '2px 6px', borderRadius: 4, border: '1px solid #cbd5e1', background: '#fff', color: '#334155', cursor: 'pointer', fontWeight: 500 }}
                  title="Copy folder"
                >
                  Copy
                </button>
              )}
              {canManageNode && (() => {
                const folderEmpty = isFolderVisiblyEmpty(folder, kids);
                return (
                  <button
                    type="button"
                    disabled={!folderEmpty}
                    onClick={() => folderEmpty && onDeleteFolder?.(folder)}
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 4,
                      fontSize: 10.5,
                      padding: '2px 6px',
                      borderRadius: 4,
                      border: folderEmpty ? '1px solid #fecaca' : '1px solid #e2e8f0',
                      background: folderEmpty ? '#fef2f2' : '#f8fafc',
                      color: folderEmpty ? '#b91c1c' : '#94a3b8',
                      cursor: folderEmpty ? 'pointer' : 'not-allowed',
                      opacity: folderEmpty ? 1 : 0.65,
                      fontWeight: 500,
                    }}
                    title={folderEmpty ? 'Delete empty folder' : 'Cannot delete non-empty folder'}
                  >
                    <TreeTrashIcon /> Delete
                  </button>
                );
              })()}
            </div>
          )}

          {isExpanded && kids.length > 0 && (
            <div>{renderTreeNodes(kids, level + 1)}</div>
          )}
        </div>
      );
    });
  };

  return (
    <aside
      aria-label="Folder Navigation"
      style={
        docked
          ? {
              backgroundColor: 'transparent',
              padding: '10px 8px',
              display: 'flex',
              flexDirection: 'column',
              gap: 6,
            }
          : {
              backgroundColor: '#ffffff',
              border: '1px solid #e2e8f0',
              borderRadius: 8,
              padding: 12,
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
            }
      }
    >
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '0 4px 6px 4px', borderBottom: '1px solid #e2e8f0' }}>
        <span style={{ fontSize: 11.5, fontWeight: 700, color: '#475569', textTransform: 'uppercase', letterSpacing: '0.04em' }}>
          {countMode === 'trash' ? 'Folders · Trash' : (docked ? 'This PC' : 'Folders')}
        </span>
        {showManageRoot && (
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={() => onCreateFolder?.(null)}
            style={{ fontSize: 10.5, padding: '2px 7px', borderRadius: 4 }}
          >
            + New Folder
          </button>
        )}
      </div>

      {/* Special Root Views: All Documents & Logical Unfiled */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
        <button
          type="button"
          onClick={() => onSelectAll?.()}
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            width: '100%',
            padding: '7px 10px',
            borderRadius: 6,
            border: folderMode === 'all' ? '1px solid #fecdd3' : '1px solid transparent',
            backgroundColor: folderMode === 'all' ? '#fff1f2' : 'transparent',
            color: folderMode === 'all' ? '#9f1239' : '#1e293b',
            fontWeight: folderMode === 'all' ? 700 : 500,
            fontSize: 12.5,
            cursor: 'pointer',
            textAlign: 'left',
          }}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}><TreeAllFilesIcon /> {rootLabel}</span>
        </button>

        <button
          type="button"
          onClick={() => onSelectUnfiled?.()}
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            width: '100%',
            padding: '7px 10px',
            borderRadius: 6,
            border: folderMode === 'unfiled' ? '1px solid #fecdd3' : '1px solid transparent',
            backgroundColor: folderMode === 'unfiled' ? '#fff1f2' : 'transparent',
            color: folderMode === 'unfiled' ? '#9f1239' : '#1e293b',
            fontWeight: folderMode === 'unfiled' ? 700 : 500,
            fontSize: 12.5,
            cursor: 'pointer',
            textAlign: 'left',
          }}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}><TreeUnfiledIcon /> Unfiled</span>
          <span
            style={{
              fontSize: 10.5,
              fontWeight: 600,
              padding: '1px 6px',
              borderRadius: 10,
              backgroundColor: folderMode === 'unfiled' ? '#ffe4e6' : '#f1f5f9',
              color: folderMode === 'unfiled' ? '#9f1239' : '#475569',
            }}
            title={countMode === 'trash' ? 'Deleted Unfiled documents' : 'Accessible Unfiled documents'}
          >
            {countMode === 'trash' ? (unfiledCount === null || unfiledCount === undefined ? '…' : unfiledCount) : unfiledCount}
          </span>
        </button>
      </div>

      <div style={{ borderTop: '1px solid #f1f5f9', paddingTop: 8, maxHeight: 460, overflowY: 'auto' }}>
        {folderError ? (
          <div style={{ fontSize: 12, color: '#dc2626', padding: 6 }}>
            <div>{folderError}</div>
            {onRetry && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={onRetry}
                style={{ marginTop: 6, fontSize: 11, padding: '2px 8px' }}
              >
                Retry
              </button>
            )}
          </div>
        ) : loadingRoots && rootFolders.length === 0 ? (
          <div style={{ fontSize: 12, color: '#64748b', padding: 8 }}>Loading folders…</div>
        ) : rootFolders.length === 0 ? (
          <div style={{ fontSize: 12, color: '#64748b', padding: 8 }}>
            No folders created yet.
          </div>
        ) : (
          renderTreeNodes(rootFolders, 0)
        )}
      </div>
    </aside>
  );
}
