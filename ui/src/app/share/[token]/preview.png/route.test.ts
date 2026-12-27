// @vitest-environment node
import { readFileSync } from "node:fs";

import { afterEach, expect, it, vi } from "vitest";

import { GET } from "./route";

const config = vi.hoisted(() => vi.fn());
vi.mock("@/client/sdk.gen", () => ({ getEmbedConfigApiV1PublicEmbedConfigTokenGet: config }));

const load = () => GET(new Request("https://example.test"), { params: Promise.resolve({ token: "A".repeat(32) }) });

afterEach(() => vi.unstubAllGlobals());

it("renders a 1200 by 630 PNG using the public name and logo without third-party requests", async () => {
    const fetch = vi.fn().mockRejectedValue(new Error("Unexpected external request"));
    vi.stubGlobal("fetch", fetch);
    const logo = `data:image/png;base64,${readFileSync("public/dograh-logo.png").toString("base64")}`;
    const render = async (display_name: string, logo_data_url?: string) => {
        config.mockResolvedValueOnce({ data: { share_preview: { display_name, logo_data_url } } });
        const response = await load();
        expect(response.status).toBe(200);
        expect(response.headers.get("Content-Type")).toBe("image/png");
        expect(response.headers.get("Cache-Control")).toContain("no-store");
        const png = Buffer.from(await response.arrayBuffer());
        expect(png.toString("ascii", 1, 4)).toBe("PNG");
        expect(png.readUInt32BE(16)).toBe(1200);
        expect(png.readUInt32BE(20)).toBe(630);
        return png;
    };
    const original = await render("Oak Dental");
    const branded = await render("Oak Dental", logo);
    expect(original.equals(branded)).toBe(false);
    expect(branded.equals(await render("Elm Dental", logo))).toBe(false);
    await render("नमस्ते", logo);
    expect(fetch).not.toHaveBeenCalled();
});

it("rechecks access to the image on every request", async () => {
    config.mockResolvedValueOnce({ error: { detail: "Disabled" }, response: { status: 403 } });
    config.mockResolvedValueOnce({ data: { settings: {} } });
    config.mockRejectedValueOnce(new Error("Backend unreachable"));
    for (const status of [404, 404, 503]) {
        const response = await load();
        expect(response.status).toBe(status);
        expect(response.body).toBeNull();
        expect(response.headers.get("Cache-Control")).toContain("no-store");
    }
});
