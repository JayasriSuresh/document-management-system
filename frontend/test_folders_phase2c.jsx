import React from 'react';
import { renderToString } from 'react-dom/server';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import assert from 'assert';

// Polyfill minimal browser globals for Node test execution
if (typeof globalThis.localStorage === 'undefined') {
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
  };
}
if (typeof globalThis.window === 'undefined') {
  globalThis.window = {
    location: {
      href: 'http://localhost:5173/documents',
      origin: 'http://localhost:5173',
    },
    localStorage: globalThis.localStorage,
    URL: {
      createObjectURL: () => 'blob:phase2c-test',
      revokeObjectURL: () => {},
    },
  };
}
if (typeof globalThis.document === 'undefined') {
  globalThis.document = {
    createElement: () => ({
      href: '',
      download: '',
      click: () => {},
      remove: () => {},
    }),
    body: {
      appendChild: () => {},
    },
  };
}

import { AuthContext, fetchHydratedUser } from './src/context/AuthContext.jsx';
import { api, setAuthToken, ApiError } from './src/api.js';
import {
  getUserAssignedBranchIds,
  isMasterAdmin,
  isGlobalAdmin,
  isBranchAdmin,
  canViewFolders,
  canManageFolders,
  canMoveDocuments,
  canCopyDocuments,
  canManageSpecificFolder,
  canCopySpecificFolder,
  canUploadDocuments,
  isUploadableFolder,
  canInitiateDocumentMove,
  canInitiateDocumentCopy,
  evaluateDocumentCopyTarget,
  evaluateFolderCopyTarget,
  evaluateDocumentMoveTarget,
  evaluateFolderMoveTarget,
} from './src/utils/folderPermissions.js';
import FolderSidebar from './src/components/FolderSidebar.jsx';
import FolderPicker from './src/components/FolderPicker.jsx';
import {
  CreateFolderModal,
  RenameFolderModal,
  MoveFolderModal,
  CopyFolderModal,
  DeleteFolderModal,
} from './src/components/FolderManagementModals.jsx';
import {
  MoveDocumentsModal,
  CopyDocumentModal,
  MoveInvoicesModal,
} from './src/components/DocumentOrganizeModals.jsx';
import QuickFolderUploadModal from './src/components/QuickFolderUploadModal.jsx';
import DocumentsPage from './src/pages/DocumentsPage.jsx';
import InvoicesPage from './src/pages/InvoicesPage.jsx';
import UploadPage from './src/pages/UploadPage.jsx';
import DocumentViewPage from './src/pages/DocumentViewPage.jsx';

function buildHasPermission(user) {
  return (permission) => {
    if (!user) return false;
    if (user.role === 'GLOBAL_ADMIN') return true;
    if (user.role === 'ADMIN' && !permission.startsWith('company:')) return true;
    return Array.isArray(user.permissions) && user.permissions.includes(permission);
  };
}

function TestAuthProvider({ user, children }) {
  const hasPermission = buildHasPermission(user);
  return (
    <AuthContext.Provider value={{ user, loading: false, hasPermission, logout: () => {} }}>
      {children}
    </AuthContext.Provider>
  );
}

console.log('=========================================================================');
console.log('PHASE 2C FRONTEND FOLDER MANAGEMENT VERIFICATION SUITE');
console.log('=========================================================================\n');

let passedTests = 0;
let totalTests = 0;
const asyncQueue = [];

function testSync(name, fn) {
  totalTests++;
  try {
    fn();
    console.log(`  PASS: ${name}`);
    passedTests++;
  } catch (err) {
    console.error(`  FAIL: ${name}`);
    console.error(err);
  }
}

function testAsync(name, fn) {
  totalTests++;
  asyncQueue.push({ name, fn });
}

// ── Test Fixtures ────────────────────────────────────────────────────────────
const masterAdmin = { id: 1, role: 'MASTER_ADMIN', company_id: null, branch_id: null, permissions: [] };
const globalAdmin = { id: 2, role: 'GLOBAL_ADMIN', company_id: 1, branch_id: null, permissions: [] };
const adminSingleB1 = {
  id: 3,
  role: 'ADMIN',
  company_id: 1,
  branch_id: 10,
  assigned_branches: [{ id: 10, name: 'HQ Branch' }],
  permissions: [],
};
const adminMultiB1B2 = {
  id: 4,
  role: 'ADMIN',
  company_id: 1,
  branch_id: 10,
  assignments: [
    { scope_type: 'branch', scope_id: 10 },
    { scope_type: 'branch', scope_id: 20 },
  ],
  permissions: [],
};
const staffB1 = {
  id: 5,
  role: 'STAFF',
  company_id: 1,
  branch_id: 10,
  permissions: ['folder.view', 'document.view', 'document.upload'],
};
const uploaderB1 = {
  id: 6,
  role: 'UPLOADER',
  company_id: 1,
  branch_id: 10,
  permissions: ['folder.view', 'document.upload'],
};

const cwFolder = {
  id: 100,
  name: 'Company Policies',
  branch_id: null,
  branch_name: null,
  parent_folder_id: null,
  child_folder_count: 1,
  visible_document_count: 4,
};
const cwFolderDest = {
  id: 101,
  name: 'Company Archive',
  branch_id: null,
  branch_name: null,
  parent_folder_id: null,
  child_folder_count: 0,
  visible_document_count: 2,
};
const b1Folder = {
  id: 200,
  name: 'HQ Invoices',
  branch_id: 10,
  branch_name: 'HQ Branch',
  parent_folder_id: null,
  child_folder_count: 2,
  visible_document_count: 11,
};
const b1Folder2 = {
  id: 201,
  name: 'HQ 2026',
  branch_id: 10,
  branch_name: 'HQ Branch',
  parent_folder_id: 200,
  child_folder_count: 0,
  visible_document_count: 5,
};
const b2Folder = {
  id: 300,
  name: 'West Invoices',
  branch_id: 20,
  branch_name: 'West Branch',
  parent_folder_id: null,
  child_folder_count: 0,
  visible_document_count: 7,
};
const b3FolderUnassigned = {
  id: 400,
  name: 'South Branch Docs',
  branch_id: 30,
  branch_name: 'South Branch',
  parent_folder_id: null,
  child_folder_count: 0,
  visible_document_count: 3,
};

