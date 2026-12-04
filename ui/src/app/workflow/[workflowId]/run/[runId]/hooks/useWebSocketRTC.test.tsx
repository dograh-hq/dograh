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
    vi.stubGlobal("WebSocket", class {
        onerror?: () => void;
        constructor(url: string) {
            urls.push(url);
            queueMicrotask(() => this.onerror?.());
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
});

it("shows a sign-in error when the session expires before validation", async () => {
    validate.mockResolvedValue({ response: { status: 401 }, error: { detail: "Unauthorized" } });
    const { result } = renderHook(() => useWebSocketRTC({ workflowId: 1, workflowRunId: 2, getAccessToken: vi.fn() }));
    await act(() => result.current.start());
    expect(result.current.permissionError).toMatch(/sign in again/i);
    expect(result.current.apiKeyModalOpen).toBe(false);
    expect(validateWorkflow).not.toHaveBeenCalled();
});
