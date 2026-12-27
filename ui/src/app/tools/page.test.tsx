import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Suspense, use, useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ToolsPage from "./page";

const { auth, createTool, push } = vi.hoisted(() => ({
    auth: { user: { id: "user" }, loading: false, getAccessToken: vi.fn(), redirectToLogin: vi.fn() },
    createTool: vi.fn(),
    push: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({ useAuth: () => auth }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/client/sdk.gen", () => ({
    listToolsApiV1ToolsGet: async () => ({ data: [] }),
    createToolApiV1ToolsPost: createTool,
}));

async function openDialog(page = <ToolsPage />) {
    render(page);
    fireEvent.click(await screen.findByRole("button", { name: "Create Your First Tool" }));
    const dialog = within(screen.getByRole("dialog"));
    fireEvent.change(dialog.getByLabelText("Tool Name"), { target: { value: "Get order" } });
    return dialog;
}

describe("HTTP API tool creation", () => {
    beforeEach(() => {
        vi.resetAllMocks();
        createTool.mockResolvedValue({ data: { tool_uuid: "order-tool" } });
    });

    it.each([
        ["", "URL is required"],
        ["   ", "URL is required"],
        ["orders.example.com", "Invalid URL format. Must start with http:// or https://"],
    ])("rejects %j before sending a create request", async (url, error) => {
        const dialog = await openDialog();
        fireEvent.change(dialog.getByLabelText("API URL"), { target: { value: url } });
        fireEvent.click(dialog.getByRole("button", { name: "Create Tool" }));
        expect(dialog.getByText(error)).toBeDefined();
        expect(createTool).not.toHaveBeenCalled();
    });

    it("includes the trimmed URL template in the initial request and opens the editor", async () => {
        const dialog = await openDialog();
        const url = "https://api.example.com/orders/{{order_id}}";
        fireEvent.change(dialog.getByLabelText("API URL"), { target: { value: `  ${url}  ` } });
        fireEvent.click(dialog.getByRole("button", { name: "Create Tool" }));
        await waitFor(() => expect(push).toHaveBeenCalledWith("/tools/order-tool"));
        expect(createTool).toHaveBeenCalledOnce();
        expect(createTool.mock.calls[0][0].body).toMatchObject({
            category: "http_api",
            definition: { type: "http_api", config: { method: "POST", url } },
        });
    });

    it("shows progress and prevents duplicate submissions until the editor opens", async () => {
        const creation = Promise.withResolvers<{ data: { tool_uuid: string } }>();
        const editor = Promise.withResolvers<string>();
        createTool.mockReturnValueOnce(creation.promise);

        function Router() {
            const [opening, setOpening] = useState(false);
            push.mockImplementation(() => setOpening(true));
            return opening ? use(editor.promise) : <ToolsPage />;
        }

        const dialog = await openDialog(<Suspense fallback="Loading"><Router /></Suspense>);
        fireEvent.change(dialog.getByLabelText("API URL"), { target: { value: "https://api.example.com" } });
        fireEvent.click(dialog.getByRole("button", { name: "Create Tool" }));
        const button = dialog.getByRole<HTMLButtonElement>("button", { name: "Creating tool…" });
        expect(button.disabled).toBe(true);
        fireEvent.click(button);

        await act(async () => creation.resolve({ data: { tool_uuid: "order-tool" } }));
        expect(dialog.getByRole<HTMLButtonElement>("button", { name: "Opening editor…" }).disabled).toBe(true);
        expect(createTool).toHaveBeenCalledOnce();

        await act(async () => editor.resolve("Tool editor"));
        expect(screen.getByText("Tool editor")).toBeDefined();
        expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("preserves the URL and allows retry after a failed request", async () => {
        createTool.mockResolvedValueOnce({ error: { detail: "Could not resolve the hostname" } });
        const dialog = await openDialog();
        const url = "https://api.example.com";
        fireEvent.change(dialog.getByLabelText("API URL"), { target: { value: url } });
        fireEvent.click(dialog.getByRole("button", { name: "Create Tool" }));
        expect((await dialog.findByRole("alert")).textContent).toBe("Could not resolve the hostname");
        expect(dialog.getByDisplayValue(url)).toBeDefined();
        fireEvent.click(dialog.getByRole("button", { name: "Create Tool" }));
        await waitFor(() => expect(push).toHaveBeenCalledWith("/tools/order-tool"));
    });
});
