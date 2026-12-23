/**
 * The device information panel, through its real device-groups hook and MSW, so
 * the panel is judged by what the by-device lookup answered (issue #2192).
 */
import { http, HttpResponse, type JsonBodyType } from "msw";
import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";
import { server } from "../mocks/server";

vi.mock("@/api/health", () => ({
  useDeviceHealth: () => ({
    data: {
      device_id: "device-1",
      last_polled_at: null,
      last_status: "UNKNOWN",
      last_run_id: null,
      consecutive_failures: 0,
      next_poll_at: null,
    },
    isLoading: false,
  }),
}));

import { DeviceInfoPanel } from "@/components/inventory/DeviceInfoPanel";
import type { Device } from "@/types/device.types";

const BASE_DEVICE: Device = {
  id: "device-1",
  name: "ex-01",
  template_id: "tmpl-1",
  template_name: "EX2200",
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
  field_data: {},
  exclusive: true,
  created_at: "2026-01-15T00:00:00Z",
  updated_at: "2026-02-20T00:00:00Z",
  created_by: "user-1",
  created_by_name: "alice",
  modified_by: "user-2",
  modified_by_name: "bob",
} as Device;

const GROUPS_PATH = "/api/inventory/device-groups/device/device-1";

const LAB_GROUPS = [
  {
    id: "dg-1",
    name: "Santa Clara Lab",
    user_groups: [
      { user_group_id: "ug-1", user_group_name: "SCLAB Tier 1" },
      { user_group_id: "ug-2", user_group_name: "Lab Admins" },
    ],
  },
];

const FAILED_TEXT = "Could not load this device's groups. auth service unavailable";
const RETRY_NAME = "Retry loading this device's groups";

/** The next answers of the by-device lookup: a body, or a 503 with a detail. */
function answerGroups(body: JsonBodyType) {
  server.use(http.get(GROUPS_PATH, () => HttpResponse.json(body)));
}
function failGroups() {
  server.use(
    http.get(GROUPS_PATH, () =>
      HttpResponse.json({ detail: "auth service unavailable" }, { status: 503 }),
    ),
  );
}

function renderPanel(device: Device = BASE_DEVICE) {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <DeviceInfoPanel device={device} />
    </QueryClientProvider>,
  );
  return client;
}

describe("DeviceInfoPanel", () => {
  beforeEach(() => {
    answerGroups([]);
  });

  it("renders audit names", () => {
    renderPanel();
    expect(screen.getByText("alice")).toBeInTheDocument();
    expect(screen.getByText("bob")).toBeInTheDocument();
    expect(screen.getByText("Created by:")).toBeInTheDocument();
    expect(screen.getByText("Modified by:")).toBeInTheDocument();
  });

  it("shows 'Unknown' when audit names are missing", () => {
    renderPanel({ ...BASE_DEVICE, created_by_name: null, modified_by_name: null } as Device);
    // Scope to <dd> elements: audit fallback rendering uses a description list,
    // so the health-badge "Unknown" (a <span>) does not match.
    const auditUnknown = screen
      .getAllByText("Unknown")
      .filter((el) => el.tagName === "DD");
    expect(auditUnknown).toHaveLength(2);
  });

  it("renders dates section with Created and Modified labels", () => {
    renderPanel();
    expect(screen.getByText("Dates")).toBeInTheDocument();
    expect(screen.getByText("Created:")).toBeInTheDocument();
    expect(screen.getByText("Modified:")).toBeInTheDocument();
  });

  it("shows hardware identity chip when template vendor and model are set", () => {
    renderPanel({
      ...BASE_DEVICE,
      template_vendor: "Cisco",
      template_model: "Catalyst 9300",
    } as Device);
    expect(screen.getByText("Hardware")).toBeInTheDocument();
    expect(screen.getByText("Cisco, Catalyst 9300")).toBeInTheDocument();
  });

  it("hides hardware identity chip when vendor is 'unknown'", () => {
    renderPanel({
      ...BASE_DEVICE,
      template_vendor: "unknown",
      template_model: "unknown",
    } as Device);
    expect(screen.queryByText("Hardware")).not.toBeInTheDocument();
  });

  it("hides hardware identity chip when vendor and model are null", () => {
    renderPanel({
      ...BASE_DEVICE,
      template_vendor: null,
      template_model: null,
    } as Device);
    expect(screen.queryByText("Hardware")).not.toBeInTheDocument();
  });
});

