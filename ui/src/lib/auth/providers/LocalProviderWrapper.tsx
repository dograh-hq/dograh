'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';

import { changePasswordApiV1AuthChangePasswordPost } from '@/client/sdk.gen';
import { detailFromError } from '@/lib/apiError';
import logger from '@/lib/logger';
import { uiText } from "@/lib/uiText";

import type { AuthUser, LocalUser } from '../types';
import { AuthContext } from './AuthProvider';

export function LocalProviderWrapper({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<LocalUser | null>(null);
  const [loading, setLoading] = useState(true);
  const tokenRef = useRef<string | null>(null);

  useEffect(() => {
    if (typeof window === 'undefined') return;

    const initializeAuth = async () => {
      try {
        const response = await fetch('/api/auth/oss');
        if (response.ok) {
          const data = await response.json();
          tokenRef.current = data.token;
          setUser(data.user);
          logger.info('OSS auth initialized', { user: data.user });
        } else if (response.status === 401) {
          // No token - redirect to login (but not if already on auth pages,
          // or on an invitation link, which must work before signing in)
          const path = window.location.pathname;
          if (!path.startsWith('/auth/') && !path.startsWith('/invite/')) {
            window.location.href = '/auth/login';
            return;
          }
        } else {
          logger.error('Failed to initialize OSS auth');
        }
      } catch (error) {
        logger.error('Error initializing OSS auth', error);
      } finally {
        setLoading(false);
      }
    };

    initializeAuth();
  }, []);

  const getAccessToken = React.useCallback(async () => {
    if (typeof window === 'undefined') {
      return 'ssr-placeholder-token';
    }
    if (!tokenRef.current) {
      logger.warn('No OSS token available after initialization');
      return '';
    }
    return tokenRef.current;
  }, []);

  const redirectToLogin = React.useCallback(() => {
    window.location.href = '/auth/login';
  }, []);

  const changePassword = React.useCallback(async (currentPassword: string, newPassword: string) => {
    const { data, error } = await changePasswordApiV1AuthChangePasswordPost({
      body: { current_password: currentPassword, new_password: newPassword },
    });
    if (error || !data) {
      return { error: detailFromError(error, uiText("Could not change your password. Please try again.")) };
    }

    // The old token is already invalid. Replace it for both API calls and page reloads.
    tokenRef.current = data.token;
    const session = await fetch('/api/auth/session', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }).catch(() => null);
    return { signInRequired: !session?.ok };
  }, []);

  const logout = React.useCallback(async () => {
    try {
      await fetch('/api/auth/logout', { method: 'POST' });
    } catch (error) {
      logger.error('Error during logout', error);
    }
    setUser(null);
    tokenRef.current = null;
    window.location.href = '/auth/login';
  }, []);

  const contextValue = useMemo(() => ({
    user: user as AuthUser,
    isAuthenticated: !!user,
    loading,
    getAccessToken,
    changePassword,
    redirectToLogin,
    logout,
    provider: 'local' as const,
  }), [user, loading, getAccessToken, changePassword, redirectToLogin, logout]);

  return (
    <AuthContext.Provider value={contextValue}>
      {children}
    </AuthContext.Provider>
  );
}