const b1Doc = { id: 901, original_filename: 'hq_bill.pdf', branch_id: 10, branch_name: 'HQ Branch', folder_id: 200, folder_name: 'HQ Invoices' };
const cwPlacedB1Doc = { id: 902, original_filename: 'shared_hq.pdf', branch_id: 10, branch_name: 'HQ Branch', folder_id: 100, folder_name: 'Company Policies' };
const b2Doc = { id: 903, original_filename: 'west_bill.pdf', branch_id: 20, branch_name: 'West Branch', folder_id: 300, folder_name: 'West Invoices' };

// ── 1. Role & Folder Permission Helper Suite ─────────────────────────────────
console.log('1. Testing role capabilities & authorization matrix helpers...');

testSync('Role identity & tenant visibility gates across all 5 roles', () => {
  assert.strictEqual(isMasterAdmin(masterAdmin), true);
  assert.strictEqual(canViewFolders(masterAdmin, buildHasPermission(masterAdmin)), false);
  assert.strictEqual(canManageFolders(masterAdmin, buildHasPermission(masterAdmin)), false);
  assert.strictEqual(canMoveDocuments(masterAdmin, buildHasPermission(masterAdmin)), false);
  assert.strictEqual(canCopyDocuments(masterAdmin, buildHasPermission(masterAdmin)), false);

  assert.strictEqual(isGlobalAdmin(globalAdmin), true);
  assert.strictEqual(canViewFolders(globalAdmin, buildHasPermission(globalAdmin)), true);
  assert.strictEqual(canManageFolders(globalAdmin, buildHasPermission(globalAdmin)), true);
  assert.strictEqual(canMoveDocuments(globalAdmin, buildHasPermission(globalAdmin)), true);
  assert.strictEqual(canCopyDocuments(globalAdmin, buildHasPermission(globalAdmin)), true);

  assert.strictEqual(isBranchAdmin(adminMultiB1B2), true);
  assert.deepStrictEqual([...getUserAssignedBranchIds(adminMultiB1B2)].sort(), [10, 20]);
  assert.strictEqual(canViewFolders(adminMultiB1B2, buildHasPermission(adminMultiB1B2)), true);
  assert.strictEqual(canManageFolders(adminMultiB1B2, buildHasPermission(adminMultiB1B2)), true);
  assert.strictEqual(canMoveDocuments(adminMultiB1B2, buildHasPermission(adminMultiB1B2)), true);
  assert.strictEqual(canCopyDocuments(adminMultiB1B2, buildHasPermission(adminMultiB1B2)), true);

  for (const user of [staffB1, uploaderB1]) {
    const hp = buildHasPermission(user);
    assert.strictEqual(canViewFolders(user, hp), true);
    assert.strictEqual(canUploadDocuments(user, hp), true);
    assert.strictEqual(canManageFolders(user, hp), false);
    assert.strictEqual(canMoveDocuments(user, hp), false);
    assert.strictEqual(canCopyDocuments(user, hp), false);
    assert.strictEqual(canManageSpecificFolder(user, hp, b1Folder), false);
    assert.strictEqual(canCopySpecificFolder(user, hp, b1Folder), false);
    assert.strictEqual(canInitiateDocumentCopy(user, hp, b1Doc, b1Folder), false);
  }
});

testSync('Specific folder management & copy permissions (CW vs Branch)', () => {
  const gaHp = buildHasPermission(globalAdmin);
  assert.strictEqual(canManageSpecificFolder(globalAdmin, gaHp, cwFolder), true);
  assert.strictEqual(canManageSpecificFolder(globalAdmin, gaHp, b1Folder), true);
  assert.strictEqual(canCopySpecificFolder(globalAdmin, gaHp, cwFolder), true);
  assert.strictEqual(canCopySpecificFolder(globalAdmin, gaHp, b2Folder), true);

  const adminHp = buildHasPermission(adminMultiB1B2);
  assert.strictEqual(canManageSpecificFolder(adminMultiB1B2, adminHp, cwFolder), false);
  assert.strictEqual(canCopySpecificFolder(adminMultiB1B2, adminHp, cwFolder), false);
  assert.strictEqual(canManageSpecificFolder(adminMultiB1B2, adminHp, b1Folder), true);
  assert.strictEqual(canCopySpecificFolder(adminMultiB1B2, adminHp, b1Folder), true);
  assert.strictEqual(canManageSpecificFolder(adminMultiB1B2, adminHp, b2Folder), true);
  assert.strictEqual(canManageSpecificFolder(adminMultiB1B2, adminHp, b3FolderUnassigned), false);
});

