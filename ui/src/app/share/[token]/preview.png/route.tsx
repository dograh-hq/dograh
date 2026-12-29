import { readFile } from "node:fs/promises";
import { join } from "node:path";

import { ImageResponse } from "next/og";

import { uiText } from "@/lib/uiText";

import { loadShare } from "../share";

const headers = { "Cache-Control": "private, no-store", "X-Robots-Tag": "noindex" };

async function dograhMark() {
    const png = await readFile(join(process.cwd(), "public", "dograh-mark.png"));
    return `data:image/png;base64,${png.toString("base64")}`;
}

// Keep rendering local. Next/OG would send unsupported characters to a font
// service. The full public name is always in the page and the preview title.
const localFont = /^[\u0020-\u007e\u00a0-\u00ffŒœı–—‘’“”•…]+$/;

export async function GET(_request: Request, { params }: { params: Promise<{ token: string }> }) {
    const share = await loadShare((await params).token);
    if (share.status !== 200) return new Response(null, { status: share.status, headers });

    const name = localFont.test(share.name) ? share.name : uiText("AI voice agent");
    const logo = share.logo || (await dograhMark());
    return new ImageResponse(
        (
            <div
                style={{
                    width: "100%", height: "100%", display: "flex", flexDirection: "column",
                    alignItems: "center", justifyContent: "center", padding: "0 80px 34px",
                    background: "#f4faf8", color: "#142c2d", textAlign: "center",
                }}
            >
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src={logo} alt="" width={340} height={140} style={{ objectFit: "contain" }} />
                <div
                    style={{
                        display: "block", margin: "30px 0", lineHeight: 1.1, letterSpacing: "-0.035em",
                        fontWeight: 700, fontSize: name.length > 42 ? 54 : 78,
                        wordBreak: "break-word", lineClamp: 2,
                    }}
                >
                    {name}
                </div>
                <div style={{ display: "flex", alignItems: "center", color: "#087568", fontSize: 36 }}>
                    <div style={{ display: "flex", alignItems: "center", marginRight: 16 }}>
                        {[14, 32, 46, 24, 36, 16].map((height, index) => (
                            <div key={index} style={{ height, width: 6, margin: 2, borderRadius: 4, background: "#087568" }} />
                        ))}
                    </div>
                    {uiText("Start a voice call")}
                </div>
                <div style={{ position: "absolute", bottom: 32, fontSize: 24, color: "#5a6b6b" }}>
                    {uiText("Powered by Dograh")}
                </div>
            </div>
        ),
        { width: 1200, height: 630, headers },
    );
}
