import { readFileSync } from "node:fs";

import { afterEach, expect, it, vi } from "vitest";

import { GET } from "./route";

const config = vi.hoisted(() => vi.fn());
const health = vi.hoisted(() => vi.fn().mockResolvedValue({ data: { tunnel_url: "https://example.test" } }));
vi.mock("@/lib/apiClient", () => ({ resolveBrowserBackendUrl: () => "" }));
vi.mock("@/client/sdk.gen", () => ({
    getEmbedConfigApiV1PublicEmbedConfigTokenGet: config,
    healthApiV1HealthGet: health,
}));

const token = "A".repeat(32);
const load = () => GET(new Request("https://example.test"), { params: Promise.resolve({ token }) });

afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    document.body.innerHTML = "";
    Reflect.deleteProperty(window, "DograhWidget");
});

it("renders closed, widget and unreachable links without call controls", async () => {
    for (const [result, status] of [
        [{ error: { detail: "Disabled" }, response: { status: 403 } }, 404],
        [{ data: { settings: { title: "widget" } } }, 404],
        [{ error: { detail: "Try again" }, response: { status: 500 } }, 503],
    ] as const) {
        config.mockResolvedValueOnce(result);
        const response = await load();
        expect(response.status).toBe(status);
        expect(await response.text()).not.toContain("dograh-widget");
    }
});

it("falls back to same-origin calls when the health lookup fails", async () => {
    health.mockClear();
    health.mockResolvedValueOnce({ error: { detail: "Try later" } });
    config.mockResolvedValueOnce({ data: { share_preview: { display_name: "Booking", description: "" } } });
    const response = await load();
    expect(health).toHaveBeenCalledOnce();
    expect(response.status).toBe(200);
    expect(await response.text()).toContain('data-api=""');
});

it("uses only the link's public copy on the page and in link preview metadata", async () => {
    const display_name = 'Booking & "hours" <test>';
    const description = 'Ask about "hours". <script>alert(1)</script> & more.';
    config.mockResolvedValueOnce({
        data: {
            share_preview: { display_name, description },
            shared_agent_name: "Private agent",
            settings: { name: "Private label", context: { company: "Private customer" } },
        },
    });
    const response = await load();
    const html = await response.text();
    expect(response.status).toBe(200);
    expect(html).not.toContain("Private");
    const doc = new DOMParser().parseFromString(html, "text/html");
    expect(doc.title).toBe(display_name + " · Dograh");
    expect(doc.querySelector("h1")?.textContent).toBe(display_name);
    expect(doc.querySelector("main p")?.textContent).toBe(description);
    expect(doc.querySelectorAll("script:not([src])")).toHaveLength(0);
    for (const selector of ['[property="og:title"]', '[name="twitter:title"]']) {
        expect(doc.querySelector(selector)?.getAttribute("content")).toBe(display_name);
    }
    for (const selector of ['[name="description"]', '[property="og:description"]', '[name="twitter:description"]']) {
        expect(doc.querySelector(selector)?.getAttribute("content")).toBe(description);
    }
});

it("does not fall back to a workspace name from an older server", async () => {
    config.mockResolvedValueOnce({ data: { shared_agent_name: "Private agent" } });
    const response = await load();
    expect(response.status).toBe(404);
    expect(await response.text()).not.toContain("Private agent");
});

async function startCall({ connect = true } = {}) {
    config.mockResolvedValueOnce({
        data: {
            share_preview: { display_name: "Front </script><script>desk</script>", description: "" },
            settings: { embedMode: "headless" },
            turn_enabled: false,
            workflow_id: 1,
            texts: {
                voiceConnectingText: "Connecting",
                voiceConnectingSubtext: "",
                voiceConnectedTitle: "Connected",
                voiceConnectedSubtext: "",
                voiceCallEndedTitle: "Ended",
                voiceCallEndedSubtext: "",
            },
        },
    });
    const response = await load();
    expect(response.headers.get("referrer-policy")).toBe("no-referrer");
    document.body.innerHTML = await response.text();
    expect(document.querySelector("h1")?.textContent).toBe("Front </script><script>desk</script>");
    const track = { enabled: true, stop: vi.fn() };
    const getUserMedia = vi.fn(async () => ({ getTracks: () => [track], getAudioTracks: () => [track] }));
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    const fetch = vi.fn(async () =>
        Response.json({ session_token: "session", workflow_run_id: 2, config: { workflow_id: 1 } }),
    );
    vi.stubGlobal("fetch", fetch);
    const send = vi.fn();
    const socket = { onopen: vi.fn(), onclose: vi.fn(), send, close: vi.fn() };
    vi.stubGlobal(
        "WebSocket",
        class {
            constructor() {
                queueMicrotask(() => socket.onopen());
                return socket;
            }
        },
    );
    const pc = {
        connectionState: "new",
        iceConnectionState: "new",
        addTrack: vi.fn(),
        createOffer: async () => ({ sdp: "offer" }),
        setLocalDescription: vi.fn(),
        close: vi.fn(),
        onconnectionstatechange: () => {},
        oniceconnectionstatechange: () => {},
    };
    vi.stubGlobal(
        "RTCPeerConnection",
        class {
            constructor() {
                return pc;
            }
        },
    );
    for (const file of ["dograh-widget", "share"]) window.eval(readFileSync(`public/embed/${file}.js`, "utf8"));
    const button = document.querySelector<HTMLButtonElement>("#call")!;
    await vi.waitFor(() => expect(button.disabled).toBe(false));
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
    button.click();
    await vi.waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(getUserMedia).toHaveBeenCalledOnce();
    expect(fetch).toHaveBeenCalledOnce();
    vi.useFakeTimers();
    if (connect) {
        pc.connectionState = "connected";
        pc.onconnectionstatechange();
        expect(button.textContent).toBe("End call");
    }
    return { button, pc, track, fetch, socket };
}

