import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { AuthProvider, useAuth } from './context/AuthContext';
import ProtectedRoute from './components/ProtectedRoute';
import PlatformProtectedRoute from './components/PlatformProtectedRoute';
import CompanyProtectedRoute from './components/CompanyProtectedRoute';
import BranchProtectedRoute from './components/BranchProtectedRoute';
import RoleBasedIndexRedirect from './components/RoleBasedIndexRedirect';
import Layout from './components/Layout';
import LoginPage from './pages/LoginPage';
import ForgotPasswordPage from './pages/ForgotPasswordPage';
import ResetPasswordPage from './pages/ResetPasswordPage';
import AcceptInvitePage from './pages/AcceptInvitePage';
import ChangePasswordPage from './pages/ChangePasswordPage';
import MfaResetVerifyPage from './pages/MfaResetVerifyPage';
import DocumentsPage from './pages/DocumentsPage';
import BranchDashboardPage from './pages/BranchDashboardPage';
import UploadPage from './pages/UploadPage';
import BranchPendingUploadsPage from './pages/BranchPendingUploadsPage';
import DocumentViewPage from './pages/DocumentViewPage';
import DocumentReviewPage from './pages/DocumentReviewPage';
import InvoicesPage from './pages/InvoicesPage';
import SalesInvoiceEditorPage from './pages/SalesInvoiceEditorPage';
import AdminCompaniesPage from './pages/AdminCompaniesPage';
import CompanyOnboardingPage from './pages/CompanyOnboardingPage';
import CompanyAdminPortalPage from './pages/CompanyAdminPortalPage';
import AuditLogsPage from './pages/AuditLogsPage';
import SecuritySettingsPage from './pages/SecuritySettingsPage';
import BranchUserManagementPage from './pages/BranchUserManagementPage';
import BranchRbacPage from './pages/BranchRbacPage';

function PermissionRoute({ anyOf, children }) {
  const { user, loading, hasPermission } = useAuth();
  if (loading) return <div className="page-loader"><div className="spinner" /></div>;
  if (!user) return <Navigate to="/login" replace />;
  if (user.role === 'GLOBAL_ADMIN' && user.rbac_mode !== 'enforced') return children;
  if (Array.isArray(user.permissions) && anyOf.some((perm) => hasPermission(perm))) {
    return children;
  }
  return <RoleBasedIndexRedirect />;
}

export default function App() {
  return (
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          {/* Three Distinct Portals */}
          <Route path="/login" element={<LoginPage portal="app" />} />
          <Route path="/company/login" element={<LoginPage portal="company" />} />
          <Route path="/admin/login" element={<LoginPage portal="platform" />} />

          {/* Master Admin Portal (Completely Segregated Platform Administration) */}
          <Route
            path="/admin"
            element={
              <PlatformProtectedRoute>
                <AdminCompaniesPage />
              </PlatformProtectedRoute>
            }
          />
          <Route
            path="/admin/companies"
            element={
              <PlatformProtectedRoute>
                <AdminCompaniesPage />
              </PlatformProtectedRoute>
            }
          />
          <Route
            path="/admin/security"
            element={<Navigate to="/admin?tab=security" replace />}
          />
          <Route
            path="/admin/rbac"
            element={<Navigate to="/admin?tab=rbac" replace />}
          />

          {/* Public Company Onboarding Registration */}
          <Route path="/company/onboard" element={<CompanyOnboardingPage />} />
          <Route path="/onboard" element={<CompanyOnboardingPage />} />

          {/* Identity Workflows */}
          <Route path="/forgot-password" element={<ForgotPasswordPage />} />
          <Route path="/reset-password" element={<ResetPasswordPage />} />
          <Route path="/accept-invite" element={<AcceptInvitePage />} />
          <Route path="/change-password" element={<ChangePasswordPage />} />
          <Route path="/mfa-reset-verify" element={<MfaResetVerifyPage />} />

          {/* Unified Application Shell (Role-Based Navigation) */}
          <Route
            path="/"
            element={
              <ProtectedRoute>
                <Layout />
              </ProtectedRoute>
            }
          >
            {/* Intelligent Role-Aware Landing Dispatcher */}
            <Route index element={<RoleBasedIndexRedirect />} />

            {/* Operations Section */}
            <Route path="documents" element={<PermissionRoute anyOf={['document.view_own', 'document.view_branch', 'document.view_company']}><DocumentsPage /></PermissionRoute>} />
            <Route path="branch-dashboard" element={<PermissionRoute anyOf={['branch.view']}><BranchDashboardPage /></PermissionRoute>} />
            <Route path="invoices" element={<PermissionRoute anyOf={['invoice.view', 'invoice.sales.view', 'invoice.sales.create', 'invoice.sales.edit']}><InvoicesPage /></PermissionRoute>} />
            <Route path="invoices/new" element={<PermissionRoute anyOf={['invoice.sales.create']}><SalesInvoiceEditorPage /></PermissionRoute>} />
            <Route path="invoices/:id/edit" element={<PermissionRoute anyOf={['invoice.sales.edit', 'invoice.sales.view']}><SalesInvoiceEditorPage /></PermissionRoute>} />
            <Route path="upload" element={<PermissionRoute anyOf={['document.upload', 'document.upload_submit']}><UploadPage /></PermissionRoute>} />
            <Route path="documents/:id" element={<PermissionRoute anyOf={['document.view_own', 'document.view_branch', 'document.view_company']}><DocumentViewPage /></PermissionRoute>} />
            <Route path="documents/:id/review" element={<PermissionRoute anyOf={['document.view_own', 'document.view_branch', 'document.view_company', 'extraction.review', 'extraction.view']}><DocumentReviewPage /></PermissionRoute>} />
            <Route path="audit" element={<PermissionRoute anyOf={['audit.view_branch', 'audit.view_company']}><AuditLogsPage /></PermissionRoute>} />
            <Route path="security" element={<SecuritySettingsPage />} />
            <Route
              path="branch/users"
              element={
                <BranchProtectedRoute>
                  <BranchUserManagementPage />
                </BranchProtectedRoute>
              }
            />
            <Route
              path="branch/uploaders"
              element={<Navigate to="/branch/users" replace />}
            />
            <Route
              path="branch/role-requests"
              element={
                <BranchProtectedRoute>
                  <BranchRbacPage defaultTab="requests" />
                </BranchProtectedRoute>
              }
            />
            <Route
              path="branch/pending-uploads"
              element={
                <BranchProtectedRoute>
                  <BranchPendingUploadsPage />
                </BranchProtectedRoute>
              }
            />

            {/* Company Management Section (Strictly Company Admin Only) */}
            <Route
              path="company"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="dashboard" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/dashboard"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="dashboard" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/profile"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="profile" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/branches"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="branches" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/users"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="users" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/documents"
              element={<Navigate to="/documents" replace />}
            />
            <Route
              path="company/templates"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="templates" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/document-types"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="document-types" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/ai"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="ai" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/ai-usage"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="ai-usage" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/jobs"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="jobs" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/security"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="security" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/audit-logs"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="audit" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/roles"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="roles" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/role-assignments"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="role-assignments" />
                </CompanyProtectedRoute>
              }
            />
            <Route
              path="company/role-requests"
              element={
                <CompanyProtectedRoute>
                  <CompanyAdminPortalPage defaultTab="role-requests" />
                </CompanyProtectedRoute>
              }
            />
          </Route>

          {/* Catch-all Wildcard Route */}
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </BrowserRouter>
    </AuthProvider>
  );
}
