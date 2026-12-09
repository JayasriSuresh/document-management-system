import React from 'react';
import { renderToString } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import assert from 'assert';
import fs from 'fs';

const lsStore = new Map();
globalThis.localStorage = {
  getItem: (k) => (lsStore.has(k) ? lsStore.get(k) : null),
  setItem: (k, v) => lsStore.set(k, String(v)),
  removeItem: (k) => lsStore.delete(k),
  clear: () => lsStore.clear(),
};

globalThis.window = {
  location: {
    href: 'http://localhost:5173/documents',
    pathname: '/documents',
    origin: 'http://localhost:5173',
  },
  localStorage: globalThis.localStorage,
  URL: {
    createObjectURL: () => 'blob:test',
    revokeObjectURL: () => {},
  },
};
globalThis.URL = globalThis.window.URL;
globalThis.document = {
  createElement: () => ({ href: '', download: '', click: () => {}, remove: () => {} }),
  body: { appendChild: () => {} },
};

import { AuthContext } from './src/context/AuthContext.jsx';
import { isDocumentCopyReady, canInitiateDocumentCopy } from './src/utils/folderPermissions.js';
import { CopyDocumentModal } from './src/components/DocumentOrganizeModals.jsx';
import DocumentsPage from './src/pages/DocumentsPage.jsx';

const gaUser = {
  user_id: 1,
  name: 'Global Admin',
  email: 'ga@test.local',
  role: 'GLOBAL_ADMIN',
  company_id: 10,
  branch_id: 100,
  permissions: ['folder.view', 'folder.manage', 'document.view', 'document.upload', 'document.copy'],
  assignments: [{ role: 'GLOBAL_ADMIN', scope_type: 'company', scope_id: 10 }],
};

const hasAllPerms = (p) => gaUser.permissions.includes(p) || gaUser.role === 'GLOBAL_ADMIN';