testSync('Document Copy Authorization Matrix: GLOBAL_ADMIN (all scenarios + confirm_cross_branch)', () => {
  // B1 -> B1 same branch: allowed, no cross-branch confirmation
  const b1ToB1 = evaluateDocumentCopyTarget(globalAdmin, b1Doc, b1Folder2);
  assert.strictEqual(b1ToB1.allowed, true);
  assert.strictEqual(b1ToB1.crossBranch, false);
  assert.strictEqual(b1ToB1.requiresConfirmation, false);
  assert.strictEqual(b1ToB1.destBranchId, 10);

  // B1 -> Unfiled: preserves branch B1, no confirmation
  const b1ToUnfiled = evaluateDocumentCopyTarget(globalAdmin, b1Doc, null);
  assert.strictEqual(b1ToUnfiled.allowed, true);
  assert.strictEqual(b1ToUnfiled.crossBranch, false);
  assert.strictEqual(b1ToUnfiled.requiresConfirmation, false);

  // B1 -> B2: cross-branch allowed WITH explicit confirmation
  const b1ToB2 = evaluateDocumentCopyTarget(globalAdmin, b1Doc, b2Folder);
  assert.strictEqual(b1ToB2.allowed, true);
  assert.strictEqual(b1ToB2.crossBranch, true);
  assert.strictEqual(b1ToB2.requiresConfirmation, true);
  assert.strictEqual(b1ToB2.destBranchId, 20);

  // B1 -> Company-Wide: preserves B1, allowed without cross-branch confirmation
  const b1ToCw = evaluateDocumentCopyTarget(globalAdmin, b1Doc, cwFolder);
  assert.strictEqual(b1ToCw.allowed, true);
  assert.strictEqual(b1ToCw.crossBranch, false);
  assert.strictEqual(b1ToCw.requiresConfirmation, false);

  // Doc in CW (branch B1) -> CW: preserves B1, allowed without confirmation
  const cwDocToCw = evaluateDocumentCopyTarget(globalAdmin, cwPlacedB1Doc, cwFolderDest, cwFolder);
  assert.strictEqual(cwDocToCw.allowed, true);
  assert.strictEqual(cwDocToCw.crossBranch, false);
  assert.strictEqual(cwDocToCw.requiresConfirmation, false);

  // Doc in CW (branch B1) -> B2: cross-branch reassignment requires confirmation
  const cwDocToB2 = evaluateDocumentCopyTarget(globalAdmin, cwPlacedB1Doc, b2Folder, cwFolder);
  assert.strictEqual(cwDocToB2.allowed, true);
  assert.strictEqual(cwDocToB2.crossBranch, true);
  assert.strictEqual(cwDocToB2.requiresConfirmation, true);
  assert.strictEqual(cwDocToB2.destBranchId, 20);
});

testSync('Document Copy Authorization Matrix: ADMIN blocked from cross-branch & CW destinations even with multi-branch', () => {
  // B1 -> B1 same branch: allowed
  const b1ToB1 = evaluateDocumentCopyTarget(adminMultiB1B2, b1Doc, b1Folder2);
  assert.strictEqual(b1ToB1.allowed, true);
  assert.strictEqual(b1ToB1.crossBranch, false);

  // B1 -> Unfiled (from B1 folder): allowed
  const b1ToUnfiled = evaluateDocumentCopyTarget(adminMultiB1B2, b1Doc, null, b1Folder);
  assert.strictEqual(b1ToUnfiled.allowed, true);

  // B1 -> B2 MUST be denied even though adminMultiB1B2 is assigned to BOTH 10 and 20
  const b1ToB2 = evaluateDocumentCopyTarget(adminMultiB1B2, b1Doc, b2Folder);
  assert.strictEqual(b1ToB2.allowed, false);
  assert.strictEqual(b1ToB2.crossBranch, true);

  // B1 -> Company-Wide MUST be denied for ADMIN
  const b1ToCw = evaluateDocumentCopyTarget(adminMultiB1B2, b1Doc, cwFolder);
  assert.strictEqual(b1ToCw.allowed, false);

  // Cannot initiate copy/move of doc inside Company-Wide or unverified (null currentFolder) folder as ADMIN
  assert.strictEqual(canInitiateDocumentCopy(adminMultiB1B2, buildHasPermission(adminMultiB1B2), cwPlacedB1Doc, cwFolder), false);
  assert.strictEqual(canInitiateDocumentCopy(adminMultiB1B2, buildHasPermission(adminMultiB1B2), b1Doc, null), false);
  assert.strictEqual(canInitiateDocumentCopy(adminMultiB1B2, buildHasPermission(adminMultiB1B2), b1Doc, b1Folder), true);
  assert.strictEqual(canInitiateDocumentCopy(globalAdmin, buildHasPermission(globalAdmin), cwPlacedB1Doc, cwFolder), true);
  assert.strictEqual(canInitiateDocumentCopy(globalAdmin, buildHasPermission(globalAdmin), b1Doc, null), true);

  assert.strictEqual(canInitiateDocumentMove(adminMultiB1B2, buildHasPermission(adminMultiB1B2), cwPlacedB1Doc, cwFolder), false);
  assert.strictEqual(canInitiateDocumentMove(adminMultiB1B2, buildHasPermission(adminMultiB1B2), b1Doc, null), false);
  assert.strictEqual(canInitiateDocumentMove(adminMultiB1B2, buildHasPermission(adminMultiB1B2), { ...b1Doc, folder_id: null }, null), true);
  assert.strictEqual(canInitiateDocumentMove(adminMultiB1B2, buildHasPermission(adminMultiB1B2), b1Doc, b1Folder), true);
  assert.strictEqual(canInitiateDocumentMove(globalAdmin, buildHasPermission(globalAdmin), cwPlacedB1Doc, null), true);
});

