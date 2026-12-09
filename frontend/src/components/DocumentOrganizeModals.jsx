import React, { useState, useEffect } from 'react';
import { api } from '../api';
import FolderPicker from './FolderPicker';
import {
  canManageFolders,
  isGlobalAdmin,
  getUserAssignedBranchIds,
  isDocumentCopyReady,
  evaluateDocumentMoveTarget,
  evaluateDocumentCopyTarget,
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
  maxWidth: 540,
  boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.15)',
  border: '1px solid #e2e8f0',
  overflow: 'hidden',
};

/**
 * Shared compact inline folder creator embedded inside Move/Copy document modals.
 */
function InlineCreateFolderBox({
  user,
  branches = [],
  defaultBranchId = null,
  onCreated,
  onCancel,
}) {
  const globalAdmin = isGlobalAdmin(user);
  const assignedBranchIds = getUserAssignedBranchIds(user);
  const [branchList, setBranchList] = useState(branches);
  const [name, setName] = useState('');
  const [scopeChoice, setScopeChoice] = useState(globalAdmin && !defaultBranchId ? 'company' : (globalAdmin ? 'company' : 'branch'));
  const [selectedBranchId, setSelectedBranchId] = useState(defaultBranchId ? String(defaultBranchId) : '');
  const [creating, setCreating] = useState(false);
  const [err, setErr] = useState('');

  useEffect(() => {
    if (branches && branches.length > 0) {
      setBranchList(branches);
      return;
    }
    if (user?.role === 'GLOBAL_ADMIN' || user?.role === 'ADMIN') {
      api.listCompanyBranches()
        .then((data) => {
          const list = Array.isArray(data) ? data : (data?.items || []);
          setBranchList(list);
        })
        .catch(() => {});
    }
  }, [branches, user]);

  const activeBranches = (branchList || []).filter((b) => (b.status || 'active').toLowerCase() !== 'inactive');
  const writableBranches = globalAdmin
    ? activeBranches
    : activeBranches.filter((b) => assignedBranchIds.has(Number(b.id)));

  useEffect(() => {
    if (!selectedBranchId) {
      const preferred =
        writableBranches.find((b) => Number(b.id) === Number(defaultBranchId))?.id ??
        writableBranches[0]?.id ??
        user?.branch_id ??
        '';
      if (preferred) setSelectedBranchId(String(preferred));
    }
  }, [writableBranches, defaultBranchId, user, selectedBranchId]);

  const handleCreate = async (e) => {
    e.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setErr('Folder name is required.');
      return;
    }
    setCreating(true);
    setErr('');
    try {
      let branchIdArg = null;
      if (globalAdmin) {
        if (scopeChoice === 'branch') {
          if (!selectedBranchId) {
            setErr('Please select a branch.');
            setCreating(false);
            return;
          }
          branchIdArg = Number(selectedBranchId);
        }
      } else {
        const bid = selectedBranchId || user?.branch_id;
        if (!bid) {
          setErr('Assigned branch could not be determined.');
          setCreating(false);
          return;
        }
        branchIdArg = Number(bid);
      }

      const created = await api.createFolder({
        name: trimmed,
        parentFolderId: null,
        branchId: branchIdArg,
      });
      onCreated?.(created);
    } catch (errorObj) {
      setErr(errorObj.message || 'Failed to create folder.');
    } finally {
      setCreating(false);
    }
  };

  return (
    <form
      onSubmit={handleCreate}
      style={{
        padding: '10px 12px',
        borderRadius: 8,
        backgroundColor: '#f8fafc',
        border: '1px solid #cbd5e1',
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <span style={{ fontSize: 12, fontWeight: 700, color: '#0f172a' }}>New Folder</span>
        <button
          type="button"
          onClick={onCancel}
          disabled={creating}
          style={{ border: 'none', background: 'none', fontSize: 12, color: '#64748b', cursor: 'pointer' }}
        >
          Cancel
        </button>
      </div>

      <input
        type="text"
        value={name}
        onChange={(e) => setName(e.target.value)}
        placeholder="Enter new folder name…"
        maxLength={120}
        disabled={creating}
        autoFocus
        style={{
          width: '100%',
          padding: '6px 9px',
          borderRadius: 6,
          border: '1px solid #cbd5e1',
          fontSize: 12.5,
          backgroundColor: '#ffffff',
        }}
      />

      {globalAdmin ? (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', fontSize: 12 }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5, cursor: 'pointer' }}>
            <input
              type="radio"
              name="inlineFolderScope"
              checked={scopeChoice === 'company'}
              onChange={() => setScopeChoice('company')}
              disabled={creating}
            />
            Company-Wide
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5, cursor: 'pointer' }}>
            <input
              type="radio"
              name="inlineFolderScope"
              checked={scopeChoice === 'branch'}
              onChange={() => setScopeChoice('branch')}
              disabled={creating}
            />
            Branch-Specific
          </label>
          {scopeChoice === 'branch' && writableBranches.length > 0 && (
            <select
              value={selectedBranchId}
              onChange={(e) => setSelectedBranchId(e.target.value)}
              disabled={creating}
              style={{
                padding: '3px 7px',
                borderRadius: 5,
                border: '1px solid #cbd5e1',
                fontSize: 11.5,
                backgroundColor: '#ffffff',
              }}
            >
              {writableBranches.map((b) => (
                <option key={b.id} value={b.id}>{b.name}</option>
              ))}
            </select>
          )}
        </div>
      ) : writableBranches.length > 1 ? (
        <select
          value={selectedBranchId}
          onChange={(e) => setSelectedBranchId(e.target.value)}
          disabled={creating}
          style={{
            padding: '4px 8px',
            borderRadius: 5,
            border: '1px solid #cbd5e1',
            fontSize: 12,
            backgroundColor: '#ffffff',
          }}
        >
          {writableBranches.map((b) => (
            <option key={b.id} value={b.id}>{b.name}</option>
          ))}
        </select>
      ) : null}

      {err && (
        <div style={{ fontSize: 11.5, color: '#dc2626', fontWeight: 600 }}>{err}</div>
      )}

      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
        <button
          type="submit"
          className="btn btn-primary btn-sm"
          disabled={creating}
          style={{ fontSize: 11.5, padding: '4px 10px' }}
        >
          {creating ? 'Creating…' : 'Create & Select'}
        </button>
      </div>
    </form>
  );
}

