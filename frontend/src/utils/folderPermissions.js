/**
 * Role & policy helpers for Track 2 Phase 2C Frontend Folder Management.
 *
 * Mirrors the approved backend authorization matrix for UI gating and
 * explicit cross-branch confirmation prompts. Backend remains authoritative.
 */

/**
 * Derive assigned branch IDs for a tenant user.
 * Combines explicit branch-scoped RoleAssignments, assigned_branch_ids, and primary branch_id.
 */
export function getUserAssignedBranchIds(user) {
  const ids = new Set();
  if (!user) return ids;
  if (user.branch_id !== null && user.branch_id !== undefined) {
    ids.add(Number(user.branch_id));
  }
  if (Array.isArray(user.assigned_branch_ids)) {
    user.assigned_branch_ids.forEach((id) => {
      if (id !== null && id !== undefined) ids.add(Number(id));
    });
  }
  if (Array.isArray(user.assignments)) {
    user.assignments.forEach((a) => {
      if (a && a.scope_type === 'branch' && a.scope_id !== null && a.scope_id !== undefined) {
        ids.add(Number(a.scope_id));
      }
    });
  }
  return ids;
}

export function isMasterAdmin(user) {
  return user?.role === 'MASTER_ADMIN';
}

export function isGlobalAdmin(user) {
  return user?.role === 'GLOBAL_ADMIN';
}

export function isBranchAdmin(user) {
  return user?.role === 'ADMIN';
}

function hasPerm(user, hasPermission, perm) {
  if (!user || isMasterAdmin(user)) return false;
  if (typeof hasPermission === 'function') {
    return hasPermission(perm);
  }
  if (user.role === 'GLOBAL_ADMIN' || user.role === 'ADMIN') return true;
  return Array.isArray(user.permissions) && user.permissions.includes(perm);
}

export function canViewFolders(user, hasPermission) {
  if (!user || isMasterAdmin(user)) return false;
  return hasPerm(user, hasPermission, 'folder.view');
}

export function canManageFolders(user, hasPermission) {
  if (!user || isMasterAdmin(user)) return false;
  if (!isGlobalAdmin(user) && !isBranchAdmin(user)) return false;
  return hasPerm(user, hasPermission, 'folder.manage');
}

export function canMoveDocuments(user, hasPermission) {
  if (!user || isMasterAdmin(user)) return false;
  if (!isGlobalAdmin(user) && !isBranchAdmin(user)) return false;
  return hasPerm(user, hasPermission, 'document.move_folder');
}

export function canCopyDocuments(user, hasPermission) {
  if (!user || isMasterAdmin(user)) return false;
  if (!isGlobalAdmin(user) && !isBranchAdmin(user)) return false;
  return hasPerm(user, hasPermission, 'document.copy');
}

export function canManageSpecificFolder(user, hasPermission, folder) {
  if (!folder || !canManageFolders(user, hasPermission)) return false;
  if (isGlobalAdmin(user)) return true;
  if (isBranchAdmin(user)) {
    if (folder.branch_id === null || folder.branch_id === undefined) return false;
    return getUserAssignedBranchIds(user).has(Number(folder.branch_id));
  }
  return false;
}

export function canCopySpecificFolder(user, hasPermission, folder) {
  // Branch Admins can only copy branch folders inside their assigned branches (same-branch only)
  // Global Admins can copy any readable company-wide or branch folder
  return canManageSpecificFolder(user, hasPermission, folder);
}

export function canUploadDocuments(user, hasPermission) {
  if (!user || isMasterAdmin(user)) return false;
  return hasPerm(user, hasPermission, 'document.upload');
}

/**
 * Matches backend FolderService.assert_folder_for_upload:
 * Folder must be company-wide (branch_id === null) or match user.branch_id.
 */
export function isUploadableFolder(user, folder) {
  if (!user || isMasterAdmin(user)) return false;
  if (!folder) return true; // Unfiled is always valid
  if (folder.branch_id === null || folder.branch_id === undefined) return true;
  if (user.branch_id === null || user.branch_id === undefined) return false;
  return Number(folder.branch_id) === Number(user.branch_id);
}

/**
 * Phase 2D-C Item E / 2E-4: Logical copying requires completed OCR processing.
 */
export function isDocumentCopyReady(doc) {
  return Boolean(doc && doc.ocr_status === 'COMPLETED');
}

/**
 * Evaluate if a user can copy a document at all (even before picking destination).
 * Fails closed for Branch Administrators when doc lives in a folder whose scope is unknown
 * or Company-Wide.
 */
export function canInitiateDocumentCopy(user, hasPermission, doc, currentFolder = null) {
  if (!doc || doc.deleted_at || !canCopyDocuments(user, hasPermission)) return false;
  if (isGlobalAdmin(user)) return true;
  if (isBranchAdmin(user)) {
    const assigned = getUserAssignedBranchIds(user);
    if (!assigned.has(Number(doc.branch_id))) return false;
    if (doc.folder_id !== null && doc.folder_id !== undefined) {
      if (!currentFolder || Number(currentFolder.id) !== Number(doc.folder_id)) {
        return false;
      }
      if (currentFolder.branch_id === null || currentFolder.branch_id === undefined) {
        return false;
      }
    }
    return true;
  }
  return false;
}

