import React from 'react';
import { Navigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';

export default function CompanyProtectedRoute({ children }) {
  const { user, loading, mustChangePassword, hasPermission } = useAuth();

  if (loading) {
    return (
      <div className="page-loader" style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '60vh' }}>
        <div className="spinner" />
      </div>
    );
  }

  // Not logged in -> go to login
  if (!user) {
    return <Navigate to="/login" replace />;
  }

  const companyPerms = [
    'company.view', 'company.manage', 'branch.create', 'branch.edit',
    'user.view', 'user.invite', 'role.create', 'role.approve_request',
    'mfa.manage_company', 'audit.view_company',
  ];
  const hasCompanyAccess = user.role === 'GLOBAL_ADMIN' || companyPerms.some((p) => hasPermission(p));
  if (!hasCompanyAccess) {
    return <Navigate to="/documents" replace />;
  }

  if (mustChangePassword) {
    return <Navigate to="/change-password" replace />;
  }

  return children;
}