/**
 * Move Document / Bulk Move Documents Modal.
 * Preserves document.branch_id (moving never reassigns branch).
 */
export function MoveDocumentsModal({
  isOpen,
  user,
  hasPermission,
  docs = [], // Array of Document objects (1 or more)
  folderLookup = {},
  branches = [],
  onClose,
  onSuccess,
  onFolderCreated,
}) {
  const docList = Array.isArray(docs) ? docs.filter(Boolean) : [docs].filter(Boolean);
  const [targetFolder, setTargetFolder] = useState(null);
  const [showNewFolder, setShowNewFolder] = useState(false);
  const [pickerRefreshKey, setPickerRefreshKey] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen) {
      setTargetFolder(null);
      setShowNewFolder(false);
      setError('');
    }
  }, [isOpen, docList.length]);

  if (!isOpen || docList.length === 0) return null;

  const isSingle = docList.length === 1;
  const singleDoc = docList[0];
  const allowCreateFolder = canManageFolders(user, hasPermission);
  const unfiledEval = evaluateDocumentMoveTarget(user, docList, null, folderLookup);
  const targetEval = evaluateDocumentMoveTarget(user, docList, targetFolder, folderLookup);

  const handleConfirmMove = async () => {
    if (!targetEval.allowed) {
      setError(targetEval.reason || 'Invalid destination folder.');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      const targetId = targetFolder ? targetFolder.id : null;
      if (isSingle) {
        const updated = await api.moveDocument(singleDoc.id, targetId);
        onSuccess?.({ movedCount: 1, documents: [updated], targetFolderId: targetId });
      } else {
        const res = await api.bulkMoveDocuments(docList.map((d) => d.id), targetId);
        onSuccess?.({
          movedCount: res?.moved_count ?? docList.length,
          documents: res?.documents ?? [],
          targetFolderId: targetId,
        });
      }
    } catch (err) {
      setError(err.message || 'Failed to move document(s).');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Move Documents">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
            {isSingle ? `Move "${singleDoc.original_filename}"` : `Move ${docList.length} Documents`}
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
            <div style={{ fontSize: 12.5, color: '#475569' }}>
              {isSingle ? (
                <>
                  Current location:{' '}
                  <strong>{singleDoc.folder_name || (singleDoc.folder_id ? `Folder #${singleDoc.folder_id}` : 'Unfiled')}</strong>
                  {' · '}Branch: <strong>{singleDoc.branch_name || `Branch #${singleDoc.branch_id}`}</strong>
                </>
              ) : (
                <>Moving {docList.length} selected documents. Moving preserves each document&apos;s branch.</>
              )}
            </div>
            {allowCreateFolder && !showNewFolder && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => setShowNewFolder(true)}
                disabled={submitting}
                style={{ fontSize: 11.5, padding: '3px 9px', flexShrink: 0 }}
              >
                + New Folder
              </button>
            )}
          </div>

          {showNewFolder && (
            <InlineCreateFolderBox
              user={user}
              branches={branches}
              defaultBranchId={singleDoc?.branch_id}
              onCancel={() => setShowNewFolder(false)}
              onCreated={(created) => {
                setShowNewFolder(false);
                setPickerRefreshKey((k) => k + 1);
                setTargetFolder(created);
                setError('');
                onFolderCreated?.(created);
              }}
            />
          )}

          <FolderPicker
            value={targetFolder ? targetFolder.id : null}
            refreshKey={pickerRefreshKey}
            onChange={(dest) => {
              setTargetFolder(dest);
              setError('');
            }}
            allowNullOption={unfiledEval.allowed}
            nullLabel="Unfiled (No Folder)"
            nullDescription="Move out of folders into logical Unfiled view"
            evaluateFolder={(cand) => evaluateDocumentMoveTarget(user, docList, cand, folderLookup)}
            ariaLabel="Move documents destination picker"
          />

          <div style={{ fontSize: 12, color: '#334155', background: '#f8fafc', padding: '7px 10px', borderRadius: 6, border: '1px solid #e2e8f0' }}>
            Destination: <strong>{targetFolder ? targetFolder.name : (unfiledEval.allowed ? 'Unfiled (No Folder)' : 'Select a folder above')}</strong>
          </div>

          {!targetEval.allowed && targetEval.reason && (
            <div className="alert alert-error" style={{ fontSize: 12, padding: '8px 12px', margin: 0 }}>{targetEval.reason}</div>
          )}
          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
            <button type="button" className="btn btn-secondary" onClick={onClose} disabled={submitting}>Cancel</button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleConfirmMove}
              disabled={submitting || !targetEval.allowed}
            >
              {submitting ? 'Moving…' : (isSingle ? 'Move Document' : `Move ${docList.length} Documents`)}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * Copy Document Modal (Logical copy sharing storage reference).
 * Requires explicit confirm_cross_branch confirmation when GLOBAL_ADMIN copies across branches.
 */
