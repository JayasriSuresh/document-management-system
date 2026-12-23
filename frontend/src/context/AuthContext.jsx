import { createContext, useContext, useState, useEffect } from 'react';
import { api, setAuthToken } from '../api';

export const AuthContext = createContext(null);

/**
 * Pure helper for safely hydrating user profile via /api/auth/me.
 * Guarantees fallbackUser is preserved and hydration never stalls or throws if /me fails.
 */
export async function fetchHydratedUser(fetchMe, fallbackUser = null) {
  try {
    const me = await fetchMe();
    if (me) {
      return { user: me, hydratedFromMe: true };
    }
  } catch {
    // Graceful fallback: never block or crash app when /api/auth/me fails transiently
  }
  return { user: fallbackUser, hydratedFromMe: false };
}

const PERMISSION_IMPLIED_BY = {
  'document.view_own': ['document.view_branch', 'document.view_company'],
  'document.view_branch': ['document.view_company'],
  'folder.view': ['document.view_own', 'document.view_branch', 'document.view_company', 'folder.manage', 'invoice.view'],
  'invoice.view': ['invoice.sales.view', 'invoice.sales.create', 'invoice.sales.edit', 'invoice.sales.approve', 'invoice.sales.submit'],
  'invoice.sales.view': ['invoice.sales.create', 'invoice.sales.edit', 'invoice.sales.approve', 'invoice.sales.submit'],
  'extraction.view': ['extraction.review', 'extraction.edit', 'extraction.approve', 'extraction.reprocess', 'extraction.override_validation'],
  'audit.view_branch': ['audit.view_company'],
  'user.view_branch': ['user.view', 'user.invite_branch', 'user.update_branch', 'user.deactivate_branch', 'user.activate_branch'],
  'user.view': ['user.invite', 'user.assign_role', 'user.deactivate'],
  'company.view': ['company.manage'],
  'branch.view': ['branch.create', 'branch.edit'],
  'template.view': ['template.create', 'template.update', 'template.publish', 'template.delete'],
  'ai.settings.view': ['ai.settings.manage'],
  'document_type.view': ['document_type.manage'],
  'customer.view': ['customer.manage'],
  'gst_registration.view': ['gst_registration.manage'],
};

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [portal, setPortal] = useState('app');
  const [mustChangePassword, setMustChangePassword] = useState(false);
  const [loading, setLoading] = useState(true);
  const [authHydrated, setAuthHydrated] = useState(false);

  useEffect(() => {
    async function initAuth() {
      try {
        const savedUser = localStorage.getItem('dms_user');
        const savedPortal = localStorage.getItem('dms_portal') || 'app';
        if (savedUser) {
          const parsed = JSON.parse(savedUser);
          setUser(parsed);
          setPortal(savedPortal);
          const { user: hydrated, hydratedFromMe } = await fetchHydratedUser(() => api.me(), parsed);
          if (hydratedFromMe && hydrated) {
            setUser(hydrated);
            localStorage.setItem('dms_user', JSON.stringify(hydrated));
          }
        }
      } catch {
        // Ignore storage parse or session fetch errors; finally releases loading state
      } finally {
        setAuthHydrated(true);
        setLoading(false);
      }
    }
    initAuth();
  }, []);

  const hydrateFromMe = async (fallbackUser) => {
    const { user: hydrated, hydratedFromMe } = await fetchHydratedUser(() => api.me(), fallbackUser);
    if (hydratedFromMe && hydrated) {
      setUser(hydrated);
      localStorage.setItem('dms_user', JSON.stringify(hydrated));
    }
    setAuthHydrated(true);
    return hydrated;
  };

  const login = async (email, password, requestedPortal = 'app') => {
    const data = await api.login(email, password, requestedPortal);
    if (data.mfa_required || data.mfa_enrollment_required || data.mfa_reset_required) {
      return data;
    }
    setAuthHydrated(false);
    localStorage.setItem('dms_user', JSON.stringify(data.user));
    localStorage.setItem('dms_portal', data.portal || requestedPortal);
    setUser(data.user);
    setPortal(data.portal || requestedPortal);
    setMustChangePassword(Boolean(data.must_change_password));
    await hydrateFromMe(data.user);
    return data;
  };

  const completeMfaLogin = async (data, requestedPortal = 'app') => {
    setAuthHydrated(false);
    localStorage.setItem('dms_user', JSON.stringify(data.user));
    localStorage.setItem('dms_portal', data.portal || requestedPortal);
    setUser(data.user);
    setPortal(data.portal || requestedPortal);
    setMustChangePassword(Boolean(data.must_change_password));
    await hydrateFromMe(data.user);
    return data;
  };

  const hasPermission = (permission) => {
    if (!user) return false;
    if (user.role === 'GLOBAL_ADMIN' && user.rbac_mode !== 'enforced') return true;
    if (Array.isArray(user.permissions)) {
      if (user.permissions.includes(permission)) return true;
      const impliers = PERMISSION_IMPLIED_BY[permission];
      return Boolean(impliers && impliers.some((p) => user.permissions.includes(p)));
    }
    return user.role === 'GLOBAL_ADMIN';
  };

  const refreshUser = async () => {
    try {
      const me = await api.me();
      setUser(me);
      localStorage.setItem('dms_user', JSON.stringify(me));
      return me;
    } catch {
      return null;
    }
  };

  const logout = async () => {
    try {
      await api.logout();
    } catch {
      // Ignore network errors on logout
    } finally {
      localStorage.removeItem('dms_user');
      localStorage.removeItem('dms_portal');
      setAuthToken(null);
      setUser(null);
      setMustChangePassword(false);
    }
  };

  const logoutAll = async () => {
    try {
      await api.logoutAll();
    } catch {
      // Ignore network errors
    } finally {
      localStorage.removeItem('dms_user');
      localStorage.removeItem('dms_portal');
      setAuthToken(null);
      setUser(null);
      setMustChangePassword(false);
    }
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        portal,
        mustChangePassword,
        setMustChangePassword,
        hasPermission,
        refreshUser,
        login,
        completeMfaLogin,
        logout,
        logoutAll,
        loading,
        authHydrated,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return useContext(AuthContext);
}
