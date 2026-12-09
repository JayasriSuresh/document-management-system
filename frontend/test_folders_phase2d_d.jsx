import React from 'react';
import { renderToString } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import assert from 'assert';
import fs from 'fs';

// Minimal Node browser globals
const lsStore = new Map();
globalThis.localStorage = {
  getItem: (k) => (lsStore.has(k) ? lsStore.get(k) : null),
  setItem: (k, v) => lsStore.set(k, String(v)),
  removeItem: (k) => lsStore.delete(k),
  clear: () => lsStore.clear(),
};

const createdDownloads = [];
globalThis.window = {
  location: {
    href: 'http://localhost:5173/documents',
    pathname: '/documents',
    origin: 'http://localhost:5173',
  },
  localStorage: globalThis.localStorage,
  URL: {
    createObjectURL: (blob) => `blob:test-${createdDownloads.length}`,
    revokeObjectURL: () => {},
  },
};
globalThis.URL = globalThis.window.URL;
globalThis.document = {
  createElement: () => {
    const el = {
      href: '',
      download: '',
      click: () => createdDownloads.push({ href: el.href, download: el.download }),
      remove: () => {},
    };
    return el;
  },
  body: {
    appendChild: () => {},
  },
};

import { AuthContext } from './src/context/AuthContext.jsx';
import { api, setAuthToken, ApiError } from './src/api.js';
import FolderSidebar from './src/components/FolderSidebar.jsx';
import { CreateFolderModal, RenameFolderModal } from './src/components/FolderManagementModals.jsx';
import DocumentsPage from './src/pages/DocumentsPage.jsx';
import UploadPage from './src/pages/UploadPage.jsx';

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

