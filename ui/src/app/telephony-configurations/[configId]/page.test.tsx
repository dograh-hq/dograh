import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";

import TelephonyConfigurationDetailPage from "./page";

const mocks = vi.hoisted(() => ({
  auth: { user: { id: 1 }, loading: false, getAccessToken: vi.fn() },
  can: vi.fn(),
  config: vi.fn(),
  numbers: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useParams: () => ({ configId: "70" }),
  useRouter: () => ({}),
}));
vi.mock("@/lib/auth", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => ({ can: mocks.can }) }));
vi.mock("@/context/AppConfigContext", () => ({ useAppConfig: () => ({}) }));
vi.mock("@/context/OrgConfigContext", () => ({ useOrgConfig: () => ({}) }));
vi.mock("@/hooks/useOrganizationTimezone", () => ({ useOrganizationTimezone: () => "UTC" }));
vi.mock("@/components/layout/PageShell", () => ({
  PageShell: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
vi.mock("@/components/telephony/ConfigFormDialog", () => ({ ConfigFormDialog: () => null }));
vi.mock("@/components/telephony/PhoneNumberDialog", () => ({ PhoneNumberDialog: () => null }));
vi.mock("@/client/sdk.gen", () => ({
  getTelephonyConfigurationByIdApiV1OrganizationsTelephonyConfigsConfigIdGet: mocks.config,
  listPhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersGet: mocks.numbers,
}));

it.each([
  { manage: false, pending: false },
  { manage: false, pending: true },
  { manage: true, pending: false },
  { manage: true, pending: true },
])("gates purchases and recovery by telephony permission ($manage, pending=$pending)", async ({
  manage, pending,
}) => {
  mocks.can.mockImplementation((permission: string) => manage && permission === "telephony.manage");
  mocks.config.mockResolvedValue({ data: {
    id: 70, name: "Managed account", provider: "plivo",
    updated_at: "2026-01-01T00:00:00Z", can_buy_phone_numbers: !pending,
  } });
  mocks.numbers.mockResolvedValue({ data: {
    phone_numbers: pending ? [{
      id: 1, address: "+14155550100", address_type: "pstn",
      extra_metadata: { provider: { rental: { status: "purchasing", idempotency_key: "attempt-1" } } },
    }] : [],
  } });

  render(<TelephonyConfigurationDetailPage />);
  await screen.findByText("Managed account");
  const control = screen.queryByRole("button", { name: pending ? "Retry purchase" : "Buy number" });
  expect(Boolean(control)).toBe(manage);
  if (manage && !pending) {
    fireEvent.click(control!);
    const dialog = within(await screen.findByRole("alertdialog"));
    expect(dialog.getByText("Phone number rentals are coming soon.")).toBeTruthy();
    fireEvent.click(dialog.getByRole("button", { name: "Got it" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
  }
  if (!manage && !pending) {
    expect(screen.getByText(/Ask a workspace admin to add one/)).toBeTruthy();
    expect(screen.queryByText(/coming soon/i)).toBeNull();
  }
  if (!manage) {
    expect(screen.queryByRole("button", { name: "Release" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add phone number" })).toBeNull();
  }
});

it.each([false, true])("shows trunk and number actions only to managers (manage=%s)", async (manage) => {
  mocks.can.mockImplementation((permission: string) => manage && permission === "telephony.manage");
  mocks.config.mockResolvedValue({
    data: {
      id: 70,
      name: "Phone service",
      provider: "cloudonix",
      updated_at: "2026-01-01T00:00:00Z",
      supports_trunks: true,
      trunks: [{ id: 7, name: "india-carrier", enabled: true }],
    },
  });
  mocks.numbers.mockResolvedValue({
    data: {
      phone_numbers: [{
        id: 4, address: "+919000000001", address_type: "pstn", telephony_trunk_id: 7,
      }],
    },
  });
  render(<TelephonyConfigurationDetailPage />);
  await screen.findByText("Outbound trunks");
  expect(screen.getAllByText("+919000000001")).toHaveLength(2);
  for (const name of [
    "Add trunk", "Add number", "Edit trunk india-carrier", "Delete trunk india-carrier",
    "Edit +919000000001",
  ]) {
    expect(Boolean(screen.queryByRole("button", { name })), name).toBe(manage);
  }
});