function TestAuth({ user, children }) {
  return (
    <AuthContext.Provider
      value={{
        user,
        loading: false,
        hasPermission: hasAllPerms,
        logout: () => {},
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

async function runTests() {
  let passed = 0;
  let total = 0;

  async function test(name, fn) {
    total++;
    try {
      await fn();
      console.log(`  PASS: ${name}`);
      passed++;
    } catch (err) {
      console.error(`  FAIL: ${name}`);
      console.error('   ', err && err.stack ? err.stack : err);
      process.exitCode = 1;
    }
  }

  const docsSrc = fs.readFileSync('./src/pages/DocumentsPage.jsx', 'utf8');
  const docViewSrc = fs.readFileSync('./src/pages/DocumentViewPage.jsx', 'utf8');
  const modalsSrc = fs.readFileSync('./src/components/DocumentOrganizeModals.jsx', 'utf8');

  await test('2E-3: DocumentsPage uses refs to avoid stale closures in loadSelectedFolderDetail', async () => {
    assert(docsSrc.includes('folderLookupRef'), 'folderLookupRef missing');
    assert(docsSrc.includes('viewTabRef'), 'viewTabRef missing');
    assert(docsSrc.includes('applyNavRef'), 'applyNavRef missing');
    assert(docsSrc.includes('folderLookupRef.current[failedId]'), 'Parent fallback should read folderLookupRef.current');
    assert(docsSrc.includes('viewTabRef.current'), 'loadSelectedFolderDetail should read viewTabRef.current');
    assert(docsSrc.includes('applyNavRef.current?.'), 'loadSelectedFolderDetail should call applyNavRef.current');
  });

  await test('2E-3: Explorer Back/Forward syncs with browser history (navigate(-1)/navigate(1))', async () => {
    assert(docsSrc.includes('navigate(-1)'), 'handleExplorerBack should delegate to navigate(-1)');
    assert(docsSrc.includes('navigate(1)'), 'handleExplorerForward should delegate to navigate(1)');
    assert(docsSrc.includes('lastSyncedUrlRef') || docsSrc.includes('navHistory'), 'URL sync tracking missing');
  });

  await test('2E-3: Switching to Trash clears stale status filter', async () => {
    const idx = docsSrc.indexOf('const handleTabChange');
    assert(idx !== -1, 'handleTabChange missing');
    const block = docsSrc.slice(idx, idx + 800);
    assert(block.includes("newTab === 'trash'") || block.includes("=== 'trash'"), 'handleTabChange should check trash tab');
    assert(block.includes("status: ''"), 'handleTabChange should clear status filter when switching to trash');
  });

  await test('2E-3: DocumentsPage SSR smoke render succeeds', async () => {
    const html = renderToString(
      <MemoryRouter initialEntries={['/documents']}>
        <TestAuth user={gaUser}>
          <DocumentsPage />
        </TestAuth>
      </MemoryRouter>
    );
    assert(html.includes('Documents'), 'DocumentsPage SSR should render');
  });

  await test('2E-4: isDocumentCopyReady permits only COMPLETED OCR', async () => {
    assert.strictEqual(isDocumentCopyReady({ ocr_status: 'COMPLETED' }), true);
    assert.strictEqual(isDocumentCopyReady({ ocr_status: 'UPLOADED' }), false);
    assert.strictEqual(isDocumentCopyReady({ ocr_status: 'PROCESSING' }), false);
    assert.strictEqual(isDocumentCopyReady({ ocr_status: 'FAILED' }), false);
    assert.strictEqual(isDocumentCopyReady(null), false);
    assert.strictEqual(canInitiateDocumentCopy(gaUser, hasAllPerms, { ocr_status: 'COMPLETED', branch_id: 100 }), true);
  });

  await test('2E-4: CopyDocumentModal SSR disables submit and warns for incomplete OCR', async () => {
    const html = renderToString(
      <TestAuth user={gaUser}>
        <CopyDocumentModal
          isOpen
          user={gaUser}
          hasPermission={hasAllPerms}
          doc={{ id: 42, original_filename: 'pending.pdf', ocr_status: 'UPLOADED', branch_id: 100 }}
          branches={[{ id: 100, name: 'HQ' }]}
          onClose={() => {}}
          onSuccess={() => {}}
        />
      </TestAuth>
    );
    assert(html.includes('Copy is unavailable until OCR processing completes'), 'Should show OCR incomplete warning');
    assert(html.includes('disabled=""') || html.includes('disabled'), 'Copy submit button should be disabled');
  });

  await test('2E-4: DocumentsPage & DocumentViewPage gate Copy and Trash Grid shows purge/retry metadata + dynamic retention', async () => {
    assert(docsSrc.includes('isDocumentCopyReady(doc)'), 'DocumentsPage should gate Copy with isDocumentCopyReady');
    assert(docViewSrc.includes('isDocumentCopyReady(doc)'), 'DocumentViewPage should gate Copy with isDocumentCopyReady');
    assert(modalsSrc.includes('isDocumentCopyReady(doc)'), 'CopyDocumentModal should gate Copy with isDocumentCopyReady');
    assert(docsSrc.includes("doc.permanent_delete_status === 'delete_failed'"), 'DocumentsPage should handle delete_failed state');
    assert(docsSrc.includes('Retry Pending'), 'DocumentsPage Trash Grid should render Retry Pending');
    assert(docsSrc.includes('Purges '), 'DocumentsPage Trash Grid should render scheduled_purge_at');
    assert(!docsSrc.includes('Trash auto-purges after 30 days'), 'Hardcoded 30-day Trash tooltip must be removed');
    assert(docsSrc.includes('trash_retention_days'), 'Should use storageSummary?.trash_retention_days');
  });

  console.log(`\nPhase 2E Frontend Tests: ${passed}/${total} passed`);
  if (passed !== total) process.exit(1);
}

runTests();