// Issue #2192 (INV-GRP-21): `None` is said only on a successful answer that is
// an empty list; `loadState` decides, and `LoadError` is what a failed read shows.
describe("DeviceInfoPanel device groups", () => {
  it("shows Loading... and never None while the first read is out", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(GROUPS_PATH, async () => {
        await held;
        return HttpResponse.json([]);
      }),
    );
    renderPanel();
    expect(screen.getByText("Loading...")).toBeInTheDocument();
    expect(screen.queryByText("None")).not.toBeInTheDocument();
    release();
    expect(await screen.findByText("None")).toBeInTheDocument();
    expect(screen.queryByText("Loading...")).not.toBeInTheDocument();
  });

  it("shows the load error with Retry, and never None, when the read failed", async () => {
    failGroups();
    renderPanel();
    await waitFor(() => expect(screen.queryByText("Loading...")).not.toBeInTheDocument());
    expect(screen.queryByText("None")).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(FAILED_TEXT);
    expect(screen.getByRole("alert")).toHaveClass("[overflow-wrap:anywhere]");
    expect(screen.getByRole("button", { name: RETRY_NAME })).toBeInTheDocument();
    // The rest of the panel does not depend on this read.
    expect(screen.getByText("alice")).toBeInTheDocument();
  });

  it("reads again on Retry and shows the groups once the read succeeds", async () => {
    failGroups();
    renderPanel();
    const retry = await screen.findByRole("button", { name: RETRY_NAME });
    answerGroups(LAB_GROUPS);
    fireEvent.click(retry);
    expect(await screen.findByText("Santa Clara Lab")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("None")).not.toBeInTheDocument();
  });

  it("shows None, and no error, when the answer is an empty list", async () => {
    answerGroups([]);
    renderPanel();
    expect(await screen.findByText("None")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("renders group memberships with nested user group names", async () => {
    answerGroups(LAB_GROUPS);
    renderPanel();
    expect(await screen.findByText("Santa Clara Lab")).toBeInTheDocument();
    expect(screen.getByText("SCLAB Tier 1")).toBeInTheDocument();
    expect(screen.getByText("Lab Admins")).toBeInTheDocument();
    expect(screen.queryByText("None")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it.each([
    ["an object with an items list", { items: [] }],
    ["an empty object", {}],
    ["null", null],
    ["a number", 0],
  ])("shows the load error, never None, when the answer is %s", async (_shape, body) => {
    answerGroups(body);
    renderPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load this device's groups. The server's answer could not be read.",
    );
    expect(screen.queryByText("None")).not.toBeInTheDocument();
    answerGroups([]);
    fireEvent.click(screen.getByRole("button", { name: RETRY_NAME }));
    expect(await screen.findByText("None")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows one error strip, and no refresh notice, when the Retry of an unreadable answer fails", async () => {
    answerGroups({});
    renderPanel();
    const retry = await screen.findByRole("button", { name: RETRY_NAME });

    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(GROUPS_PATH, async () => {
        await held;
        return HttpResponse.json({ detail: "auth service unavailable" }, { status: 503 });
      }),
    );
    fireEvent.click(retry);
    expect(await screen.findByRole("button", { name: "Retrying..." })).toBeInTheDocument();
    release();

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(FAILED_TEXT));
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText("None")).not.toBeInTheDocument();
  });

  it.each([
    ["groups", LAB_GROUPS, "Santa Clara Lab"],
    ["an empty answer", [], "None"],
  ])("keeps %s under a refresh notice when a later read fails", async (_what, body, shown) => {
    answerGroups(body);
    const client = renderPanel();
    expect(await screen.findByText(shown)).toBeInTheDocument();

    failGroups();
    await act(async () => {
      await client.refetchQueries();
    });
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Could not refresh this device's groups. auth service unavailable",
    );
    expect(screen.getByRole("status")).toHaveClass("[overflow-wrap:anywhere]");
    expect(screen.getByText(shown)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    answerGroups(body);
    fireEvent.click(screen.getByRole("button", { name: RETRY_NAME }));
    await waitFor(() => expect(screen.queryByRole("status")).not.toBeInTheDocument());
    expect(screen.getByText(shown)).toBeInTheDocument();
  });

  it("says Deleted group, with the id in the tooltip only, for a group auth no longer lists (issue #2152)", async () => {
    answerGroups([
      {
        id: "dg-1",
        name: "Plano Lab",
        user_groups: [{ user_group_id: "abcdef0123456789", user_group_name: null }],
      },
    ]);
    renderPanel();
    expect(await screen.findByText("Deleted group")).toHaveAttribute(
      "title",
      "Group id abcdef0123456789",
    );
    expect(screen.queryByText(/abcdef/)).not.toBeInTheDocument();
  });
});
