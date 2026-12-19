import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { BuyPhoneNumberDialog, reconcilePendingPurchase } from "./BuyPhoneNumberDialog";
import { formatCredits, rentalLabel } from "./rentedPhoneNumber";

const mocks = vi.hoisted(() => ({
  search: vi.fn(),
  purchase: vi.fn(),
  auth: { user: { id: "test-user" }, loading: false },
}));

vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

vi.mock("@/lib/auth", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/client/sdk.gen", () => ({
  searchAvailablePhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdAvailablePhoneNumbersGet:
    mocks.search,
  purchasePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPurchasePost:
    mocks.purchase,
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() } }));

const AVAILABLE = {
  number: "+14155550100",
  country_iso: "US",
  number_type: "local",
  region: "California",
  city: "San Francisco",
  rate_center: null,
  monthly_price_credits: "50.0000",
};

function renderDialog(overrides: Partial<Parameters<typeof BuyPhoneNumberDialog>[0]> = {}) {
  const props = {
    open: true,
    onOpenChange: vi.fn(),
    configId: 70,
    onRefresh: vi.fn(),
    ...overrides,
  };
  render(<BuyPhoneNumberDialog {...props} />);
  return props;
}

async function searchAndPick() {
  fireEvent.change(screen.getByLabelText("Area code (optional)"), {
    target: { value: "4a15" },
  });
  fireEvent.click(screen.getByRole("button", { name: /Search/ }));
  fireEvent.click(await screen.findByRole("button", { name: /\+14155550100/ }));
}

