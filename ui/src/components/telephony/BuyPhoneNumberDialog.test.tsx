import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { BuyPhoneNumberDialog } from "./BuyPhoneNumberDialog";

const mocks = vi.hoisted(() => ({
  search: vi.fn(),
  purchase: vi.fn(),
  auth: { getAccessToken: vi.fn(async () => "token") },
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
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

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
    onPurchased: vi.fn(),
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

    await waitFor(() => expect(props.onPurchased).toHaveBeenCalled());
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
    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));

    await waitFor(() => expect(props.onPurchased).toHaveBeenCalled());
    const [first, second] = mocks.purchase.mock.calls.map(
      ([options]) => options.body.idempotency_key,
    );
    expect(second).toBe(first);
  });

  it("shows why a purchase was refused", async () => {
    mocks.purchase.mockResolvedValue({
      error: { detail: "Add credits to buy this number." },
    });
    const props = renderDialog();
    await searchAndPick();

    fireEvent.click(screen.getByRole("button", { name: "Buy for 50 credits" }));

    expect((await screen.findByRole("alert")).textContent).toBe(
      "Add credits to buy this number.",
    );
    expect(props.onPurchased).not.toHaveBeenCalled();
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
    await waitFor(() => expect(props.onPurchased).toHaveBeenCalled());
    const [first, second] = mocks.purchase.mock.calls.map(([options]) => options.body.idempotency_key);
    expect(second).not.toBe(first);
  });

});

it("recovers a pending purchase after reload using its original key", async () => {
  localStorage.setItem("managed-number-purchase:70", JSON.stringify({ number: AVAILABLE, key: "original-purchase-key" }));
  mocks.purchase.mockResolvedValue({ data: { id: 1 } });
  renderDialog();
  fireEvent.click(await screen.findByRole("button", { name: "Buy for 50 credits" }));
  await waitFor(() => expect(mocks.purchase).toHaveBeenCalled());
  expect(mocks.purchase.mock.lastCall?.[0].body.idempotency_key).toBe("original-purchase-key");
  await waitFor(() => expect(localStorage.getItem("managed-number-purchase:70")).toBeNull());
});
