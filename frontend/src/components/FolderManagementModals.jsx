import React, { useState, useEffect } from 'react';
import { api } from '../api';
import FolderPicker from './FolderPicker';
import {
  isGlobalAdmin,
  getUserAssignedBranchIds,
  evaluateFolderMoveTarget,
  evaluateFolderCopyTarget,
  isFolderVisiblyEmpty,
} from '../utils/folderPermissions';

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
  maxWidth: 520,
  boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.15)',
  border: '1px solid #e2e8f0',
  overflow: 'hidden',
};

/**
 * Create / Rename / Move / Copy / Delete Empty Folder modals.
 * Respects approved backend contracts and cross-branch confirmation rules.
 */
export function CreateFolderModal({
  isOpen,
  user,
  parentFolder = null,
  branches = [],
  onClose,
  onSuccess,
}) {
  const globalAdmin = isGlobalAdmin(user);
  const assignedBranchIds = getUserAssignedBranchIds(user);
  const activeBranches = (branches || []).filter((b) => (b.status || 'active').toLowerCase() !== 'inactive');
  const writableBranches = globalAdmin
    ? activeBranches
    : activeBranches.filter((b) => assignedBranchIds.has(Number(b.id)));

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [scopeChoice, setScopeChoice] = useState(globalAdmin ? 'company' : 'branch');
  const [selectedBranchId, setSelectedBranchId] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!isOpen) return;
    setName('');
    setDescription('');
    setError('');
    if (parentFolder) {
      setScopeChoice(parentFolder.branch_id === null ? 'company' : 'branch');
      setSelectedBranchId(parentFolder.branch_id !== null ? String(parentFolder.branch_id) : '');
    } else if (globalAdmin) {
      setScopeChoice('company');
      setSelectedBranchId(writableBranches[0] ? String(writableBranches[0].id) : '');
    } else {
      setScopeChoice('branch');
      const fallback = writableBranches[0]?.id ?? user?.branch_id ?? '';
      setSelectedBranchId(fallback ? String(fallback) : '');
    }
  }, [isOpen, parentFolder, globalAdmin]);

  if (!isOpen) return null;

  const handleSubmit = async (e) => {
    e.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setError('Folder name is required.');
      return;
    }
    if (trimmed.length > 120) {
      setError('Folder name cannot exceed 120 characters.');
      return;
    }

    setSubmitting(true);
    setError('');
    try {
      let branchIdArg;
      if (!parentFolder) {
        if (globalAdmin) {
          if (scopeChoice === 'branch') {
            if (!selectedBranchId) {
              setError('Please select a branch for a branch-specific folder.');
              setSubmitting(false);
              return;
            }
            branchIdArg = Number(selectedBranchId);
          } else {
            branchIdArg = null;
          }
        } else {
          const bid = selectedBranchId || user?.branch_id;
          if (!bid) {
            setError('Assigned branch could not be determined.');
            setSubmitting(false);
            return;
          }
          branchIdArg = Number(bid);
        }
      }

      const created = await api.createFolder({
        name: trimmed,
        description: description.trim() || null,
        parentFolderId: parentFolder ? parentFolder.id : null,
        branchId: branchIdArg,
      });
      onSuccess?.(created);
    } catch (err) {
      setError(err.message || 'Failed to create folder.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Create Folder">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
            {parentFolder ? `New Subfolder inside "${parentFolder.name}"` : 'Create New Folder'}
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <form onSubmit={handleSubmit} style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 14 }}>
          {parentFolder ? (
            <div style={{ padding: '8px 12px', borderRadius: 6, background: '#f8fafc', border: '1px solid #e2e8f0', fontSize: 12.5, color: '#334155' }}>
              Inherits parent scope: <strong>{parentFolder.branch_id === null ? 'Company-Wide' : (parentFolder.branch_name || `Branch #${parentFolder.branch_id}`)}</strong>
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <label style={{ fontSize: 12, fontWeight: 600, color: '#334155' }}>Folder Scope</label>
              {globalAdmin ? (
                <div style={{ display: 'flex', gap: 10 }}>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, cursor: 'pointer' }}>
                    <input type="radio" name="folderScope" checked={scopeChoice === 'company'} onChange={() => setScopeChoice('company')} />
                    Company-Wide (shared across branches)
                  </label>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, cursor: 'pointer' }}>
                    <input type="radio" name="folderScope" checked={scopeChoice === 'branch'} onChange={() => setScopeChoice('branch')} />
                    Branch-Specific
                  </label>
                </div>
              ) : (
                <div style={{ fontSize: 12.5, color: '#475569' }}>
                  Branch-Specific (within your assigned branch scope)
                </div>
              )}

              {(scopeChoice === 'branch' || !globalAdmin) && (
                <select
                  value={selectedBranchId}
                  onChange={(e) => setSelectedBranchId(e.target.value)}
                  disabled={submitting}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13, background: '#fff' }}
                >
                  {writableBranches.length === 0 && user?.branch_id && (
                    <option value={String(user.branch_id)}>{user.branch_name || `Branch #${user.branch_id}`}</option>
                  )}
                  {writableBranches.map((b) => (
                    <option key={b.id} value={b.id}>{b.name}</option>
                  ))}
                </select>
              )}
            </div>
          )}

          <div>
            <label htmlFor="create-folder-name" style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Folder Name <span style={{ color: '#ef233c' }}>*</span>
            </label>
            <input
              id="create-folder-name"
              type="text"
              required
              maxLength={120}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. FY 2026-27 Vendor Bills"
              style={{ width: '100%', padding: '8px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13 }}
              autoFocus
            />
          </div>

          <div>
            <label htmlFor="create-folder-desc" style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Description (Optional)
            </label>
            <textarea
              id="create-folder-desc"
              rows={2}
              maxLength={1000}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Optional description of what belongs in this folder"
              style={{ width: '100%', padding: '8px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13 }}
            />
          </div>

          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, paddingTop: 6 }}>
            <button type="button" className="btn btn-secondary" onClick={onClose} disabled={submitting}>Cancel</button>
            <button type="submit" className="btn btn-primary" disabled={submitting || !name.trim()}>
              {submitting ? 'Creating…' : 'Create Folder'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export function RenameFolderModal({
  isOpen,
  folder,
  onClose,
  onSuccess,
}) {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen && folder) {
      setName(folder.name || '');
      setDescription(folder.description || '');
      setError('');
    }
  }, [isOpen, folder]);

  if (!isOpen || !folder) return null;

  const handleSubmit = async (e) => {
    e.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setError('Folder name is required.');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      const updated = await api.updateFolder(folder.id, {
        name: trimmed,
        description: description.trim() || null,
      });
      onSuccess?.(updated);
    } catch (err) {
      setError(err.message || 'Failed to update folder.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Rename Folder">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>Rename Folder</h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <form onSubmit={handleSubmit} style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div>
            <label htmlFor="rename-folder-name" style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Folder Name <span style={{ color: '#ef233c' }}>*</span>
            </label>
            <input
              id="rename-folder-name"
              type="text"
              required
              maxLength={120}
              value={name}
              onChange={(e) => setName(e.target.value)}
              style={{ width: '100%', padding: '8px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13 }}
              autoFocus
            />
          </div>

          <div>
            <label htmlFor="rename-folder-desc" style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Description
            </label>
            <textarea
              id="rename-folder-desc"
              rows={2}
              maxLength={1000}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              style={{ width: '100%', padding: '8px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13 }}
            />
          </div>

          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
            <button type="button" className="btn btn-secondary" onClick={onClose} disabled={submitting}>Cancel</button>
            <button type="submit" className="btn btn-primary" disabled={submitting || !name.trim()}>
              {submitting ? 'Saving…' : 'Save Changes'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export function MoveFolderModal({
  isOpen,
  user,
  folder,
  onClose,
  onSuccess,
}) {
  const [selectedParent, setSelectedParent] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen && folder) {
      setSelectedParent(null);
      setError('');
    }
  }, [isOpen, folder]);

  if (!isOpen || !folder) return null;

  const isSameRoot = (folder.parent_folder_id === null || folder.parent_folder_id === undefined) && selectedParent === null;
  const rootLabel = folder.branch_id === null
    ? 'Root Level (Company-Wide)'
    : `Root Level (${folder.branch_name || `Branch #${folder.branch_id}`})`;

  const handleConfirmMove = async () => {
    setSubmitting(true);
    setError('');
    try {
      const updated = await api.moveFolder(folder.id, selectedParent ? selectedParent.id : null);
      onSuccess?.(updated);
    } catch (err) {
      setError(err.message || 'Failed to move folder.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Move Folder">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
            Move Folder &ldquo;{folder.name}&rdquo;
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ fontSize: 12.5, color: '#475569' }}>
            Select a valid destination parent within the same scope ({folder.branch_id === null ? 'Company-Wide' : folder.branch_name || `Branch #${folder.branch_id}`}). Moving into self or descendants is disabled.
          </div>

          <FolderPicker
            value={selectedParent ? selectedParent.id : null}
            onChange={(dest) => {
              setSelectedParent(dest);
              setError('');
            }}
            allowNullOption={true}
            nullLabel={rootLabel}
            nullDescription="Place at top level of this scope"
            excludeFolderId={folder.id}
            scopeFilter={folder.branch_id === null ? 'company' : 'branch'}
            evaluateFolder={(cand) => evaluateFolderMoveTarget(user, folder, cand)}
            ariaLabel="Move folder destination picker"
          />

          <div style={{ fontSize: 12, color: '#334155', background: '#f8fafc', padding: '7px 10px', borderRadius: 6, border: '1px solid #e2e8f0' }}>
            Selected destination: <strong>{selectedParent ? selectedParent.name : rootLabel}</strong>
          </div>

          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
            <button type="button" className="btn btn-secondary" onClick={onClose} disabled={submitting}>Cancel</button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleConfirmMove}
              disabled={submitting || isSameRoot}
            >
              {submitting ? 'Moving…' : 'Move Folder'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function CopyFolderModal({
  isOpen,
  user,
  folder,
  onClose,
  onSuccess,
}) {
  const [selectedParent, setSelectedParent] = useState(null);
  const [newName, setNewName] = useState('');
  const [includeDocuments, setIncludeDocuments] = useState(false);
  const [awaitingCrossBranchConfirm, setAwaitingCrossBranchConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen && folder) {
      setSelectedParent(null);
      setNewName(`${folder.name} (Copy)`);
      setIncludeDocuments(false);
      setAwaitingCrossBranchConfirm(false);
      setError('');
    }
  }, [isOpen, folder]);

  if (!isOpen || !folder) return null;

  const evalResult = evaluateFolderCopyTarget(user, folder, selectedParent, includeDocuments);
  const srcScopeText = folder.branch_id === null ? 'Company-Wide' : (folder.branch_name || `Branch #${folder.branch_id}`);
  const destScopeText = selectedParent
    ? (selectedParent.branch_id === null ? `Company-Wide (${selectedParent.name})` : `${selectedParent.name} · ${selectedParent.branch_name || `Branch #${selectedParent.branch_id}`}`)
    : `Root Level (${srcScopeText})`;

  const executeCopy = async (confirmCrossBranch = false) => {
    setSubmitting(true);
    setError('');
    try {
      const result = await api.copyFolder(folder.id, {
        targetParentFolderId: selectedParent ? selectedParent.id : null,
        newName: newName.trim() || null,
        includeDocuments,
        confirmCrossBranch: confirmCrossBranch === true,
      });
      onSuccess?.(result);
    } catch (err) {
      setError(err.message || 'Failed to copy folder.');
    } finally {
      setSubmitting(false);
    }
  };

  const handlePrimaryClick = () => {
    if (!evalResult.allowed) {
      setError(evalResult.reason || 'Copy is not permitted for the selected destination.');
      return;
    }
    if (evalResult.requiresConfirmation && !awaitingCrossBranchConfirm) {
      setAwaitingCrossBranchConfirm(true);
      return;
    }
    executeCopy(false);
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={{ ...MODAL_CARD, maxWidth: 560 }} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Copy Folder">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
            Copy Folder &ldquo;{folder.name}&rdquo;
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ fontSize: 12.5, color: '#475569' }}>
            Source: <strong>{folder.name}</strong> ({srcScopeText})
          </div>

          <div>
            <label htmlFor="copy-folder-name" style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Copied Folder Name
            </label>
            <input
              id="copy-folder-name"
              type="text"
              maxLength={120}
              value={newName}
              onChange={(e) => {
                setNewName(e.target.value);
                setAwaitingCrossBranchConfirm(false);
              }}
              style={{ width: '100%', padding: '7px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13 }}
            />
          </div>

          {/* Explicit include_documents toggle defaulting to false */}
          <label
            style={{
              display: 'flex',
              alignItems: 'flex-start',
              gap: 8,
              padding: '10px 12px',
              borderRadius: 8,
              border: '1px solid #e2e8f0',
              backgroundColor: '#f8fafc',
              cursor: 'pointer',
            }}
          >
            <input
              type="checkbox"
              checked={includeDocuments}
              onChange={(e) => {
                setIncludeDocuments(e.target.checked);
                setAwaitingCrossBranchConfirm(false);
                setError('');
              }}
              style={{ marginTop: 2 }}
            />
            <div style={{ fontSize: 12.5, color: '#1e293b' }}>
              <div style={{ fontWeight: 600 }}>Include documents (create logical copies)</div>
              <div style={{ fontSize: 11.5, color: '#64748b', marginTop: 2 }}>
                {includeDocuments
                  ? 'Creates new independent logical document copies sharing storage references (up to 200 active docs; Trash is skipped). Originals stay unchanged.'
                  : 'Structure-only copy: copies only the folder hierarchy. Zero documents are copied.'}
              </div>
            </div>
          </label>

          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Destination Parent Folder
            </div>
            <FolderPicker
              value={selectedParent ? selectedParent.id : null}
              onChange={(dest) => {
                setSelectedParent(dest);
                setAwaitingCrossBranchConfirm(false);
                setError('');
              }}
              allowNullOption={true}
              nullLabel={`Root Level (${srcScopeText})`}
              nullDescription="Create copy at root level of source scope"
              excludeFolderId={folder.id}
              evaluateFolder={(cand) => evaluateFolderCopyTarget(user, folder, cand, includeDocuments)}
              ariaLabel="Copy folder destination picker"
            />
          </div>

          <div style={{ fontSize: 12, color: '#334155', background: '#f8fafc', padding: '7px 10px', borderRadius: 6, border: '1px solid #e2e8f0' }}>
            Destination: <strong>{destScopeText}</strong>
          </div>

          {awaitingCrossBranchConfirm && (
            <div
              role="alert"
              style={{
                padding: '12px 14px',
                borderRadius: 8,
                backgroundColor: '#fffbeb',
                border: '1px solid #fde68a',
                fontSize: 12.5,
                color: '#92400e',
              }}
            >
              <div style={{ fontWeight: 700, marginBottom: 4 }}>Confirm Cross-Branch Document Reassignment</div>
              <div>
                Copied documents from <strong>{srcScopeText}</strong> will be assigned to{' '}
                <strong>{selectedParent?.branch_name || `Branch #${evalResult.destBranchId}`}</strong>. Original documents remain unchanged in their original branch.
              </div>
            </div>
          )}

          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => {
                if (awaitingCrossBranchConfirm) {
                  setAwaitingCrossBranchConfirm(false);
                } else {
                  onClose?.();
                }
              }}
              disabled={submitting}
            >
              {awaitingCrossBranchConfirm ? 'Back' : 'Cancel'}
            </button>

            {awaitingCrossBranchConfirm ? (
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => executeCopy(true)}
                disabled={submitting}
                style={{ backgroundColor: '#d97706', borderColor: '#b45309' }}
              >
                {submitting ? 'Copying…' : 'Confirm Cross-Branch Copy'}
              </button>
            ) : (
              <button
                type="button"
                className="btn btn-primary"
                onClick={handlePrimaryClick}
                disabled={submitting || !evalResult.allowed}
              >
                {submitting ? 'Copying…' : (includeDocuments ? 'Copy Folder & Documents' : 'Copy Folder Structure')}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

export function DeleteFolderModal({
  isOpen,
  folder,
  onClose,
  onSuccess,
}) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen) setError('');
  }, [isOpen, folder]);

  if (!isOpen || !folder) return null;

  const isNonEmpty = !isFolderVisiblyEmpty(folder);
  const docCount = Number(folder.visible_document_count || 0);
  const childCount = Number(folder.child_folder_count || 0);

  const handleDelete = async () => {
    if (isNonEmpty) return;
    setSubmitting(true);
    setError('');
    try {
      await api.deleteFolder(folder.id);
      onSuccess?.(folder);
    } catch (err) {
      setError(err.message || 'Folder cannot be deleted.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Delete Folder">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #fecaca', backgroundColor: '#fef2f2', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#991b1b' }}>
            {isNonEmpty ? `Cannot Delete Non-Empty Folder "${folder.name}"` : `Delete Empty Folder "${folder.name}"`}
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#991b1b', cursor: 'pointer' }}>&times;</button>
        </div>

        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
          {isNonEmpty ? (
            <div className="alert alert-error" style={{ fontSize: 13, padding: '10px 12px', margin: 0 }}>
              This folder is not empty ({docCount} file{docCount === 1 ? '' : 's'}, {childCount} subfolder{childCount === 1 ? '' : 's'}). Move or remove all contents before deleting.
            </div>
          ) : (
            <>
              <p style={{ margin: 0, fontSize: 13.5, color: '#334155', lineHeight: 1.5 }}>
                Only <strong>empty folders</strong> can be deleted. Deletion will fail if any subfolders, active documents, inaccessible documents, or trashed (non-purged) documents still reside inside this folder.
              </p>
              <p style={{ margin: 0, fontSize: 12.5, color: '#64748b' }}>
                This action never deletes or moves documents to Trash.
              </p>
            </>
          )}

          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
            <button type="button" className="btn btn-secondary" onClick={onClose} disabled={submitting}>Cancel</button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleDelete}
              disabled={submitting || isNonEmpty}
              style={{
                backgroundColor: isNonEmpty ? '#cbd5e1' : '#dc2626',
                borderColor: isNonEmpty ? '#cbd5e1' : '#b91c1c',
                cursor: isNonEmpty ? 'not-allowed' : 'pointer',
              }}
            >
              {submitting ? 'Deleting…' : 'Delete Empty Folder'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