testSync('Folder Copy Authorization Matrix: GLOBAL_ADMIN & ADMIN across include_documents true/false', () => {
  // GLOBAL_ADMIN B1 -> B2 structure only (include_documents = false): allowed WITHOUT confirmation
  const gaB1B2Struct = evaluateFolderCopyTarget(globalAdmin, b1Folder, b2Folder, false);
  assert.strictEqual(gaB1B2Struct.allowed, true);
  assert.strictEqual(gaB1B2Struct.crossBranchReassigned, false);
  assert.strictEqual(gaB1B2Struct.requiresConfirmation, false);

  // GLOBAL_ADMIN B1 -> B2 with documents (include_documents = true): requires explicit confirmation
  const gaB1B2Docs = evaluateFolderCopyTarget(globalAdmin, b1Folder, b2Folder, true);
  assert.strictEqual(gaB1B2Docs.allowed, true);
  assert.strictEqual(gaB1B2Docs.crossBranchReassigned, true);
  assert.strictEqual(gaB1B2Docs.requiresConfirmation, true);

  // GLOBAL_ADMIN CW -> B2 with documents: requires explicit confirmation
  const gaCwB2Docs = evaluateFolderCopyTarget(globalAdmin, cwFolder, b2Folder, true);
  assert.strictEqual(gaCwB2Docs.allowed, true);
  assert.strictEqual(gaCwB2Docs.crossBranchReassigned, true);
  assert.strictEqual(gaCwB2Docs.requiresConfirmation, true);

  // GLOBAL_ADMIN CW -> CW with documents: allowed WITHOUT cross-branch confirmation (preserves branch_ids)
  const gaCwCwDocs = evaluateFolderCopyTarget(globalAdmin, cwFolder, cwFolderDest, true);
  assert.strictEqual(gaCwCwDocs.allowed, true);
  assert.strictEqual(gaCwCwDocs.crossBranchReassigned, false);
  assert.strictEqual(gaCwCwDocs.requiresConfirmation, false);

  // ADMIN multi-branch: B1 -> B1 allowed (both includeDocuments false and true)
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, b1Folder, b1Folder2, false).allowed, true);
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, b1Folder, b1Folder2, true).allowed, true);
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, b1Folder, null, true).allowed, true);

  // ADMIN multi-branch: B1 -> B2 DENIED for both include_documents=false and include_documents=true
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, b1Folder, b2Folder, false).allowed, false);
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, b1Folder, b2Folder, true).allowed, false);

  // ADMIN: CW -> B1 and B1 -> CW and CW -> CW ALL DENIED
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, cwFolder, b1Folder, false).allowed, false);
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, b1Folder, cwFolder, false).allowed, false);
  assert.strictEqual(evaluateFolderCopyTarget(adminMultiB1B2, cwFolder, cwFolderDest, false).allowed, false);
});

testSync('Document Move, Folder Move & Upload Folder Eligibility Rules', () => {
  // Document move never crosses branches (branch -> same branch or CW ok; B1 -> B2 blocked even for GLOBAL_ADMIN)
  assert.strictEqual(evaluateDocumentMoveTarget(globalAdmin, [b1Doc], b1Folder2).allowed, true);
  assert.strictEqual(evaluateDocumentMoveTarget(globalAdmin, [b1Doc], cwFolder).allowed, true);
  assert.strictEqual(evaluateDocumentMoveTarget(globalAdmin, [b1Doc], b2Folder).allowed, false);
  assert.strictEqual(evaluateDocumentMoveTarget(globalAdmin, [b1Doc, b2Doc], cwFolder).allowed, true);
  assert.strictEqual(evaluateDocumentMoveTarget(globalAdmin, [b1Doc, b2Doc], b1Folder).allowed, false);

  // ADMIN cannot move into Company-Wide folders and fails closed when source folder scope is unknown
  assert.strictEqual(evaluateDocumentMoveTarget(adminSingleB1, [b1Doc], cwFolder, { 200: b1Folder }).allowed, false);
  assert.strictEqual(evaluateDocumentMoveTarget(adminSingleB1, [b1Doc], b1Folder2, {}).allowed, false);
  assert.strictEqual(evaluateDocumentMoveTarget(adminSingleB1, [b1Doc], b1Folder2, { 200: cwFolder }).allowed, false);
  assert.strictEqual(evaluateDocumentMoveTarget(adminSingleB1, [b1Doc], b1Folder2, { 200: b1Folder }).allowed, true);

  // Folder move forbids self/descendants & cross-scope
  assert.strictEqual(evaluateFolderMoveTarget(globalAdmin, b1Folder, b1Folder).allowed, false);
  assert.strictEqual(evaluateFolderMoveTarget(globalAdmin, b1Folder, b1Folder2, new Set([200, 201])).allowed, false);
  assert.strictEqual(evaluateFolderMoveTarget(globalAdmin, b1Folder, cwFolder).allowed, false);
  assert.strictEqual(evaluateFolderMoveTarget(globalAdmin, cwFolder, cwFolderDest).allowed, true);

  // Upload eligibility: CW (branch_id null) or matching user.branch_id
  assert.strictEqual(isUploadableFolder(staffB1, null), true);
  assert.strictEqual(isUploadableFolder(staffB1, cwFolder), true);
  assert.strictEqual(isUploadableFolder(staffB1, b1Folder), true);
  assert.strictEqual(isUploadableFolder(staffB1, b2Folder), false);
  assert.strictEqual(isUploadableFolder(globalAdmin, cwFolder), true);
  assert.strictEqual(isUploadableFolder(globalAdmin, b2Folder), false);
  assert.strictEqual(isUploadableFolder({ ...globalAdmin, branch_id: 20 }, b2Folder), true);
});

// ── 2. API Client Contract Tests (Mocked fetch) ──────────────────────────────
console.log('\n2. Verifying frontend api.js Phase 2C endpoint contracts...');

