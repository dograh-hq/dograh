import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { ShareCardResponse } from "@/client/types.gen";

import { ShareCardDialog } from "./ShareCardDialog";

const api = vi.hoisted(() => ({ get: vi.fn(), create: vi.fn(), update: vi.fn(), off: vi.fn() }));
const copy = vi.hoisted(() => vi.fn());
vi.mock("@/lib/clipboard", () => ({ copyTextToClipboard: copy }));
const picture = vi.hoisted(() => vi.fn());
vi.mock("@/lib/shareCard/picture", () => ({ shareCardPicture: picture }));
vi.mock("@/client/sdk.gen", () => ({
    getShareCardApiV1WorkflowWorkflowIdShareCardGet: api.get,
    createShareCardApiV1WorkflowWorkflowIdShareCardPost: api.create,
    updateShareCardApiV1WorkflowWorkflowIdShareCardPatch: api.update,
    turnOffShareCardApiV1WorkflowWorkflowIdShareCardDelete: api.off,
}));

const card: ShareCardResponse = {
    token: "card_abc",
    status: "live",
    title: "Front desk",
    color: "#0f766e",
    colors: ["#0f766e", "#1d4ed8"],
    sharer: "",
    talks: 100,
    talks_used: 3,
    talks_limit: 100,
    expires_at: new Date(Date.now() + 7 * 24 * 60 * 60 * 1000 - 1000).toISOString(),
};

const open = (hasDraft = false) =>
    render(<ShareCardDialog open onOpenChange={() => {}} workflowId={7} hasDraft={hasDraft} />);

const dialog = (open: boolean) => <ShareCardDialog open={open} onOpenChange={() => {}} workflowId={7} hasDraft={false} />;
const sending = (body: object) => expect.objectContaining({ path: { workflow_id: 7 }, body });

/** Holds the next answer from `call` until it is given. */
function hold(call: typeof api.get) {
    let answer: (response: unknown) => void = () => {};
    call.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    return (response: unknown) => act(async () => answer(response));
}

afterEach(() => vi.unstubAllGlobals());

beforeEach(() => {
    vi.resetAllMocks();
    // As in a browser that only copies straight after a click
    copy.mockRejectedValue(new Error("not allowed"));
    api.get.mockResolvedValue({ data: card });
    api.create.mockResolvedValue({ data: card });
    api.update.mockImplementation(async ({ body }) => ({
        data: { ...card, ...body, talks_limit: body.talks ? card.talks_used + body.talks : card.talks_limit },
    }));
    api.off.mockResolvedValue({ data: { ...card, status: "off" } });
});

it("makes the card on open when the agent has none", async () => {
    api.get.mockResolvedValue({ data: null });
    open();
    expect(await screen.findByText(/^97 talks left · Ends in 7 days$/)).toBeTruthy();
    expect(api.create).toHaveBeenCalledOnce();
    expect(screen.getByRole("img", { name: "QR code" })).toBeTruthy();
});

it("copies the link on open, so sharing is just a paste", async () => {
    copy.mockResolvedValue(undefined);
    open();
    expect(await screen.findByRole("button", { name: "Link copied. Paste it in any chat" })).toBeTruthy();
    expect(copy).toHaveBeenCalledWith(`${window.location.origin}/a/card_abc`);
});

it("leaves copying to the button when the browser needs a click", async () => {
    open();
    const button = await screen.findByRole("button", { name: "Copy link" });
    copy.mockResolvedValue(undefined);
    fireEvent.click(button);
    expect(await screen.findByRole("button", { name: /^Link copied/ })).toBeTruthy();
});

it("does not turn a card back on just by opening the dialog", async () => {
    api.get.mockResolvedValue({ data: { ...card, status: "off" } });
    open();
    expect(await screen.findByText("This card is off. Nobody can use it.")).toBeTruthy();
    expect(api.create).not.toHaveBeenCalled();
    expect(copy).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Copy link" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /^Turn on/ }));
    expect(await screen.findByRole("button", { name: "Copy link" })).toBeTruthy();
});

