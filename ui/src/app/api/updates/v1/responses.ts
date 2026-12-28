import { NextResponse } from "next/server";

export function publicSnapshot(data: unknown) {
    return NextResponse.json(data, {
        headers: {
            "Cache-Control": "public, max-age=0, must-revalidate",
            "Vercel-CDN-Cache-Control": "public, s-maxage=300",
        },
    });
}

export function unavailable(status = 503) {
    return NextResponse.json({ error: "Updates unavailable" }, {
        status, headers: { "Cache-Control": "no-store" },
    });
}