function withMockFetch(handler) {
  const originalFetch = globalThis.fetch;
  const calls = [];
  setAuthToken('phase2c-test-token');
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, options });
    return handler(url, options, calls);
  };
  return {
    calls,
    restore: () => {
      globalThis.fetch = originalFetch;
    },
  };
}

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json', 'x-request-id': 'req-phase2c' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
    blob: async () => new Blob([JSON.stringify(body)], { type: 'text/csv' }),
  };
}

testAsync('Folder CRUD, Move, Copy & Unfiled Summary API payloads', async () => {
  const mock = withMockFetch(async () => jsonResponse({ id: 200, name: 'Test' }));
  try {
    await api.listFolders({ rootOnly: true, scope: 'branch', branchId: 10, includeCounts: true });
    await api.getUnfiledSummary(10);
    await api.getFolderDetail(200);
    await api.createFolder({ name: 'Tax Docs', description: 'FY26', parentFolderId: 200, branchId: 10 });
    await api.updateFolder(200, { name: 'Tax Archive', description: '' });
    await api.moveFolder(201, null);
    await api.copyFolder(200, {
      targetParentFolderId: 300,
      newName: 'HQ Copy',
      includeDocuments: true,
      confirmCrossBranch: true,
    });
    await api.deleteFolder(201);

    const rel = (url) => {
      const u = new URL(url);
      return `${u.pathname}${u.search}`;
    };

    assert.strictEqual(rel(mock.calls[0].url), '/api/folders?root_only=true&branch_id=10&scope=branch');
    assert.strictEqual(rel(mock.calls[1].url), '/api/folders/unfiled-summary?branch_id=10');
    assert.strictEqual(mock.calls[2].url, '/api/folders/200');
    assert.strictEqual(mock.calls[3].url, '/api/folders');
    assert.strictEqual(mock.calls[3].options.method, 'POST');
    assert.deepStrictEqual(JSON.parse(mock.calls[3].options.body), {
      name: 'Tax Docs',
      description: 'FY26',
      parent_folder_id: 200,
      branch_id: 10,
    });
    assert.strictEqual(mock.calls[4].url, '/api/folders/200');
    assert.strictEqual(mock.calls[4].options.method, 'PATCH');
    assert.strictEqual(mock.calls[5].url, '/api/folders/201/move');
    assert.deepStrictEqual(JSON.parse(mock.calls[5].options.body), { target_parent_folder_id: null });
    assert.strictEqual(mock.calls[6].url, '/api/folders/200/copy');
    assert.deepStrictEqual(JSON.parse(mock.calls[6].options.body), {
      target_parent_folder_id: 300,
      new_name: 'HQ Copy',
      include_documents: true,
      confirm_cross_branch: true,
    });
    assert.strictEqual(mock.calls[7].url, '/api/folders/201');
    assert.strictEqual(mock.calls[7].options.method, 'DELETE');
  } finally {
    mock.restore();
  }
});

testAsync('Document Move, Bulk Move, Copy, Filter, CSV & Upload folder_id contracts', async () => {
  const mock = withMockFetch(async () => jsonResponse({ items: [], total: 0 }));
  try {
    await api.listDocuments({ page: 1, limit: 20, folderId: 200 });
    await api.listDocuments({ page: 1, limit: 20, unfiledOnly: true, includeDeleted: true });
    await api.searchDocuments({ q: 'invoice', folderId: 200 });
    await api.searchDocuments({ q: 'tax', unfiledOnly: true });
    await api.moveDocument(901, 201);
    await api.bulkMoveDocuments([901, 902], null);
    await api.copyDocument(901, { targetFolderId: 300, confirmCrossBranch: true, newFilename: 'hq_copy.pdf' });

    const fakeFile = new Blob(['%PDF-1.4'], { type: 'application/pdf' });
    await api.uploadDocument(fakeFile, false, 'utility_bill', 2, 200);
    await api.uploadDocuments([fakeFile], true, null, 1, null);
    await api.downloadDashboardCsv('documents', { folder_id: 200 });

    assert.ok(mock.calls[0].url.includes('folder_id=200'));
    assert.ok(mock.calls[1].url.includes('unfiled_only=true') && mock.calls[1].url.includes('include_deleted=true'));
    assert.ok(mock.calls[2].url.includes('folder_id=200'));
    assert.ok(mock.calls[3].url.includes('unfiled_only=true'));
    assert.strictEqual(mock.calls[4].url, '/api/documents/901/move');
    assert.deepStrictEqual(JSON.parse(mock.calls[4].options.body), { target_folder_id: 201 });
    assert.strictEqual(mock.calls[5].url, '/api/documents/bulk-move');
    assert.deepStrictEqual(JSON.parse(mock.calls[5].options.body), { document_ids: [901, 902], target_folder_id: null });
    assert.strictEqual(mock.calls[6].url, '/api/documents/901/copy');
    assert.deepStrictEqual(JSON.parse(mock.calls[6].options.body), {
      target_folder_id: 300,
      confirm_cross_branch: true,
      new_filename: 'hq_copy.pdf',
    });

    const singleFd = mock.calls[7].options.body;
    assert.strictEqual(mock.calls[7].url, '/api/documents');
    assert.strictEqual(singleFd.get('folder_id'), '200');
    assert.strictEqual(singleFd.get('document_type_id'), '2');

    const batchFd = mock.calls[8].options.body;
    assert.strictEqual(mock.calls[8].url, '/api/documents/batch?allow_duplicate=true');
    assert.strictEqual(batchFd.get('folder_id'), null);
    assert.strictEqual(batchFd.get('document_type_id'), '1');

    assert.ok(mock.calls[9].url.includes('/api/dashboard/export/csv'));
    assert.ok(mock.calls[9].url.includes('folder_id=200'));
    await api.downloadDashboardCsv('documents', { unfiled_only: true });
    assert.ok(mock.calls[10].url.includes('/api/dashboard/export/csv'));
    assert.ok(mock.calls[10].url.includes('unfiled_only=true'));
  } finally {
    mock.restore();
  }
});