function TestAuth({ user, children }) {
  return (
    <AuthContext.Provider
      value={{
        user,
        loading: false,
        hasPermission: (p) => user?.permissions?.includes(p) || user?.role === 'GLOBAL_ADMIN',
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
    createdDownloads.length = 0;
    try {
      await fn();
      console.log(`  PASS: ${name}`);
      passed++;
    } catch (err) {
      console.error(`  FAIL: ${name}`);
      console.error(err);
    }
  }

  console.log('\n=========================================================================');
  console.log('PHASE 2D-D FRONTEND & INTEGRATION VERIFICATION SUITE');
  console.log('=========================================================================');

  // Item A tests
  await test('Item A1: Valid token download preserves binary Blob & filename without refresh', async () => {
    setAuthToken('valid-tok');
    const binaryBytes = new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d, 0x31]); // %PDF-1
    let refreshCalls = 0;
    globalThis.fetch = async (url, opts) => {
      if (url.includes('/api/auth/refresh')) {
        refreshCalls++;
        return new Response(JSON.stringify({ access_token: 'x' }), { status: 200 });
      }
      assert.strictEqual(opts.credentials, 'include');
      assert.strictEqual(opts.headers.Authorization, 'Bearer valid-tok');
      return new Response(binaryBytes, {
        status: 200,
        headers: {
          'Content-Type': 'application/pdf',
          'Content-Disposition': 'attachment; filename="invoice_42.pdf"',
        },
      });
    };

    await api.downloadDocumentOriginal(42, 'fallback.pdf');
    assert.strictEqual(refreshCalls, 0);
    assert.strictEqual(createdDownloads.length, 1);
    assert.strictEqual(createdDownloads[0].download, 'invoice_42.pdf');
  });

  await test('Item A2: Expired token -> single-flight refresh -> single retry -> no duplicate download', async () => {
    setAuthToken('expired-tok');
    let refreshCalls = 0;
    let downloadCalls = 0;
    globalThis.fetch = async (url, opts) => {
      if (url.includes('/api/auth/refresh')) {
        refreshCalls++;
        return new Response(JSON.stringify({ access_token: 'fresh-tok' }), { status: 200 });
      }
      downloadCalls++;
      if (opts.headers.Authorization === 'Bearer expired-tok') {
        return new Response(JSON.stringify({ detail: 'Token expired' }), { status: 401 });
      }
      assert.strictEqual(opts.headers.Authorization, 'Bearer fresh-tok');
      return new Response(new Uint8Array([1, 2, 3, 4]), {
        status: 200,
        headers: { 'Content-Disposition': 'attachment; filename="refreshed.csv"' },
      });
    };

    await api.downloadDashboardCsv('documents', { date_from: '2026-12-01' });
    assert.strictEqual(refreshCalls, 1);
    assert.strictEqual(downloadCalls, 2);
    assert.strictEqual(createdDownloads.length, 1);
    assert.strictEqual(createdDownloads[0].download, 'refreshed.csv');
  });

  await test('Item A3: Concurrent downloads during 401 share single refresh and never duplicate', async () => {
    setAuthToken('expired-conc');
    let refreshCalls = 0;
    let draftBlobUrl = null;
    globalThis.fetch = async (url, opts) => {
      if (url.includes('/api/auth/refresh')) {
        refreshCalls++;
        await new Promise((r) => setTimeout(r, 15));
        return new Response(JSON.stringify({ access_token: 'conc-fresh' }), { status: 200 });
      }
      if (opts.headers.Authorization === 'Bearer expired-conc') {
        return new Response(JSON.stringify({ detail: 'Expired' }), { status: 401 });
      }
      return new Response(new Uint8Array([9, 8, 7]), {
        status: 200,
        headers: {
          'Content-Disposition': 'attachment; filename="conc.bin"',
          'X-Total-Pages': '3',
          'X-Current-Page': '1',
        },
      });
    };

    const [pRes] = await Promise.all([
      api.fetchDraftPreviewPageBlob(7, 1),
      api.downloadDocumentInvoicePdf(8, 'inv8.pdf'),
    ]);
    draftBlobUrl = pRes.objectUrl;
    assert.ok(draftBlobUrl);
    assert.strictEqual(refreshCalls, 1);
    assert.strictEqual(createdDownloads.length, 1);
  });

  await test('Item A4: Refresh failure / 403 does not loop infinitely and throws ApiError', async () => {
    setAuthToken('expired-bad');
    let refreshCalls = 0;
    let dlCalls = 0;
    globalThis.fetch = async (url) => {
      if (url.includes('/api/auth/refresh')) {
        refreshCalls++;
        return new Response(JSON.stringify({ detail: 'Revoked' }), { status: 401 });
      }
      dlCalls++;
      return new Response(JSON.stringify({ detail: 'Unauthorized' }), { status: 401 });
    };

    let caught = null;
    try {
      await api.downloadDocumentOriginal(99, 'x.pdf');
    } catch (e) {
      caught = e;
    }
    assert.ok(caught instanceof ApiError);
    assert.strictEqual(caught.status, 401);
    assert.strictEqual(refreshCalls, 1);
    assert.strictEqual(dlCalls, 1);

    // 403 Authorization failure does NOT trigger refresh
    setAuthToken('valid-but-forbidden');
    let refreshOn403 = 0;
    globalThis.fetch = async (url) => {
      if (url.includes('/api/auth/refresh')) refreshOn403++;
      return new Response(JSON.stringify({ detail: 'Permission denied' }), { status: 403 });
    };
    let caught403 = null;
    try {
      await api.downloadDocumentOriginal(100, 'y.pdf');
    } catch (e) {
      caught403 = e;
    }
    assert.ok(caught403 instanceof ApiError);
    assert.strictEqual(caught403.status, 403);
    assert.strictEqual(refreshOn403, 0);
  });

  // Item C test
  await test('Item C: Dashboard API callers omit unsupported folder_id/unfiled_only on company & ai-usage', async () => {
    setAuthToken('valid-tok');
    const seenUrls = [];
    globalThis.fetch = async (url) => {
      seenUrls.push(url);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    };

    await api.getDashboardCompany({ date_from: '2026-12-01', branch_id: 5, folder_id: 99, unfiled_only: true });
    await api.getDashboardAIUsage({ date_from: '2026-12-01', branch_id: 5, folder_id: 99, unfiled_only: true });

    assert.ok(seenUrls[0].includes('/api/dashboard/company?date_from=2026-12-01&branch_id=5'));
    assert.ok(!seenUrls[0].includes('folder_id'));
    assert.ok(!seenUrls[0].includes('unfiled_only'));
    assert.ok(seenUrls[1].includes('/api/dashboard/ai-usage?date_from=2026-12-01&branch_id=5'));
    assert.ok(!seenUrls[1].includes('folder_id'));
    assert.ok(!seenUrls[1].includes('unfiled_only'));
  });

  // Item B & E tests
  await test('Item B & E: Stale folder URL renders cleanly and folder.description surfaces safely', async () => {
    const docHtml = renderToString(
      <TestAuth user={gaUser}>
        <MemoryRouter initialEntries={['/documents?folder_id=999999']}>
          <DocumentsPage />
        </MemoryRouter>
      </TestAuth>
    );
    assert.ok(docHtml.length > 0);

    const upHtml = renderToString(
      <TestAuth user={gaUser}>
        <MemoryRouter initialEntries={['/upload?folder_id=999999']}>
          <UploadPage />
        </MemoryRouter>
      </TestAuth>
    );
    assert.ok(upHtml.length > 0);

    const sidebarHtml = renderToString(
      <FolderSidebar
        user={gaUser}
        hasPermission={() => true}
        rootFolders={[
          { id: 1, name: 'Tax 2026', branch_id: null, description: 'FY 2026 GST filings', visible_document_count: 3 },
        ]}
      />
    );
    assert.ok(sidebarHtml.includes('FY 2026 GST filings'));

    const renameHtml = renderToString(
      <RenameFolderModal
        isOpen={true}
        folder={{ id: 1, name: 'Tax 2026', description: 'FY 2026 GST filings' }}
        onClose={() => {}}
        onSuccess={() => {}}
      />
    );
    assert.ok(renameHtml.includes('Description'));
    const modalsSrc = fs.readFileSync('./src/components/FolderManagementModals.jsx', 'utf8');
    assert.ok(modalsSrc.includes('setDescription(folder.description || \'\')'));

    const createHtml = renderToString(
      <CreateFolderModal isOpen={true} user={gaUser} onClose={() => {}} onSuccess={() => {}} />
    );
    assert.ok(createHtml.includes('Description'));

    // Verify DocumentsPage contains stale-folder 404/403 recovery with replace: true and failedFolderRecoveryRef
    const docSrc = fs.readFileSync('./src/pages/DocumentsPage.jsx', 'utf8');
    assert.ok(docSrc.includes('failedFolderRecoveryRef'));
    assert.ok(docSrc.includes('setSearchParams(params, { replace: replaceUrl })'));
    assert.ok(docSrc.includes('Selected folder is no longer available.'));
  });

  console.log(`\n=========================================================================`);
  console.log(`PHASE 2D-D FRONTEND TEST RESULTS: ${passed} / ${total} PASSED`);
  console.log('=========================================================================\n');
  if (passed !== total) process.exit(1);
}

await runTests();
