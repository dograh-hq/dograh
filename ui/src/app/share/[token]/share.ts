import { getEmbedConfigApiV1PublicEmbedConfigTokenGet as getConfig } from "@/client/sdk.gen";

export const validShareToken = (token: string) => /^(?:[\w-]{32}|card_[\w-]{22})$/.test(token);

// Both the page and its preview recheck the link. The image renderer must never
// fetch user-controlled URLs, even if a misconfigured backend returns one.
export async function loadShare(token: string) {
    if (!validShareToken(token)) return { status: 404 } as const;
    try {
        const { data, error, response } = await getConfig({
            path: { token }, cache: "no-store", signal: AbortSignal.timeout(5000),
        });
        if (error || !data) {
            return { status: [401, 403, 404].includes(response?.status ?? 0) ? 404 : 503 } as const;
        }
        if (!data.share_preview) return { status: 404 } as const;
        const { display_name: name, description, logo_data_url: logo } = data.share_preview;
        return {
            status: 200,
            data,
            name,
            description,
            logo: logo && /^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/.test(logo) ? logo : "",
        } as const;
    } catch {
        return { status: 503 } as const;
    }
}