testAsync('Backend 403 / 409 error detail surfaces cleanly via ApiError', async () => {
  const mock = withMockFetch(async () =>
    jsonResponse({ detail: 'Folder is not empty (contains trashed documents)' }, 409)
  );
  try {
    let caught = null;
    try {
      await api.deleteFolder(200);
    } catch (err) {
      caught = err;
    }
    assert.ok(caught instanceof ApiError);
    assert.strictEqual(caught.status, 409);
    assert.strictEqual(caught.message, 'Folder is not empty (contains trashed documents)');
  } finally {
    mock.restore();
  }
});

testAsync('AuthContext fetchHydratedUser never stalls or rejects when /api/auth/me fails', async () => {
  const errRes = await fetchHydratedUser(async () => {
    throw new ApiError('Service Unavailable', 503);
  }, adminSingleB1);
  assert.strictEqual(errRes.hydratedFromMe, false);
  assert.strictEqual(errRes.user, adminSingleB1);

  const okRes = await fetchHydratedUser(async () => adminMultiB1B2, adminSingleB1);
  assert.strictEqual(okRes.hydratedFromMe, true);
  assert.strictEqual(okRes.user, adminMultiB1B2);
});

// ── 3. SSR Component & Role-Based UI Matrix Tests ────────────────────────────
console.log('\n3. Rendering Phase 2C components & pages across roles...');

testSync('FolderSidebar shows All Documents, Unfiled count, badges, and role-accurate actions', () => {
  const roots = [cwFolder, b1Folder, b2Folder];

  // GLOBAL_ADMIN with Company Policies selected sees Rename/Move/Copy/Delete + + Subfolder
  const gaCwSelectedHtml = renderToString(
    <FolderSidebar
      user={globalAdmin}
      hasPermission={buildHasPermission(globalAdmin)}
      folderMode="folder"
      selectedFolderId={100}
      rootFolders={roots}
      childrenByParent={{ 200: [b1Folder2] }}
      expandedIds={new Set([200])}
      unfiledCount={9}
    />
  );
  assert.ok(gaCwSelectedHtml.includes('All Documents'));
  assert.ok(gaCwSelectedHtml.includes('Unfiled'));
  assert.ok(gaCwSelectedHtml.includes('>9<'));
  assert.ok(gaCwSelectedHtml.includes('Company-Wide'));
  assert.ok(gaCwSelectedHtml.includes('New Folder'));
  assert.ok(gaCwSelectedHtml.includes('title="Rename folder"'));
  assert.ok(gaCwSelectedHtml.includes('title="Copy folder"'));
  assert.ok(gaCwSelectedHtml.includes('title="Cannot delete non-empty folder"'));
  assert.ok(gaCwSelectedHtml.includes('HQ 2026'));

  // Empty folder shows Delete empty folder enabled
  const emptyB1Folder = { ...b1Folder, id: 299, name: 'Empty Folder', child_folder_count: 0, visible_document_count: 0 };
  const gaEmptySelectedHtml = renderToString(
    <FolderSidebar
      user={globalAdmin}
      hasPermission={buildHasPermission(globalAdmin)}
      folderMode="folder"
      selectedFolderId={299}
      rootFolders={[emptyB1Folder]}
      unfiledCount={0}
    />
  );
  assert.ok(gaEmptySelectedHtml.includes('title="Delete empty folder"'));

  // Multi-branch ADMIN selecting Company Policies has ZERO Rename/Move/Copy/Delete buttons
  const adminCwSelectedHtml = renderToString(
    <FolderSidebar
      user={adminMultiB1B2}
      hasPermission={buildHasPermission(adminMultiB1B2)}
      folderMode="folder"
      selectedFolderId={100}
      rootFolders={roots}
      unfiledCount={3}
    />
  );
  assert.ok(adminCwSelectedHtml.includes('New Folder'));
  assert.ok(adminCwSelectedHtml.includes('Company Policies'));
  assert.ok(!adminCwSelectedHtml.includes('title="Rename folder"'));
  assert.ok(!adminCwSelectedHtml.includes('title="Copy folder"'));
  assert.ok(!adminCwSelectedHtml.includes('title="Delete empty folder"'));

  // Multi-branch ADMIN selecting assigned-branch HQ Invoices HAS Rename/Move/Copy/Delete buttons
  const adminBranchSelectedHtml = renderToString(
    <FolderSidebar
      user={adminMultiB1B2}
      hasPermission={buildHasPermission(adminMultiB1B2)}
      folderMode="folder"
      selectedFolderId={200}
      rootFolders={roots}
      unfiledCount={3}
    />
  );
  assert.ok(adminBranchSelectedHtml.includes('title="Rename folder"'));
  assert.ok(adminBranchSelectedHtml.includes('title="Copy folder"'));
  assert.ok(adminBranchSelectedHtml.includes('title="Cannot delete non-empty folder"'));

  // STAFF & UPLOADER see NO folder management or copy actions even when folder selected
  for (const user of [staffB1, uploaderB1]) {
    const html = renderToString(
      <FolderSidebar
        user={user}
        hasPermission={buildHasPermission(user)}
        folderMode="folder"
        selectedFolderId={200}
        rootFolders={[cwFolder, b1Folder]}
        unfiledCount={2}
      />
    );
    assert.ok(html.includes('All Documents'));
    assert.ok(html.includes('Unfiled'));
    assert.ok(!html.includes('New Folder'));
    assert.ok(!html.includes('title="Rename folder"'));
    assert.ok(!html.includes('title="Copy folder"'));
    assert.ok(!html.includes('title="Delete empty folder"'));
  }

  // Trash countMode uses deleted counts rather than active folder.visible_document_count
  const trashSidebarHtml = renderToString(
    <FolderSidebar
      user={globalAdmin}
      hasPermission={buildHasPermission(globalAdmin)}
      folderMode="all"
      rootFolders={[cwFolder, b1Folder]}
      countMode="trash"
      trashCountsByFolder={{ __complete: true, 200: 2 }}
      unfiledCount={1}
    />
  );
  assert.ok(trashSidebarHtml.includes('Folders · Trash'));
  assert.ok(trashSidebarHtml.includes('>1<'));
  assert.ok(trashSidebarHtml.includes('>2<'));
  assert.ok(!trashSidebarHtml.includes('>11<'));
  assert.ok(!trashSidebarHtml.includes('>4<'));

  // Large Trash (> 100 docs, __complete: false) shows ellipsis for unqueried/inaccessible folders and never leaks active counts
  const partialTrashHtml = renderToString(
    <FolderSidebar
      user={globalAdmin}
      hasPermission={buildHasPermission(globalAdmin)}
      folderMode="all"
      rootFolders={[cwFolder, b1Folder]}
      countMode="trash"
      trashCountsByFolder={{ __complete: false, 200: 0 }}
      unfiledCount={null}
    />
  );
  assert.ok(partialTrashHtml.includes('>0<'));
  assert.ok(partialTrashHtml.includes('>…<'));
  assert.ok(!partialTrashHtml.includes('>11<'));
  assert.ok(!partialTrashHtml.includes('>4<'));
});

