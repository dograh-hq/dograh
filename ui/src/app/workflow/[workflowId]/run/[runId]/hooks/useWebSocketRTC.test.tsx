import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { useWebSocketRTC } from "./useWebSocketRTC";

const { validate, validateWorkflow } = vi.hoisted(() => ({
    validate: vi.fn(),
    validateWorkflow: vi.fn(),
}));
vi.mock("@/client/sdk.gen", () => ({
    validateUserConfigurationsApiV1UserConfigurationsUserValidateGet: validate,
    validateWorkflowApiV1WorkflowWorkflowIdValidatePost: validateWorkflow,
}));
vi.mock("@/client/client.gen", () => ({ client: { getConfig: () => ({ baseUrl: "https://test.example" }) } }));
vi.mock("@/context/AppConfigContext", () => ({ useAppConfig: () => ({ config: { turnEnabled: false } }) }));

afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

it("reads the current credential when opening signaling, even after the tab has been idle", async () => {
    let token = "first";
    const getAccessToken = vi.fn(async () => token);
    const urls: string[] = [];
    const send = vi.fn();
    vi.stubGlobal("navigator", { mediaDevices: {
        enumerateDevices: async () => [],
        getUserMedia: async () => ({ getTracks: () => [] }),
    } });
    const offer = { type: "offer", sdp: "test-sdp" };
    vi.stubGlobal("RTCPeerConnection", class {
        localDescription: typeof offer | null = null;
        addEventListener = vi.fn();
        createOffer = async () => offer;
        setLocalDescription = async (description: typeof offer) => { this.localDescription = description; };
        close = vi.fn();
    });
    vi.stubGlobal("WebSocket", class {
        static OPEN = 1;
        readyState = 1;
        onopen?: () => void;
        send = send;
        close = vi.fn();
        constructor(url: string) {
            urls.push(url);
            queueMicrotask(() => this.onopen?.());
        }
    });
    validate.mockResolvedValue({});
    validateWorkflow.mockResolvedValue({});
    const { result } = renderHook(() => useWebSocketRTC({ workflowId: 1, workflowRunId: 2, getAccessToken }));
    token = "renewed";
    await act(() => result.current.start());
    expect(validate).toHaveBeenCalledWith();
    expect(validateWorkflow).toHaveBeenCalledWith({ path: { workflow_id: 1 } });
    expect(urls).toEqual(["wss://test.example/api/v1/ws/signaling/1/2?token=renewed"]);
    expect(JSON.parse(send.mock.calls[0][0])).toMatchObject({
        type: "offer", payload: { workflow_id: 1, workflow_run_id: 2, sdp: offer.sdp },
    });
    expect(result.current.permissionError).toBeNull();
});

it("keeps the signaling URL and token out of the displayed connection error", async () => {
    validate.mockResolvedValue({});
    validateWorkflow.mockResolvedValue({});
    vi.stubGlobal("WebSocket", class {
        onerror?: () => void;
        constructor() { queueMicrotask(() => this.onerror?.()); }
    });
    const { result } = renderHook(() => useWebSocketRTC({
        workflowId: 1, workflowRunId: 2, getAccessToken: async () => "private-token",
    }));
    await act(() => result.current.start());
    expect(result.current.permissionError).toBe("WebSocket signaling connection failed");
});

it("shows a sign-in error when the session expires before validation", async () => {
    validate.mockResolvedValue({ response: { status: 401 }, error: { detail: "Unauthorized" } });
    const { result } = renderHook(() => useWebSocketRTC({ workflowId: 1, workflowRunId: 2, getAccessToken: vi.fn() }));
    await act(() => result.current.start());
    expect(result.current.permissionError).toMatch(/sign in again/i);
    expect(result.current.apiKeyModalOpen).toBe(false);
    expect(validateWorkflow).not.toHaveBeenCalled();
});