/**
 * Evaluate if a user can move a document at all (even before picking destination).
 * Fails closed for Branch Administrators when doc lives in a folder whose scope is unknown
 * or Company-Wide.
 */
export function canInitiateDocumentMove(user, hasPermission, doc, currentFolder = null) {
  if (!doc || doc.deleted_at || !canMoveDocuments(user, hasPermission)) return false;
  if (isGlobalAdmin(user)) return true;
  if (isBranchAdmin(user)) {
    const assigned = getUserAssignedBranchIds(user);
    if (!assigned.has(Number(doc.branch_id))) return false;
    if (doc.folder_id !== null && doc.folder_id !== undefined) {
      if (!currentFolder || Number(currentFolder.id) !== Number(doc.folder_id)) {
        return false;
      }
      if (currentFolder.branch_id === null || currentFolder.branch_id === undefined) {
        return false;
      }
    }
    return true;
  }
  return false;
}

/**
 * Evaluate destination eligibility & cross-branch confirmation rules for copying a document.
 */
export function evaluateDocumentCopyTarget(user, doc, targetFolder, sourceFolder = null) {
  if (!user || !doc || doc.deleted_at || isMasterAdmin(user) || (!isGlobalAdmin(user) && !isBranchAdmin(user))) {
    return { allowed: false, crossBranch: false, requiresConfirmation: false, destBranchId: doc?.branch_id ?? null, reason: 'You do not have permission to copy documents.' };
  }

  if (isBranchAdmin(user)) {
    if (sourceFolder && (sourceFolder.branch_id === null || sourceFolder.branch_id === undefined)) {
      return {
        allowed: false,
        crossBranch: false,
        requiresConfirmation: false,
        destBranchId: doc.branch_id,
        reason: 'Branch Administrators cannot copy documents from company-wide folders.',
      };
    }
    const assigned = getUserAssignedBranchIds(user);
    if (!assigned.has(Number(doc.branch_id))) {
      return {
        allowed: false,
        crossBranch: false,
        requiresConfirmation: false,
        destBranchId: doc.branch_id,
        reason: 'Source document belongs to an unassigned branch.',
      };
    }
    if (targetFolder) {
      if (targetFolder.branch_id === null || targetFolder.branch_id === undefined) {
        return {
          allowed: false,
          crossBranch: false,
          requiresConfirmation: false,
          destBranchId: doc.branch_id,
          reason: 'Branch Administrators cannot copy documents into company-wide folders.',
        };
      }
      if (Number(targetFolder.branch_id) !== Number(doc.branch_id)) {
        return {
          allowed: false,
          crossBranch: true,
          requiresConfirmation: false,
          destBranchId: targetFolder.branch_id,
          reason: 'Branch Administrators cannot copy documents across branches.',
        };
      }
    }
    return {
      allowed: true,
      crossBranch: false,
      requiresConfirmation: false,
      destBranchId: doc.branch_id,
      reason: null,
    };
  }

  // GLOBAL_ADMIN
  const targetHasBranch = Boolean(targetFolder && targetFolder.branch_id !== null && targetFolder.branch_id !== undefined);
  const destBranchId = targetHasBranch ? targetFolder.branch_id : doc.branch_id;
  const crossBranch = targetHasBranch && Number(destBranchId) !== Number(doc.branch_id);

  return {
    allowed: true,
    crossBranch,
    requiresConfirmation: crossBranch,
    destBranchId,
    reason: null,
  };
}

/**
 * Evaluate destination eligibility & cross-branch confirmation rules for copying a folder.
 */
export function evaluateFolderCopyTarget(user, srcFolder, destParentFolder, includeDocuments = false) {
  if (!user || !srcFolder || isMasterAdmin(user) || (!isGlobalAdmin(user) && !isBranchAdmin(user))) {
    return { allowed: false, crossBranchReassigned: false, requiresConfirmation: false, destBranchId: srcFolder?.branch_id ?? null, reason: 'You do not have permission to copy folders.' };
  }

  const destBranchId = destParentFolder ? destParentFolder.branch_id : srcFolder.branch_id;
  const srcHasBranch = srcFolder.branch_id !== null && srcFolder.branch_id !== undefined;
  const destHasBranch = destBranchId !== null && destBranchId !== undefined;

  if (isBranchAdmin(user)) {
    if (!srcHasBranch) {
      return {
        allowed: false,
        crossBranchReassigned: false,
        requiresConfirmation: false,
        destBranchId,
        reason: 'Only Company Administrators can copy company-wide folders.',
      };
    }
    const assigned = getUserAssignedBranchIds(user);
    if (!assigned.has(Number(srcFolder.branch_id))) {
      return {
        allowed: false,
        crossBranchReassigned: false,
        requiresConfirmation: false,
        destBranchId,
        reason: 'You can only copy folders within your assigned branches.',
      };
    }
    if (!destHasBranch) {
      return {
        allowed: false,
        crossBranchReassigned: false,
        requiresConfirmation: false,
        destBranchId,
        reason: 'Branch Administrators cannot copy into company-wide folders.',
      };
    }
    if (Number(destBranchId) !== Number(srcFolder.branch_id)) {
      return {
        allowed: false,
        crossBranchReassigned: false,
        requiresConfirmation: false,
        destBranchId,
        reason: 'Branch Administrators cannot copy folders across branches.',
      };
    }
    return {
      allowed: true,
      crossBranchReassigned: false,
      requiresConfirmation: false,
      destBranchId,
      reason: null,
    };
  }

  // GLOBAL_ADMIN
  const branchesDiffer = destHasBranch && (!srcHasBranch || Number(srcFolder.branch_id) !== Number(destBranchId));
  const requiresConfirmation = Boolean(includeDocuments && branchesDiffer);

  return {
    allowed: true,
    crossBranchReassigned: requiresConfirmation,
    requiresConfirmation,
    destBranchId,
    reason: null,
  };
}