it("saves a new name, and puts the old one back if it is cleared", async () => {
    open();
    const name = await screen.findByLabelText<HTMLInputElement>("Name on the card");
    fireEvent.change(name, { target: { value: "Bright Smile" } });
    fireEvent.blur(name);
    await waitFor(() =>
        expect(api.update).toHaveBeenCalledWith(sending({ title: "Bright Smile" })),
    );
    await waitFor(() => expect(name.value).toBe("Bright Smile"));
    fireEvent.change(name, { target: { value: "  " } });
    fireEvent.blur(name);
    await waitFor(() => expect(name.value).toBe("Bright Smile"));
    expect(api.update).toHaveBeenCalledOnce();
});

it("puts the sharer’s name on the card and saves it", async () => {
    open();
    const name = await screen.findByLabelText("Your name");
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    expect(screen.getByText("Rob shared this AI agent with you · 97 talks left")).toBeTruthy();
    await waitFor(() =>
        expect(api.update).toHaveBeenCalledWith(sending({ sharer: "Rob" })),
    );
});

it("takes any number of talks, digits only", async () => {
    open();
    const talks = await screen.findByLabelText<HTMLInputElement>("Number of talks");
    fireEvent.change(talks, { target: { value: "4a5.-" } });
    expect(talks.value).toBe("45");
    fireEvent.blur(talks);
    await waitFor(() => expect(api.update).toHaveBeenCalledWith(sending({ talks: 45 })));
    expect(await screen.findByText(/^45 talks left · Ends/)).toBeTruthy();
    expect(talks.value).toBe("45");

    // Nothing, zero or the same number must not reset the count.
    for (const value of ["", "0", "45"]) {
        fireEvent.change(talks, { target: { value } });
        fireEvent.blur(talks);
        await waitFor(() => expect(talks.value).toBe("45"));
    }
    expect(api.update).toHaveBeenCalledOnce();
});

it("keeps what was typed when closed with Escape", async () => {
    open();
    const name = await screen.findByLabelText("Your name");
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.keyDown(name, { key: "Escape" });
    await waitFor(() =>
        expect(api.update).toHaveBeenCalledWith(sending({ sharer: "Rob" })),
    );
});

it("says when phones or the published version will differ", async () => {
    open(true);
    expect((await screen.findByRole("note")).textContent).toContain("your computer only");
    expect(screen.getByText(/last published version/)).toBeTruthy();
});

it("offers another try when the card can’t be loaded", async () => {
    api.get.mockResolvedValueOnce({ error: { detail: "down" } });
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: "Copy link" })).toBeTruthy();
    expect(api.create).not.toHaveBeenCalled();
});

it("keeps what was typed when saving fails, so it can be tried again", async () => {
    open();
    const name = await screen.findByLabelText<HTMLInputElement>("Your name");
    api.update.mockResolvedValueOnce({ error: { detail: "down" } });
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    expect(name.value).toBe("Rob");
    await waitFor(() => {
        fireEvent.blur(name);
        expect(api.update).toHaveBeenCalledTimes(2);
    });
    expect(name.value).toBe("Rob");
});

it("sends changes one at a time, so an older answer can’t undo a newer one", async () => {
    open();
    const name = await screen.findByLabelText("Your name");
    let answer: (response: unknown) => void = () => {};
    api.update.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByRole("button", { name: "Use color #1d4ed8" }));
    expect(api.update).toHaveBeenCalledOnce();

    api.update.mockResolvedValueOnce({ data: { ...card, sharer: "Rob", color: "#1d4ed8" } });
    answer({ data: { ...card, sharer: "Rob" } });
    const blue = screen.getByRole("button", { name: "Use color #1d4ed8" });
    await waitFor(() => expect(blue.getAttribute("aria-pressed")).toBe("true"));
});