it("uses the headless voice widget only after a click and releases the microphone on hangup", async () => {
    const { button, pc, track } = await startCall();
    const mute = document.querySelector<HTMLButtonElement>("#mute")!;
    mute.click();
    expect(track.enabled).toBe(false);
    mute.click();
    expect(track.enabled).toBe(true);
    button.click();
    expect(pc.close).toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalled();
});

it("releases the microphone when signaling is lost before the call connects", async () => {
    const { button, pc, track, socket } = await startCall({ connect: false });
    socket.onclose(new CloseEvent("close", { code: 1006 }));
    expect(button.textContent).toBe("Try again");
    expect(track.stop).toHaveBeenCalledOnce();
    expect(pc.close).toHaveBeenCalledOnce();
});

it.each(["before", "after"])("keeps audio when signaling drops %s a peer interruption", async (order) => {
    const { button, pc, track, fetch, socket } = await startCall();
    const drop = () => socket.onclose(new CloseEvent("close", { code: 1006 }));
    if (order === "before") drop();
    pc.connectionState = "disconnected";
    pc.onconnectionstatechange();
    if (order === "after") drop();
    vi.advanceTimersByTime(7000);
    pc.connectionState = "connected";
    pc.onconnectionstatechange();
    vi.advanceTimersByTime(2000);
    expect(button.textContent).toBe("End call");
    expect(pc.close).not.toHaveBeenCalled();
    expect(track.stop).not.toHaveBeenCalled();
    expect(fetch).toHaveBeenCalledOnce();
    button.click();
    expect(pc.close).toHaveBeenCalledOnce();
    expect(track.stop).toHaveBeenCalledOnce();
});

it("still honors server hangup during recovery", async () => {
    const { button, pc, track, socket } = await startCall();
    pc.connectionState = "disconnected";
    pc.onconnectionstatechange();
    socket.onclose(new CloseEvent("close", { code: 1000, reason: "call ended" }));
    expect(track.stop).toHaveBeenCalledOnce();
    expect(pc.close).toHaveBeenCalledOnce();
    vi.advanceTimersByTime(9000);
    expect(button.textContent).toBe("Start call");
});

it("ends a disconnected call after eight seconds even with repeated state events", async () => {
    const { button, pc, track, socket } = await startCall();
    pc.iceConnectionState = "disconnected";
    pc.oniceconnectionstatechange();
    vi.advanceTimersByTime(5000);
    socket.onclose(new CloseEvent("close", { code: 1006 }));
    pc.connectionState = "disconnected";
    pc.onconnectionstatechange();
    vi.advanceTimersByTime(2999);
    expect(pc.close).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(pc.close).toHaveBeenCalledOnce();
    expect(track.stop).toHaveBeenCalledOnce();
    expect(button.textContent).toBe("Try again");
});

it.each(["hangup", "failed"])("stops immediately on %s during recovery", async (reason) => {
    const { button, pc, track } = await startCall();
    pc.connectionState = "disconnected";
    pc.onconnectionstatechange();
    if (reason === "hangup") {
        button.click();
    } else {
        pc.connectionState = "failed";
        pc.onconnectionstatechange();
    }
    expect(pc.close).toHaveBeenCalledOnce();
    expect(track.stop).toHaveBeenCalledOnce();
    vi.advanceTimersByTime(9000);
    expect(button.textContent).toBe(reason === "hangup" ? "Start call" : "Try again");
});

it("cancels a pending microphone prompt without reserving a call or holding the mic", async () => {
    config.mockResolvedValueOnce({
        data: {
            share_preview: { display_name: "Reception", description: "" },
            settings: { embedMode: "headless" },
            turn_enabled: false,
            texts: {
                voiceConnectingText: "Connecting",
                voiceConnectingSubtext: "Allow mic",
                voiceCallEndedTitle: "Ended",
                voiceCallEndedSubtext: "Goodbye",
            },
        },
    });
    document.body.innerHTML = await (await load()).text();
    const track = { stop: vi.fn() };
    let grant!: () => void;
    const getUserMedia = vi.fn(
        () =>
            new Promise((resolve) => {
                grant = () => resolve({ getTracks: () => [track] });
            }),
    );
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    for (const file of ["dograh-widget", "share"]) window.eval(readFileSync(`public/embed/${file}.js`, "utf8"));
    const button = document.querySelector<HTMLButtonElement>("#call")!;
    await vi.waitFor(() => expect(button.disabled).toBe(false));
    button.click();
    await vi.waitFor(() => expect(getUserMedia).toHaveBeenCalledOnce());
    expect(button.textContent).toBe("Cancel");
    button.click();
    grant();
    await vi.waitFor(() => expect(track.stop).toHaveBeenCalledOnce());
    expect(button.textContent).toBe("Start call");
    expect(fetch).not.toHaveBeenCalled();
});