/**
 * Evaluate destination eligibility for moving one or more documents.
 * Move never reassigns document.branch_id.
 */
export function evaluateDocumentMoveTarget(user, docs, targetFolder, folderLookup = {}) {
  const docList = Array.isArray(docs) ? docs : [docs].filter(Boolean);
  if (!user || docList.length === 0 || isMasterAdmin(user) || (!isGlobalAdmin(user) && !isBranchAdmin(user))) {
    return { allowed: false, reason: 'You do not have permission to move documents.' };
  }

  if (isBranchAdmin(user)) {
    const assigned = getUserAssignedBranchIds(user);
    for (const d of docList) {
      if (!assigned.has(Number(d.branch_id))) {
        return { allowed: false, reason: 'Cannot move documents outside your assigned branch scope.' };
      }
      if (d.folder_id !== null && d.folder_id !== undefined) {
        const curFld = folderLookup[d.folder_id];
        if (!curFld || curFld.branch_id === null || curFld.branch_id === undefined) {
          return { allowed: false, reason: 'Branch Administrators cannot move documents from company-wide or unverified folders.' };
        }
      }
    }
    if (targetFolder) {
      if (targetFolder.branch_id === null || targetFolder.branch_id === undefined) {
        return { allowed: false, reason: 'Branch Administrators cannot move documents into company-wide folders.' };
      }
      if (!assigned.has(Number(targetFolder.branch_id))) {
        return { allowed: false, reason: 'Target folder is outside your assigned branch scope.' };
      }
    }
  }

  if (targetFolder && targetFolder.branch_id !== null && targetFolder.branch_id !== undefined) {
    const mismatch = docList.some((d) => Number(d.branch_id) !== Number(targetFolder.branch_id));
    if (mismatch) {
      return {
        allowed: false,
        reason: `Document branch must match destination folder branch (${targetFolder.branch_name || `Branch #${targetFolder.branch_id}`}). Moving never changes document branch.`,
      };
    }
  }

  return { allowed: true, reason: null };
}

/**
 * Evaluate destination eligibility for moving a folder to targetParentFolder (null = root).
 */
export function evaluateFolderMoveTarget(user, srcFolder, targetParentFolder, forbiddenIds = new Set()) {
  if (!user || !srcFolder || isMasterAdmin(user) || (!isGlobalAdmin(user) && !isBranchAdmin(user))) {
    return { allowed: false, reason: 'Permission denied.' };
  }
  if (targetParentFolder) {
    if (Number(targetParentFolder.id) === Number(srcFolder.id) || forbiddenIds.has(Number(targetParentFolder.id))) {
      return { allowed: false, reason: 'Cannot move a folder into itself or its descendants.' };
    }
    if ((targetParentFolder.branch_id ?? null) !== (srcFolder.branch_id ?? null)) {
      return { allowed: false, reason: 'Folder scope / branch must match the destination parent folder.' };
    }
  }
  if (isBranchAdmin(user)) {
    const assigned = getUserAssignedBranchIds(user);
    if (srcFolder.branch_id === null || srcFolder.branch_id === undefined || !assigned.has(Number(srcFolder.branch_id))) {
      return { allowed: false, reason: 'Branch Administrators can only manage assigned branch folders.' };
    }
    if (targetParentFolder && !assigned.has(Number(targetParentFolder.branch_id))) {
      return { allowed: false, reason: 'Destination parent is outside your assigned branches.' };
    }
  }
  return { allowed: true, reason: null };
}

/**
 * Determine whether a folder appears empty in the UI based on visible document
 * and child folder counts (and any loaded child nodes).
 */
export function isFolderVisiblyEmpty(folder, childList = null) {
  if (!folder) return false;
  const docCount = Number(folder.visible_document_count || 0);
  const childCount = Number(folder.child_folder_count || 0);
  const loadedKids = Array.isArray(childList) ? childList.length : 0;
  return docCount === 0 && childCount === 0 && loadedKids === 0;
}