it("shows nothing from last time when it is opened again", async () => {
    const { rerender } = render(dialog(true));
    await screen.findByRole("button", { name: "Copy link" });
    rerender(dialog(false));
    api.get.mockReturnValue(new Promise(() => {}));
    rerender(dialog(true));
    expect(screen.getByLabelText("Making your card")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Copy link" })).toBeNull();
});

it("only shares a picture of what was saved", async () => {
    const share = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { share, canShare: () => true }));
    picture.mockResolvedValue(new File([], "card.png"));
    open();
    const name = await screen.findByLabelText("Your name");
    const button = screen.getByRole("button", { name: "Share" });

    api.update.mockResolvedValue({ error: { detail: "down" } });
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.click(button);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    await waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
    expect(picture).not.toHaveBeenCalled();
    expect(share).not.toHaveBeenCalled();

    // Clicking also leaves the field: one save, then the saved card is shared.
    const saved = { ...card, sharer: "Rob" };
    api.update.mockResolvedValue({ data: saved });
    fireEvent.blur(name);
    fireEvent.click(button);
    await waitFor(() => expect(share).toHaveBeenCalledOnce());
    expect(api.update).toHaveBeenCalledTimes(2);
    expect(picture).toHaveBeenCalledWith(saved, `${window.location.origin}/a/card_abc`);
});

it("saves a name put back to the old one while the first change was still saving", async () => {
    open();
    const name = await screen.findByLabelText<HTMLInputElement>("Your name");
    let answer: (response: unknown) => void = () => {};
    api.update.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    fireEvent.change(name, { target: { value: "" } });
    fireEvent.blur(name);

    answer({ data: { ...card, sharer: "Rob" } });
    await waitFor(() =>
        expect(api.update).toHaveBeenLastCalledWith(sending({ sharer: "" })),
    );
    await waitFor(() => expect(name.value).toBe(""));
});

it("still saves a waiting name when the dialog is reopened and the change before it fails", async () => {
    const { rerender } = render(dialog(true));
    const name = await screen.findByLabelText("Your name");
    let answer: (response: unknown) => void = () => {};
    api.update.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    fireEvent.click(screen.getByRole("button", { name: "Use color #1d4ed8" }));
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    rerender(dialog(false));
    rerender(dialog(true));
    api.get.mockResolvedValue({ data: { ...card, sharer: "Rob" } });

    answer({ error: { detail: "down" } });
    await waitFor(() =>
        expect(api.update).toHaveBeenLastCalledWith(sending({ sharer: "Rob" })),
    );
    expect((await screen.findByLabelText<HTMLInputElement>("Your name")).value).toBe("Rob");
});

it("keeps a reopened dialog empty until it has loaded, whatever else answers first", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
        const { rerender } = render(dialog(true));
        await screen.findByLabelText("Your name");
        const pending: ((response: unknown) => void)[] = [];
        api.get.mockReset();
        api.get.mockImplementation(() => new Promise((resolve) => pending.push(resolve)));

        // A slow refresh is never joined by a second one, so they can't answer out of order.
        await act(() => vi.advanceTimersByTimeAsync(20_000));
        expect(pending).toHaveLength(1);
        rerender(dialog(false));
        rerender(dialog(true));
        await waitFor(() => expect(pending).toHaveLength(2));

        await act(async () => pending[0]({ data: { ...card, talks_used: 50 } }));
        expect(screen.queryByLabelText("Your name")).toBeNull();
        expect(screen.getByLabelText("Making your card")).toBeTruthy();

        await act(async () => pending[1]({ data: card }));
        expect(await screen.findByText(/^97 talks left · Ends/)).toBeTruthy();
    } finally {
        vi.useRealTimers();
    }
});