testSync('Folder Management Modals render approved UX copy & defaults', () => {
  // CreateFolderModal: GLOBAL_ADMIN sees Company-Wide & Branch scope; ADMIN sees Branch-only
  const gaCreateHtml = renderToString(
    <CreateFolderModal
      isOpen={true}
      user={globalAdmin}
      branches={[{ id: 10, name: 'HQ Branch', status: 'active' }]}
      onClose={() => {}}
    />
  );
  assert.ok(gaCreateHtml.includes('Company-Wide (shared across branches)'));
  assert.ok(gaCreateHtml.includes('Branch-Specific'));

  const adminCreateHtml = renderToString(
    <CreateFolderModal
      isOpen={true}
      user={adminSingleB1}
      branches={[{ id: 10, name: 'HQ Branch', status: 'active' }]}
      onClose={() => {}}
    />
  );
  assert.ok(!adminCreateHtml.includes('Company-Wide (shared across branches)'));
  assert.ok(adminCreateHtml.includes('HQ Branch'));

  // RenameFolderModal, MoveFolderModal, CopyFolderModal, DeleteFolderModal
  const renameHtml = renderToString(<RenameFolderModal isOpen={true} folder={b1Folder} onClose={() => {}} />);
  assert.ok(renameHtml.includes('Rename Folder'));
  assert.ok(renameHtml.includes('Save Changes'));

  const moveHtml = renderToString(<MoveFolderModal isOpen={true} user={globalAdmin} folder={b1Folder} onClose={() => {}} />);
  assert.ok(moveHtml.includes('Move Folder'));
  assert.ok(moveHtml.includes('Moving into self or descendants is disabled'));

  const copyHtml = renderToString(<CopyFolderModal isOpen={true} user={globalAdmin} folder={b1Folder} onClose={() => {}} />);
  assert.ok(copyHtml.includes('Copy Folder'));
  assert.ok(copyHtml.includes('Include documents (create logical copies)'));
  assert.ok(copyHtml.includes('Structure-only copy: copies only the folder hierarchy. Zero documents are copied.'));
  assert.ok(copyHtml.includes('Copy Folder Structure'));

  const emptyFolderFixture = { ...b1Folder, id: 299, name: 'Empty B1', child_folder_count: 0, visible_document_count: 0 };
  const deleteEmptyHtml = renderToString(<DeleteFolderModal isOpen={true} folder={emptyFolderFixture} onClose={() => {}} />);
  assert.ok(deleteEmptyHtml.includes('Delete Empty Folder'));
  assert.ok(deleteEmptyHtml.includes('trashed (non-purged) documents'));
  assert.ok(deleteEmptyHtml.includes('never deletes or moves documents to Trash'));

  const deleteNonEmptyHtml = renderToString(<DeleteFolderModal isOpen={true} folder={b1Folder} onClose={() => {}} />);
  assert.ok(deleteNonEmptyHtml.includes('Cannot Delete Non-Empty Folder'));
  assert.ok(deleteNonEmptyHtml.includes('This folder is not empty'));
});

testSync('Document Move & Copy Modals render logical copy & preservation messaging', () => {
  const singleMoveHtml = renderToString(
    <MoveDocumentsModal isOpen={true} user={globalAdmin} docs={[b1Doc]} onClose={() => {}} />
  );
  assert.ok(singleMoveHtml.includes('Move Document'));
  assert.ok(singleMoveHtml.includes('Current location:'));
  assert.ok(singleMoveHtml.includes('HQ Invoices'));

  const bulkMoveHtml = renderToString(
    <MoveDocumentsModal isOpen={true} user={adminMultiB1B2} docs={[b1Doc, cwPlacedB1Doc]} onClose={() => {}} />
  );
  assert.ok(bulkMoveHtml.includes('Move 2 Documents'));
  assert.ok(bulkMoveHtml.includes('preserves each document&#x27;s branch'));

  const copyDocHtml = renderToString(
    <CopyDocumentModal isOpen={true} user={globalAdmin} doc={b1Doc} sourceFolder={b1Folder} onClose={() => {}} />
  );
  assert.ok(copyDocHtml.includes('Create Logical Copy'));
  assert.ok(copyDocHtml.includes('Physical storage is shared (no file duplication).'));
  assert.ok(copyDocHtml.includes('Copy Filename (Optional)'));

  const moveInvHtml = renderToString(
    <MoveInvoicesModal
      isOpen={true}
      user={globalAdmin}
      invoices={[{ id: 77, invoice_number: 'INV-2026-01', branch_id: 10, branch_name: 'HQ Branch', folder_id: null }]}
      onClose={() => {}}
    />
  );
  assert.ok(moveInvHtml.includes('Move &quot;INV-2026-01&quot;'));
  assert.ok(moveInvHtml.includes('Unfiled (No Folder)'));
});

