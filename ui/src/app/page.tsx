import { isNextRouterError } from "next/dist/client/components/is-next-router-error";
import { redirect } from "next/navigation";

import { getServerAccessToken,getServerAuthProvider,getServerUser } from "@/lib/auth/server";
import logger from '@/lib/logger';
import { getRedirectUrl } from "@/lib/utils";

export const dynamic = 'force-dynamic';

export default async function Home() {
  logger.debug('[HomePage] Starting Home page render');
  const authProvider = await getServerAuthProvider();
  logger.debug('[HomePage] Auth provider:', authProvider);

  if (authProvider === 'local') {
    try {
      const accessToken = await getServerAccessToken();
      if (!accessToken) {
        redirect('/auth/login');
      }
      const redirectUrl = await getRedirectUrl(accessToken);
      logger.debug('[HomePage] Redirecting to:', redirectUrl);
      redirect(redirectUrl);
    } catch (error) {
      // Re-throw navigation errors (redirects, not found, etc.) - they're intentional
      if (isNextRouterError(error)) {
        throw error;
      }
      logger.error('[HomePage] Error choosing a landing page for local provider:', error);
      redirect('/workflow');
    }
  }

  logger.debug('[HomePage] Getting server user...');
  const user = await getServerUser();

  logger.debug('[HomePage] Server user result:', {
    hasUser: !!user,
    userId: user?.id,
    authProvider
  });

  if (user) {
    try {
      if (authProvider === 'stack' && 'getAuthJson' in user) {
        if (!user.selectedTeam) redirect("/workspace");
        const token = await user.getAuthJson();
        const redirectUrl = await getRedirectUrl(token?.accessToken ?? "");
        logger.debug('[HomePage] Redirecting to:', redirectUrl);
        redirect(redirectUrl);
      }
    } catch (error) {
      // If it's a Next.js redirect, let it through
      if (error instanceof Error && 'digest' in error &&
          typeof error.digest === 'string' && error.digest.startsWith('NEXT_REDIRECT')) {
        throw error;
      }
      // Only catch actual API errors
      console.error("API unavailable, showing sign-in:", error);
      // Show sign-in page if API is unavailable
    }
  }

  logger.debug('[HomePage] Redirecting unauthenticated Stack user to /handler/sign-in');
  redirect('/handler/sign-in');
}
