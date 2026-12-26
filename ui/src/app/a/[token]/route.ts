// Keep links from the original card preview usable.
export async function GET(_request: Request, { params }: { params: Promise<{ token: string }> }) {
    const { token } = await params;
    if (!/^card_[\w-]{22}$/.test(token)) return new Response(null, { status: 404 });
    return new Response(null, { status: 307, headers: { Location: `/share/${token}`, "Cache-Control": "no-store" } });
}