it("shares the card with every change made before the click", async () => {
    const share = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { share, canShare: () => true }));
    picture.mockResolvedValue(new File([], "card.png"));
    open();
    const name = await screen.findByLabelText("Your name");
    const saveName = hold(api.update);
    // The link can change too, when a teammate has replaced the card.
    const newest = { ...card, token: "card_new", sharer: "Rob", color: "#1d4ed8" };
    api.update.mockResolvedValueOnce({ data: newest });
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    fireEvent.click(screen.getByRole("button", { name: "Use color #1d4ed8" }));
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    await saveName({ data: { ...card, sharer: "Rob" } });
    await waitFor(() => expect(share).toHaveBeenCalledOnce());
    expect(picture).toHaveBeenCalledWith(newest, `${window.location.origin}/a/card_new`);
    expect(api.update).toHaveBeenCalledTimes(2);
});

it("keeps a name that could not be saved when the dialog is reopened", async () => {
    const { rerender } = render(dialog(true));
    const name = await screen.findByLabelText("Your name");
    api.update.mockResolvedValueOnce({ error: { detail: "down" } });
    fireEvent.change(name, { target: { value: "Rob" } });
    fireEvent.blur(name);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    rerender(dialog(false));
    rerender(dialog(true));
    const again = await screen.findByLabelText<HTMLInputElement>("Your name");
    expect(again.value).toBe("Rob");
    fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
    await waitFor(() => expect(api.update).toHaveBeenLastCalledWith(sending({ sharer: "Rob" })));
});

it("shows the card a waiting change returned when the reload after it fails", async () => {
    const { rerender } = render(dialog(true));
    await screen.findByLabelText("Your name");
    const saveColor = hold(api.update);
    fireEvent.click(screen.getByRole("button", { name: "Use color #1d4ed8" }));
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    rerender(dialog(false));
    rerender(dialog(true));
    api.get.mockResolvedValue({ error: { detail: "down" } });
    await saveColor({ data: { ...card, color: "#1d4ed8" } });
    const blue = await screen.findByRole("button", { name: "Use color #1d4ed8" });
    expect(blue.getAttribute("aria-pressed")).toBe("true");

    // With nothing saved meanwhile, a failed load says so.
    rerender(dialog(false));
    rerender(dialog(true));
    expect(await screen.findByRole("button", { name: /try again/i })).toBeTruthy();
});

it("does not bring an ended card back by saving a number typed before it ended", async () => {
    open();
    const talks = await screen.findByLabelText("Number of talks");
    const saveColor = hold(api.update);
    fireEvent.click(screen.getByRole("button", { name: "Use color #1d4ed8" }));
    fireEvent.change(talks, { target: { value: "45" } });
    fireEvent.blur(talks);
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    await saveColor({ data: { ...card, status: "used_up", talks_used: 100 } });
    expect(await screen.findByText("This card has used all its talks.")).toBeTruthy();
    expect(api.update).toHaveBeenCalledOnce();
});

it("keeps a number typed before the card ended and saves it once the card is renewed", async () => {
    const { rerender } = render(dialog(true));
    const talks = await screen.findByLabelText("Number of talks");
    const ended = { ...card, status: "used_up" as const, talks_used: 100 };
    const saveColor = hold(api.update);
    fireEvent.click(screen.getByRole("button", { name: "Use color #1d4ed8" }));
    fireEvent.change(talks, { target: { value: "45" } });
    await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
    await saveColor({ data: ended });
    await screen.findByText("This card has used all its talks.");
    api.get.mockResolvedValue({ data: ended });
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    await act(async () => {});
    rerender(dialog(false));
    rerender(dialog(true));

    api.create.mockResolvedValue({ data: card });
    fireEvent.click(await screen.findByRole("button", { name: /^Renew/ }));
    const again = await screen.findByLabelText<HTMLInputElement>("Number of talks");
    expect(again.value).toBe("45");
    expect(api.update).toHaveBeenCalledOnce();
    fireEvent.blur(again);
    await waitFor(() => expect(api.update).toHaveBeenLastCalledWith(sending({ talks: 45 })));
});
