import { impersonateApiV1SuperuserImpersonatePost } from "@/client/sdk.gen";
import { detailFromError } from "@/lib/apiError";

async function postToDestination(origin: string, body: { prepare: true } | { code: string }) {
    const response = await fetch(new URL("/impersonate", origin), {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        redirect: "error",
        cache: "no-store",
    });
    if (!response.ok) {
        throw new Error(response.status === 503
            ? "Impersonation is not configured on this deployment."
            : "Unable to switch sessions on this deployment. Please try again.");
    }
    return response;
}

// The destination owns its own cookies. The admin's bearer token goes only
// to the issuing API, and the new tab receives only the final workflow URL.
export async function impersonateAsSuperadmin(params: {
    getAccessToken: () => Promise<string>;
    userId?: number;
    providerUserId?: string;
    email?: string;
    redirectPath?: string;
    appUrl?: string;
}) {
    const app = new URL(params.appUrl || process.env.NEXT_PUBLIC_APP_URL || window.location.origin);
    const destination = app.origin;
    const redirect = new URL(params.redirectPath ?? "/workflow", destination);
    const local = app.protocol === "http:" && app.hostname === "localhost";
    if ((!local && app.protocol !== "https:") || redirect.origin !== destination || redirect.protocol !== app.protocol) {
        throw new Error("Invalid impersonation destination.");
    }
    if (!navigator.locks) {
        throw new Error("Use a browser with Web Locks support to switch sessions safely across tabs.");
    }

    // Open synchronously while we still have the user's click, including on mobile.
    const tab = window.open("", "_blank");
    if (!tab) throw new Error("Please allow pop-ups to open the impersonated session.");
    tab.opener = null;
    const exchange = async () => {
        const token = await params.getAccessToken();
        if (!token) throw new Error("Missing admin access token");
        const prepared = await postToDestination(destination, { prepare: true });
        const { challenge } = await prepared.json();
        if (typeof challenge !== "string" || !/^[a-f0-9]{64}$/.test(challenge)) {
            throw new Error("Unable to prepare the impersonated session.");
        }

        const { data, error } = await impersonateApiV1SuperuserImpersonatePost({
            body: {
                destination,
                challenge,
                user_id: params.userId,
                provider_user_id: params.providerUserId,
                email: params.email,
            },
            headers: { Authorization: `Bearer ${token}` },
            redirect: "error",
        });
        if (error || !data?.code) throw new Error(detailFromError(error, "Failed to authorize impersonation."));
        if (tab.closed) throw new Error("Impersonation tab was closed.");
        const completed = await postToDestination(destination, { code: data.code });
        if (completed.status !== 204) throw new Error("Unable to confirm the impersonated session.");
        tab.location.replace(redirect.href);
    };

    try {
        // Tabs on the trusted admin origin share a lock for each cookie host.
        // Reject a second switch instead of queuing it behind the first and
        // replacing the session the admin just opened.
        await navigator.locks.request(`dograh:impersonate:${app.hostname}`, { ifAvailable: true }, (lock) => {
            if (!lock) throw new Error("Another session switch is in progress for this deployment. Please try again shortly.");
            return exchange();
        });
    } catch (error) {
        tab.close();
        throw error;
    }
}