describe("BuyPhoneNumberDialog", () => {
  beforeEach(() => {
    localStorage.clear();
    mocks.search.mockReset().mockResolvedValue({ data: { numbers: [AVAILABLE] } });
    mocks.purchase.mockReset();
  });

  it("searches US local numbers by area code and shows their monthly price", async () => {
    renderDialog();

    await searchAndPick();

    expect(mocks.search).toHaveBeenCalledWith(
      expect.objectContaining({
        path: { config_id: 70 },
        // Non-digits are dropped as they are typed.
        query: { country_iso: "US", number_type: "local", pattern: "415" },
      }),
    );
    expect(screen.getByText("San Francisco, California")).toBeTruthy();
    expect(screen.getByText("50 credits/month")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Buy for 50 credits" })).toBeTruthy();
  });

  it("buys the chosen number and hands control back", async () => {
    mocks.purchase.mockResolvedValue({ data: { id: 1 } });
    const props = renderDialog();
    await searchAndPick();

    fireEvent.change(screen.getByLabelText("Label (optional)"), {
      target: { value: "Sales" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));

    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    const body = mocks.purchase.mock.calls[0][0].body;
    expect(body.number).toBe("+14155550100");
    expect(body.label).toBe("Sales");
    expect(body.idempotency_key).toMatch(/.{8,}/);
    expect(props.onOpenChange).toHaveBeenCalledWith(false);
  });

  it("retries with the same key, so a lost response can't buy twice", async () => {
    mocks.purchase
      .mockRejectedValueOnce(new Error("network"))
      .mockResolvedValueOnce({ data: { id: 1 } });
    const props = renderDialog();
    await searchAndPick();

    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));
    expect(await screen.findByRole("alert")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry purchase" }));

    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    const [first, second] = mocks.purchase.mock.calls.map(
      ([options]) => options.body.idempotency_key,
    );
    expect(second).toBe(first);
  });

  it.each([
    { response: { status: 503 }, error: { detail: "Unavailable" } },
    { response: { status: 502 }, error: "" },
    { response: { status: 409 }, error: { detail: { error: "purchase_in_progress", message: "Still working" } } },
  ])("keeps the pending number and key when the result is uncertain ($response.status)", async (failure) => {
    mocks.search.mockResolvedValue({ data: { numbers: [
      AVAILABLE, { ...AVAILABLE, number: "+14155550199" },
    ] } });
    mocks.purchase.mockResolvedValueOnce(failure).mockResolvedValueOnce({ data: { id: 1 } });
    const props = renderDialog();
    await searchAndPick();
    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));
    await screen.findByRole("alert");
    const pending = localStorage.getItem("managed-number-purchase:70");
    expect(pending).toBeTruthy();
    const search = screen.getByRole("button", { name: "Search" });
    const other = screen.getByRole("button", { name: /14155550199/ });
    expect(search.hasAttribute("disabled")).toBe(true);
    expect(other.hasAttribute("disabled")).toBe(true);
    fireEvent.submit(search.closest("form")!);
    fireEvent.click(other);
    expect(mocks.search).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem("managed-number-purchase:70")).toBe(pending);
    fireEvent.click(screen.getByRole("button", { name: "Retry purchase" }));
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    expect(mocks.purchase.mock.calls[1][0].body).toEqual(mocks.purchase.mock.calls[0][0].body);
  });

  it("does not overwrite a pending purchase saved by a different tab", async () => {
    renderDialog();
    await searchAndPick();
    const saved = JSON.stringify({
      number: { ...AVAILABLE, number: "+14155550199" },
      key: "another-tab-key",
    });
    localStorage.setItem("managed-number-purchase:70", saved);
    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));
    expect(mocks.purchase).not.toHaveBeenCalled();
    expect(localStorage.getItem("managed-number-purchase:70")).toBe(saved);
    expect(screen.getByText(/Purchase pending for \+14155550199/)).toBeTruthy();
  });

  it("retries a server reservation even if local storage was lost", async () => {
    mocks.purchase.mockResolvedValue({ data: { id: 1 } });
    const props = renderDialog({ retryOnly: true, reservation: {
      address: AVAILABLE.number, label: "Sales",
      extra_metadata: { provider: { rental: {
        status: "purchasing", idempotency_key: "server-purchase-key",
      } } },
    } });
    expect(screen.queryByRole("button", { name: "Search" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry purchase" }));
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    expect(mocks.purchase.mock.calls[0][0].body).toEqual({
      number: AVAILABLE.number, idempotency_key: "server-purchase-key", label: "Sales",
    });
  });

  it("only retires an expired browser attempt after the server clears it", () => {
    const key = "managed-number-purchase:70";
    const attemptedAt = Date.now();
    const saved = JSON.stringify({ number: AVAILABLE, key: "attempt-1", attemptedAt });
    localStorage.setItem(key, saved);
    reconcilePendingPurchase(70, [], attemptedAt + 30_000);
    expect(localStorage.getItem(key)).toBe(saved);
    reconcilePendingPurchase(70, [], attemptedAt + 16 * 60_000);
    expect(localStorage.getItem(key)).toBeNull();
  });

  it("shows why a purchase was refused", async () => {
    mocks.purchase.mockResolvedValue({
      response: { status: 402 },
      error: { detail: "Add credits to buy this number." },
    });
    const props = renderDialog();
    await searchAndPick();

    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));

    expect((await screen.findByRole("alert")).textContent).toBe(
      "Add credits to buy this number.",
    );
    expect(props.onRefresh).not.toHaveBeenCalled();
    expect(localStorage.getItem("managed-number-purchase:70")).toBeNull();
    expect(screen.getByRole("button", { name: "Search" }).hasAttribute("disabled")).toBe(false);
  });
  it("starts a new attempt only after a confirmed failed purchase", async () => {
    mocks.purchase.mockResolvedValueOnce({error: {detail: {
      error: "purchase_failed", message: "Plivo declined: account verification required. Credits refunded.",
    }}}).mockResolvedValueOnce({data: {id: 1}});
    const props = renderDialog();
    await searchAndPick();
    fireEvent.click(screen.getByRole("button", {name: "Buy for 50 credits"}));
    expect((await screen.findByRole("alert")).textContent).toContain("account verification required");
    expect(localStorage.getItem("managed-number-purchase:70")).toBeNull();
    fireEvent.click(screen.getByRole("button", {name: "Buy for 50 credits"}));
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    const [first, second] = mocks.purchase.mock.calls.map(([options]) => options.body.idempotency_key);
    expect(second).not.toBe(first);
  });

});

it("recovers a pending purchase after reload using its original key", async () => {
  localStorage.setItem("managed-number-purchase:70", JSON.stringify({ number: AVAILABLE, key: "original-purchase-key" }));
  mocks.purchase.mockResolvedValue({ data: { id: 1 } });
  renderDialog();
  fireEvent.click(await screen.findByRole("button", { name: "Retry purchase" }));
  await waitFor(() => expect(mocks.purchase).toHaveBeenCalled());
  expect(mocks.purchase.mock.lastCall?.[0].body.idempotency_key).toBe("original-purchase-key");
  await waitFor(() => expect(localStorage.getItem("managed-number-purchase:70")).toBeNull());
});

it.each([undefined, null, "", "   "])("does not show a missing price as free (%s)", (price) => {
  expect(formatCredits(price)).toBe("");
  expect(rentalLabel({ rental_id: "r", status: "active", monthly_price_credits: price })).toBe("Bought");
  expect(formatCredits("0.0000")).toBe("0");
});