testSync('FolderPicker renders Unfiled null option & aria label', () => {
  const pickerHtml = renderToString(
    <FolderPicker value={null} allowNullOption={true} nullLabel="Unfiled (No Folder)" ariaLabel="Upload destination" />
  );
  assert.ok(pickerHtml.includes('Unfiled (No Folder)'));
  assert.ok(pickerHtml.includes('Upload destination'));
});

testSync('QuickFolderUploadModal renders direct folder upload popup without destination picker', () => {
  const quickHtml = renderToString(
    <QuickFolderUploadModal isOpen={true} folder={b1Folder} onClose={() => {}} />
  );
  assert.ok(quickHtml.includes('Upload to'));
  assert.ok(quickHtml.includes('HQ Invoices'));
  assert.ok(quickHtml.includes('HQ Branch'));
  assert.ok(quickHtml.includes('Files save directly into this folder'));
  assert.ok(quickHtml.includes('Capture Photo'));
  assert.ok(quickHtml.includes('Document Type'));
  assert.ok(!quickHtml.includes('Save Location (Destination Folder)'));
});

testSync('DocumentsPage, UploadPage & DocumentViewPage render cleanly for tenant roles and exclude MASTER_ADMIN', () => {
  // DocumentsPage renders FolderSidebar for tenant users
  const gaDocsHtml = renderToString(
    <TestAuthProvider user={globalAdmin}>
      <MemoryRouter initialEntries={['/documents?unfiled=true']}>
        <DocumentsPage />
      </MemoryRouter>
    </TestAuthProvider>
  );
  const cleanGaDocsHtml = gaDocsHtml.replace(/<!-- -->/g, '');
  assert.ok(cleanGaDocsHtml.includes('folders-workspace-grid'));
  assert.ok(cleanGaDocsHtml.includes('Unfiled (0)'));

  // MASTER_ADMIN has zero tenant folder UI on DocumentsPage
  const maDocsHtml = renderToString(
    <TestAuthProvider user={masterAdmin}>
      <MemoryRouter initialEntries={['/documents']}>
        <DocumentsPage />
      </MemoryRouter>
    </TestAuthProvider>
  );
  assert.ok(!maDocsHtml.includes('folders-workspace-grid'));

  // UploadPage enforces mandatory folder location during upload (no Unfiled upload option)
  const uploadHtml = renderToString(
    <TestAuthProvider user={staffB1}>
      <MemoryRouter initialEntries={['/upload?folder_id=200']}>
        <UploadPage />
      </MemoryRouter>
    </TestAuthProvider>
  );
  assert.ok(uploadHtml.includes('Destination Folder'));
  assert.ok(uploadHtml.includes('Drop documents here'));
  assert.ok(!uploadHtml.includes('Set Unfiled'));
  assert.ok(!uploadHtml.includes('Unfiled (No Folder)'));
  assert.ok(uploadHtml.includes('Folder #200'));

  const uploadPlainHtml = renderToString(
    <TestAuthProvider user={staffB1}>
      <MemoryRouter initialEntries={['/upload']}>
        <UploadPage />
      </MemoryRouter>
    </TestAuthProvider>
  );
  assert.ok(uploadPlainHtml.includes('Drop documents here'));
  assert.ok(!uploadPlainHtml.includes('Destination Folder (Optional)'));
  assert.ok(!uploadPlainHtml.includes('Unfiled (No Folder)'));

  // DocumentViewPage renders cleanly without throwing
  const viewHtml = renderToString(
    <TestAuthProvider user={globalAdmin}>
      <MemoryRouter initialEntries={['/documents/901']}>
        <Routes>
          <Route path="/documents/:id" element={<DocumentViewPage />} />
        </Routes>
      </MemoryRouter>
    </TestAuthProvider>
  );
  assert.ok(viewHtml.length > 0);

  // InvoicesPage renders Windows Explorer folders layout for tenant users
  const invHtml = renderToString(
    <TestAuthProvider user={globalAdmin}>
      <MemoryRouter initialEntries={['/invoices']}>
        <InvoicesPage />
      </MemoryRouter>
    </TestAuthProvider>
  );
  assert.ok(invHtml.includes('This PC — Generated Invoices'));
  assert.ok(invHtml.includes('All Invoices'));
  assert.ok(invHtml.includes('Unfiled'));
});

// Run async tests sequentially and exit with non-zero if any failed
async function finish() {
  for (const item of asyncQueue) {
    try {
      await item.fn();
      console.log(`  PASS: ${item.name}`);
      passedTests++;
    } catch (err) {
      console.error(`  FAIL: ${item.name}`);
      console.error(err);
    }
  }
  console.log(`\n=========================================================================`);
  console.log(`PHASE 2C TEST RESULTS: ${passedTests} / ${totalTests} PASSED`);
  console.log('=========================================================================\n');
  if (passedTests !== totalTests) {
    process.exit(1);
  }
}

await finish();
