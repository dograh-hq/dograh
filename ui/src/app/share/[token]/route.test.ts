import { readFileSync } from "node:fs";

import { afterEach, expect, it, vi } from "vitest";

import { GET } from "./route";

const config = vi.hoisted(() => vi.fn());
vi.mock("@/client/sdk.gen", () => ({
    getEmbedConfigApiV1PublicEmbedConfigTokenGet: config,
    healthApiV1HealthGet: vi.fn(async () => ({ data: { tunnel_url: "https://example.test" } })),
}));

const token = "A".repeat(32);
const load = () => GET(new Request("https://example.test"), { params: Promise.resolve({ token }) });

afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    document.body.innerHTML = "";
    Reflect.deleteProperty(window, "DograhWidget");
});

it("renders closed, widget and unreachable links without call controls", async () => {
    for (const [result, status] of [
        [{ response: { status: 403 } }, 404],
        [{ data: { settings: { title: "widget" } } }, 404],
        [{ response: { status: 500 } }, 503],
    ] as const) {
        config.mockResolvedValueOnce(result);
        const response = await load();
        expect(response.status).toBe(status);
        expect(await response.text()).not.toContain("dograh-widget");
    }
});

it("uses the headless voice widget only after a click and releases the microphone on hangup", async () => {
    config.mockResolvedValueOnce({
        data: {
            shared_agent_name: "Front </script><script>desk</script>",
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
    vi.stubGlobal(
        "WebSocket",
        class {
            onopen?: () => void;
            constructor() {
                queueMicrotask(() => this.onopen?.());
            }
            send = send;
            close = vi.fn();
        },
    );
    const pc = {
        connectionState: "new",
        addTrack: vi.fn(),
        createOffer: async () => ({ sdp: "offer" }),
        setLocalDescription: vi.fn(),
        close: vi.fn(),
        onconnectionstatechange: () => {},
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
    pc.connectionState = "connected";
    pc.onconnectionstatechange();
    expect(button.textContent).toBe("End call");
    const mute = document.querySelector<HTMLButtonElement>("#mute")!;
    mute.click();
    expect(track.enabled).toBe(false);
    mute.click();
    expect(track.enabled).toBe(true);
    button.click();
    expect(pc.close).toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalled();
});

it("cancels a pending microphone prompt without reserving a call or holding the mic", async () => {
    config.mockResolvedValueOnce({
        data: {
            shared_agent_name: "Reception",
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
