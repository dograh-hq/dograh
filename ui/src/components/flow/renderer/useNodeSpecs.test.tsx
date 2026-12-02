import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { listNodeTypesApiV1NodeTypesGet } from "@/client/sdk.gen";

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ loading: false, user: { id: "user" } }) }));
vi.mock("@/client/sdk.gen", () => ({ listNodeTypesApiV1NodeTypesGet: vi.fn() }));

const catalog = {
    spec_version: "1.0.0",
    node_types: [],
    platform_variables: ["workflow_run_id"],
    pre_call_fetch_variables: ["agent_id", "workflow_run_id"],
};

// The catalog is cached in module scope, so each test loads a fresh module.
async function freshHook() {
    vi.resetModules();
    return (await import("./useNodeSpecs")).useNodeSpecs;
}

beforeEach(() => {
    vi.mocked(listNodeTypesApiV1NodeTypesGet).mockReset();
});

describe("useNodeSpecs", () => {
    it("shares one catalog request between components mounting together", async () => {
        let resolve!: (value: unknown) => void;
        vi.mocked(listNodeTypesApiV1NodeTypesGet).mockReturnValue(new Promise(r => { resolve = r; }) as never);
        const useNodeSpecs = await freshHook();

        const first = renderHook(useNodeSpecs);
        const second = renderHook(useNodeSpecs);
        resolve({ data: catalog });

        await waitFor(() => expect(first.result.current.loading).toBe(false));
        await waitFor(() => expect(second.result.current.loading).toBe(false));
        expect(listNodeTypesApiV1NodeTypesGet).toHaveBeenCalledOnce();
        expect(second.result.current.platformVariables).toEqual(["workflow_run_id"]);
        expect(second.result.current.preCallFetchVariables).toEqual(["agent_id", "workflow_run_id"]);
    });

    it("retries on the next mount after a failed request", async () => {
        vi.mocked(listNodeTypesApiV1NodeTypesGet)
            .mockRejectedValueOnce(new Error("offline"))
            .mockResolvedValueOnce({ data: catalog } as never);
        const useNodeSpecs = await freshHook();

        const failed = renderHook(useNodeSpecs);
        await waitFor(() => expect(failed.result.current.error).toBe("offline"));

        const retried = renderHook(useNodeSpecs);
        await waitFor(() => expect(retried.result.current.loading).toBe(false));
        expect(retried.result.current.error).toBeNull();
        expect(retried.result.current.platformVariables).toEqual(["workflow_run_id"]);
        expect(listNodeTypesApiV1NodeTypesGet).toHaveBeenCalledTimes(2);
    });
});
