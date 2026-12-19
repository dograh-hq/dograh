import { isNextRouterError } from "next/dist/client/components/is-next-router-error";
import { redirect } from "next/navigation";

import { getServerAccessToken,getServerAuthProvider, getServerUser } from "@/lib/auth/server";
import logger from '@/lib/logger';
import { getRedirectUrl } from "@/lib/utils";

export const dynamic = 'force-dynamic';

export default async function AfterSignInPage() {
    logger.debug('[AfterSignInPage] Starting after-sign-in page');
    const authProvider = await getServerAuthProvider();
    logger.debug('[AfterSignInPage] Auth provider:', authProvider);
    logger.debug('[AfterSignInPage] Getting server user...');
    const user = await getServerUser();
    logger.debug('[AfterSignInPage] Got user:', { hasUser: !!user, userId: user?.id });

    if (authProvider === 'stack' && user && 'getAuthJson' in user) {
        if (!user.selectedTeam) redirect("/workspace");
        const token = await user.getAuthJson();
        const redirectUrl = await getRedirectUrl(token?.accessToken ?? "");
        logger.debug('[AfterSignInPage] Redirecting to:', redirectUrl);
        redirect(redirectUrl);
    }

    // Local provider, or no Stack user available.
    try {
        const accessToken = await getServerAccessToken();
        if (accessToken) {
            const redirectUrl = await getRedirectUrl(accessToken);
            logger.debug('[AfterSignInPage] Redirecting to:', redirectUrl);
            redirect(redirectUrl);
        }
    } catch (error) {
        if (isNextRouterError(error)) {
            throw error;
        }
        logger.error('[AfterSignInPage] Error choosing a landing page:', error);
    }

    // Every built-in role can read agents, so the agent list is the safest
    // guess when the landing page could not be chosen.
    redirect('/workflow');
}