export function CopyDocumentModal({
  isOpen,
  user,
  hasPermission,
  doc,
  sourceFolder = null,
  branches = [],
  onClose,
  onSuccess,
  onFolderCreated,
}) {
  const [targetFolder, setTargetFolder] = useState(null);
  const [showNewFolder, setShowNewFolder] = useState(false);
  const [pickerRefreshKey, setPickerRefreshKey] = useState(0);
  const [newFilename, setNewFilename] = useState('');
  const [awaitingCrossBranchConfirm, setAwaitingCrossBranchConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen && doc) {
      setTargetFolder(null);
      setShowNewFolder(false);
      setNewFilename(doc.original_filename || '');
      setAwaitingCrossBranchConfirm(false);
      setError('');
    }
  }, [isOpen, doc]);

  if (!isOpen || !doc) return null;

  const allowCreateFolder = canManageFolders(user, hasPermission);
  const copyReady = isDocumentCopyReady(doc);

  const evalResult = !copyReady
    ? {
        allowed: false,
        requiresCrossBranchConfirm: false,
        reason: `Copy is unavailable until OCR processing completes (current status: ${doc.ocr_status || 'UPLOADED'}).`,
      }
    : evaluateDocumentCopyTarget(user, doc, targetFolder, sourceFolder);
  const sourceBranchLabel = doc.branch_name || `Branch #${doc.branch_id}`;
  const destBranchLabel = targetFolder
    ? (targetFolder.branch_id === null ? `${sourceBranchLabel} (preserved in Company-Wide folder)` : (targetFolder.branch_name || `Branch #${targetFolder.branch_id}`))
    : `${sourceBranchLabel} (Unfiled)`;

  const executeCopy = async (confirmCrossBranch = false) => {
    setSubmitting(true);
    setError('');
    try {
      const trimmed = newFilename.trim();
      const copied = await api.copyDocument(doc.id, {
        targetFolderId: targetFolder ? targetFolder.id : null,
        confirmCrossBranch: confirmCrossBranch === true,
        newFilename: trimmed && trimmed !== doc.original_filename ? trimmed : null,
      });
      onSuccess?.(copied);
    } catch (err) {
      setError(err.message || 'Failed to copy document.');
    } finally {
      setSubmitting(false);
    }
  };

  const handlePrimaryClick = () => {
    if (!evalResult.allowed) {
      setError(evalResult.reason || 'Copy is not permitted.');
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
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Copy Document">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
            Create Logical Copy
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ fontSize: 12.5, color: '#475569', background: '#f8fafc', padding: '9px 12px', borderRadius: 6, border: '1px solid #e2e8f0' }}>
            <div>
              Source document: <strong>{doc.original_filename}</strong> ({sourceBranchLabel})
            </div>
            <div style={{ fontSize: 11.5, color: '#64748b', marginTop: 3 }}>
              Creates a new logical document with independent extraction and review status while the original stays unchanged. Physical storage is shared (no file duplication).
            </div>
          </div>

          <div>
            <label htmlFor="copy-doc-filename" style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#334155', marginBottom: 4 }}>
              Copy Filename (Optional)
            </label>
            <input
              id="copy-doc-filename"
              type="text"
              maxLength={512}
              value={newFilename}
              onChange={(e) => {
                setNewFilename(e.target.value);
                setAwaitingCrossBranchConfirm(false);
              }}
              style={{ width: '100%', padding: '7px 10px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 13 }}
            />
          </div>

          <div>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 4 }}>
              <span style={{ fontSize: 12, fontWeight: 600, color: '#334155' }}>
                Destination Folder
              </span>
              {allowCreateFolder && !showNewFolder && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => setShowNewFolder(true)}
                  disabled={submitting}
                  style={{ fontSize: 11.5, padding: '2px 8px' }}
                >
                  + New Folder
                </button>
              )}
            </div>
            {showNewFolder && (
              <div style={{ marginBottom: 8 }}>
                <InlineCreateFolderBox
                  user={user}
                  branches={branches}
                  defaultBranchId={doc?.branch_id}
                  onCancel={() => setShowNewFolder(false)}
                  onCreated={(created) => {
                    setShowNewFolder(false);
                    setPickerRefreshKey((k) => k + 1);
                    setTargetFolder(created);
                    setAwaitingCrossBranchConfirm(false);
                    setError('');
                    onFolderCreated?.(created);
                  }}
                />
              </div>
            )}
            <FolderPicker
              value={targetFolder ? targetFolder.id : null}
              refreshKey={pickerRefreshKey}
              onChange={(dest) => {
                setTargetFolder(dest);
                setAwaitingCrossBranchConfirm(false);
                setError('');
              }}
              allowNullOption={true}
              nullLabel="Unfiled (No Folder)"
              nullDescription={`Place in Unfiled (${sourceBranchLabel})`}
              evaluateFolder={(cand) => evaluateDocumentCopyTarget(user, doc, cand, sourceFolder)}
              ariaLabel="Copy document destination picker"
            />
          </div>

          <div style={{ fontSize: 12, color: '#334155', background: '#f8fafc', padding: '7px 10px', borderRadius: 6, border: '1px solid #e2e8f0' }}>
            Destination: <strong>{targetFolder ? targetFolder.name : 'Unfiled'}</strong> &middot; Target branch: <strong>{destBranchLabel}</strong>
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
              <div style={{ fontWeight: 700, marginBottom: 4 }}>Confirm Cross-Branch Copy</div>
              <div>
                The copied document will belong to <strong>{targetFolder?.branch_name || `Branch #${evalResult.destBranchId}`}</strong>. The original document remains unchanged in <strong>{sourceBranchLabel}</strong>.
              </div>
            </div>
          )}

          {!evalResult.allowed && evalResult.reason && (
            <div className="alert alert-error" style={{ fontSize: 12, padding: '8px 12px', margin: 0 }}>{evalResult.reason}</div>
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
                {submitting ? 'Copying…' : 'Create Copy'}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * Move Invoice / Bulk Move Invoices Modal (Generated Invoices Repository).
 * Moves Outbound Sales Invoices cleanly or delegates Standardised Copies via backend sync.
 */
export function MoveInvoicesModal({
  isOpen,
  user,
  hasPermission,
  invoices = [],
  branches = [],
  onClose,
  onSuccess,
  onFolderCreated,
}) {
  const invList = Array.isArray(invoices) ? invoices.filter(Boolean) : [invoices].filter(Boolean);
  const [targetFolder, setTargetFolder] = useState(null);
  const [showNewFolder, setShowNewFolder] = useState(false);
  const [pickerRefreshKey, setPickerRefreshKey] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (isOpen) {
      setTargetFolder(null);
      setShowNewFolder(false);
      setError('');
    }
  }, [isOpen, invList.length]);

  if (!isOpen || invList.length === 0) return null;

  const isSingle = invList.length === 1;
  const singleInv = invList[0];
  const allowCreateFolder = canManageFolders(user, hasPermission);
  const globalAdmin = isGlobalAdmin(user);

  const evaluateInvoiceTarget = (cand) => {
    if (!cand) {
      if (!globalAdmin && invList.some((inv) => inv.folder_id && cand === null)) {
        // Branch Admins can unfile from branch folders if permitted
        return { allowed: true };
      }
      return { allowed: true };
    }
    if (cand.branch_id === null || cand.branch_id === undefined) {
      if (!globalAdmin) {
        return { allowed: false, reason: 'Only Company Administrators can place items into Company-Wide folders.' };
      }
      return { allowed: true };
    }
    const mismatch = invList.some((inv) => Number(inv.branch_id) !== Number(cand.branch_id));
    if (mismatch) {
      return { allowed: false, reason: 'Destination folder belongs to a different branch than the selected invoice(s).' };
    }
    if (!globalAdmin && !getUserAssignedBranchIds(user).has(Number(cand.branch_id))) {
      return { allowed: false, reason: 'You do not have write access to this branch folder.' };
    }
    return { allowed: true };
  };

  const targetEval = evaluateInvoiceTarget(targetFolder);

  const handleConfirmMove = async () => {
    if (!targetEval.allowed) {
      setError(targetEval.reason || 'Invalid destination folder.');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      const targetId = targetFolder ? targetFolder.id : null;
      await api.moveInvoices(invList.map((i) => i.id), targetId);
      onSuccess?.({
        movedCount: invList.length,
        targetFolderId: targetId,
        targetFolder,
      });
    } catch (err) {
      setError(err.message || 'Failed to move invoice(s).');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={MODAL_BACKDROP} onClick={() => !submitting && onClose?.()}>
      <div style={MODAL_CARD} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Move Invoices">
        <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#0f172a' }}>
            {isSingle ? `Move "${singleInv.invoice_number || `Invoice #${singleInv.id}`}"` : `Move ${invList.length} Invoices`}
          </h3>
          <button type="button" onClick={onClose} disabled={submitting} style={{ border: 'none', background: 'none', fontSize: 20, color: '#64748b', cursor: 'pointer' }}>&times;</button>
        </div>

        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
            <div style={{ fontSize: 12.5, color: '#475569' }}>
              {isSingle ? (
                <>
                  Current location:{' '}
                  <strong>{singleInv.folder_name || (singleInv.folder_id ? `Folder #${singleInv.folder_id}` : 'Unfiled')}</strong>
                  {' · '}Branch: <strong>{singleInv.branch_name || `Branch #${singleInv.branch_id}`}</strong>
                </>
              ) : (
                <>Moving {invList.length} selected invoices.</>
              )}
            </div>
            {allowCreateFolder && !showNewFolder && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => setShowNewFolder(true)}
                disabled={submitting}
                style={{ fontSize: 11.5, padding: '3px 9px', flexShrink: 0 }}
              >
                + New Folder
              </button>
            )}
          </div>

          {showNewFolder && (
            <InlineCreateFolderBox
              user={user}
              branches={branches}
              defaultBranchId={singleInv?.branch_id}
              onCancel={() => setShowNewFolder(false)}
              onCreated={(created) => {
                setShowNewFolder(false);
                setPickerRefreshKey((k) => k + 1);
                setTargetFolder(created);
                setError('');
                onFolderCreated?.(created);
              }}
            />
          )}

          <FolderPicker
            value={targetFolder ? targetFolder.id : null}
            refreshKey={pickerRefreshKey}
            onChange={(dest) => {
              setTargetFolder(dest);
              setError('');
            }}
            allowNullOption={true}
            nullLabel="Unfiled (No Folder)"
            nullDescription="Move out of folders into Unfiled invoices"
            evaluateFolder={evaluateInvoiceTarget}
            ariaLabel="Move invoices destination picker"
          />

          <div style={{ fontSize: 12, color: '#334155', background: '#f8fafc', padding: '7px 10px', borderRadius: 6, border: '1px solid #e2e8f0' }}>
            Destination: <strong>{targetFolder ? targetFolder.name : 'Unfiled (No Folder)'}</strong>
          </div>

          {!targetEval.allowed && targetEval.reason && (
            <div className="alert alert-error" style={{ fontSize: 12, padding: '8px 12px', margin: 0 }}>{targetEval.reason}</div>
          )}
          {error && <div className="alert alert-error" style={{ fontSize: 12.5, padding: '8px 12px', margin: 0 }}>{error}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
            <button type="button" className="btn btn-secondary" onClick={onClose} disabled={submitting}>Cancel</button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleConfirmMove}
              disabled={submitting || !targetEval.allowed}
            >
              {submitting ? 'Moving…' : isSingle ? 'Move Invoice' : `Move ${invList.length} Invoices`}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
