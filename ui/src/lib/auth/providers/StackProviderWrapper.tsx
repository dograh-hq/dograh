'use client';

import { StackClientApp, StackProvider, StackTheme } from '@stackframe/stack';
import React, { useMemo, useRef } from 'react';

import { uiText } from "@/lib/uiText";

import { AuthContext } from './AuthProvider';

// Create a singleton StackClientApp instance to prevent multiple initializations
let stackClientAppInstance: StackClientApp<true, string> | null = null;

function getStackClientApp(
  projectId: string,
  publishableClientKey: string,
): StackClientApp<true, string> {
  if (!stackClientAppInstance) {
    // projectId / publishableClientKey are passed explicitly (fetched from the
    // backend at runtime) instead of being read from inlined NEXT_PUBLIC_* env,
    // so the prebuilt image works without build-time configuration.
    stackClientAppInstance = new StackClientApp({
      tokenStore: "nextjs-cookie",
      projectId,
      publishableClientKey,
      urls: {
        accountSettings: "/account-settings",
        afterSignIn: "/after-sign-in"
      }
    });
  }
  return stackClientAppInstance;
}

interface StackProviderWrapperProps {
  children: React.ReactNode;
  projectId: string;
  publishableClientKey: string;
}

function StackAuthContextProvider({
  children,
  app,
}: {
  children: React.ReactNode;
  app: StackClientApp<true, string>;
}) {
  const stackUser = app.useUser();

  // Store user in ref for callbacks to access latest value without creating new callbacks
  const userRef = useRef(stackUser);
  userRef.current = stackUser;

  // Stable callbacks that use ref to access current user
  const getAccessToken = React.useCallback(async () => {
    const user = userRef.current;
    if (!user) {
      throw new Error(uiText("User not authenticated"));
    }
    const authJson = await user.getAuthJson();
    if (!authJson.accessToken) {
      throw new Error(uiText("No access token available"));
    }
    return authJson.accessToken;
  }, []);

  const redirectToLogin = React.useCallback(({ returnToCurrentPage = false } = {}) => {
    if (typeof window !== 'undefined') {
      if (returnToCurrentPage) {
        const { pathname, search, hash } = window.location;
        const path = encodeURIComponent(pathname + search + hash);
        window.location.replace(`/handler/sign-in?after_auth_return_to=${path}`);
        return;
      }
      window.location.href = '/handler/sign-in';
    }
  }, []);

  const changePassword = React.useCallback(async (currentPassword: string, newPassword: string) => {
    const user = userRef.current;
    if (!user) return { error: uiText("Please sign in again.") };

    // Stack returns known password errors as values and refreshes the user on success.
    const error = user.hasPassword
      ? await user.updatePassword({ oldPassword: currentPassword, newPassword })
      : await user.setPassword({ password: newPassword });
    if (error?.errorCode === 'PASSWORD_CONFIRMATION_MISMATCH') {
      return { error: uiText("The current password is incorrect.") };
    }
    return { error: error?.humanReadableMessage };
  }, []);

  const logout = React.useCallback(async () => {
    // Redirect to Stack's server-side sign-out handler instead of calling
    // signOut() client-side. Client-side signOut triggers an internal
    // re-render that causes a hooks ordering violation in Stack's components.
    if (typeof window !== 'undefined') {
      window.location.href = '/handler/sign-out';
    }
  }, []);

  const getSelectedTeam = React.useCallback(() => {
    return userRef.current?.selectedTeam ?? null;
  }, []);

  const contextValue = useMemo(() => ({
    user: stackUser,
    isAuthenticated: !!stackUser,
    loading: false,
    getAccessToken,
    changePassword,
    redirectToLogin,
    logout,
    provider: 'stack' as const,
    getSelectedTeam,
  }), [stackUser, getAccessToken, changePassword, redirectToLogin, logout, getSelectedTeam]);

  return (
    <AuthContext.Provider value={contextValue}>
      {children}
    </AuthContext.Provider>
  );
}

export function StackProviderWrapper({ children, projectId, publishableClientKey }: StackProviderWrapperProps) {
  const stackClientApp = getStackClientApp(projectId, publishableClientKey);

  return (
    <StackProvider app={stackClientApp}>
      <StackTheme>
        <StackAuthContextProvider app={stackClientApp}>
          {children}
        </StackAuthContextProvider>
      </StackTheme>
    </StackProvider>
  );
}
