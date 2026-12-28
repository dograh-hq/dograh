import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useLatestReleaseVersion } from "./useLatestReleaseVersion";

const request = vi.fn();
const options = { enabled: true, edition: "community", apiVersion: "1.55.0" } as const;

beforeEach(() => {
    vi.stubGlobal("fetch", request);
    request.mockImplementation(async () => Response.json({ latest: "1.55.0", enterprise: "1.50.0" }));
});

afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.resetAllMocks();
    localStorage.clear();
});

it.each([
    ["1.55.0", "1.55.0", true, false],
    ["v1.9.0", "1.55.0", false, true],
    ["1.55.0", "1.54.0", false, true],
    ["1.56.0", "1.54.0", false, false],
    ["1.56.0", "1.56.0", false, false],
] as const)("checks both UI %s and API %s", async (ui, apiVersion, isLatest, isBehind) => {
    const { result } = renderHook(() => useLatestReleaseVersion(ui, { ...options, apiVersion }));
    await waitFor(() => expect(result.current).toEqual({ latest: "1.55.0", isLatest, isBehind }));
});

it("never treats a Community cache entry as confirmation of an Enterprise release", async () => {
    localStorage.setItem("dograh-latest-release", JSON.stringify({ tag: "1.35.0", fetchedAt: Date.now() }));
    const { result, rerender } = renderHook((edition: "community" | "enterprise") =>
        useLatestReleaseVersion("1.50.0", { ...options, apiVersion: "1.50.0", edition }), { initialProps: "community" as "community" | "enterprise" });
    await waitFor(() => expect(result.current.isBehind).toBe(true));
    rerender("enterprise");
    await waitFor(() => expect(result.current).toEqual({ latest: "1.50.0", isLatest: true, isBehind: false }));
    expect(request).toHaveBeenCalledTimes(2);
});

it("refreshes an open tab when the cache expires and clears stale badges on failure", async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useLatestReleaseVersion("1.55.0", options));
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(result.current.isLatest).toBe(true);
    request.mockRejectedValueOnce(new Error("offline"));
    await act(() => vi.advanceTimersByTimeAsync(6 * 60 * 60 * 1000));
    expect(result.current).toEqual({ latest: null, isLatest: false, isBehind: false });
    expect(request).toHaveBeenCalledTimes(2);
});

it("skips disabled checks, unknown editions, and unknown component versions", () => {
    renderHook(() => useLatestReleaseVersion("1.0.0", { ...options, enabled: false }));
    renderHook(() => useLatestReleaseVersion("1.0.0", { ...options, edition: undefined }));
    renderHook(() => useLatestReleaseVersion("1.0.0", { ...options, apiVersion: "unknown" }));
    renderHook(() => useLatestReleaseVersion("dev", options));
    expect(request).not.toHaveBeenCalled();
});
