import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, within, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";
import {
  SOURCE_DEVICE,
  TARGET_DEVICE,
  OTHER_DEVICE,
  SOURCE_PORTS,
  TARGET_PORTS,
  connectionFixture,
  wholeText,
} from "../fixtures/wiringFixtures";
import type { Connection } from "@/types/connection.types";

// ADR 0019 BB-PROT-6: a port at an end of a shared connection is shown as
// backbone and can never be an end of a drawn link, for every role. The
// client learns it from the connections answer every role already gets for a
// device it can see (each connection carries `sharing`), so these tests run
// the real hooks against that answer, once per role.

const AUTH_STATE = {
  user: { id: "1", role: "user", username: "u", email: "u@b.c" },
  accessToken: "t",
  refreshToken: null,
  clearAuth: () => {},
  setTokens: () => {},
};
vi.mock("@/stores/authStore", () => {
  const useAuthStore = (sel: (s: unknown) => unknown) => sel(AUTH_STATE);
  useAuthStore.getState = () => AUTH_STATE;
  useAuthStore.setState = () => {};
  return { useAuthStore };
});

import { server } from "../mocks/server";
import { WiringDialog } from "@/components/topology-editor/WiringDialog";
import { QuickConnectPopover } from "@/components/topology-editor/QuickConnectPopover";
import { ElementAttachDialog } from "@/components/topology-editor/ElementAttachDialog";
import { computeBackboneNames } from "@/components/topology-editor/wiring/portAvailability";

function shared(c: Connection): Connection {
  return { ...c, sharing: "shared" };
}

// eth2 on the source and 0/0/3 on the target end shared trunks; eth3 has an
// exclusive cable, so only the shared ends are backbone.
const SOURCE_CONNS = [
  shared(connectionFixture("c1", SOURCE_DEVICE, "eth2", OTHER_DEVICE, "x1")),
  connectionFixture("c3", SOURCE_DEVICE, "eth3", OTHER_DEVICE, "x3"),
];
const TARGET_CONNS = [shared(connectionFixture("c2", OTHER_DEVICE, "y1", TARGET_DEVICE, "0/0/3"))];

function serveLab() {
  server.use(
    http.get("/api/inventory/devices/:id/ports", ({ params }) =>
      HttpResponse.json(
        params.id === SOURCE_DEVICE ? SOURCE_PORTS : params.id === TARGET_DEVICE ? TARGET_PORTS : [],
      ),
    ),
    http.get("/api/cabling/connections", ({ request }) => {
      const deviceId = new URL(request.url).searchParams.get("device_id");
      const items =
        deviceId === SOURCE_DEVICE ? SOURCE_CONNS : deviceId === TARGET_DEVICE ? TARGET_CONNS : [];
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 });
    }),
  );
}

function withClient(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

function clickRow(row: HTMLElement) {
  fireEvent.mouseDown(row, { clientX: 0, clientY: 0 });
  fireEvent.mouseUp(row, { clientX: 0, clientY: 0 });
  fireEvent.click(row);
}

const ROLES = ["user", "admin", "superadmin"] as const;

describe("computeBackboneNames", () => {
  it("names only the ports of this device that end a shared connection, both ends of a loopback", () => {
    const loop = shared(connectionFixture("l", SOURCE_DEVICE, "p1", SOURCE_DEVICE, "p2"));
    const names = computeBackboneNames([...SOURCE_CONNS, loop], SOURCE_DEVICE);
    expect([...names].sort()).toEqual(["eth2", "p1", "p2"]);
    expect(computeBackboneNames(SOURCE_CONNS, OTHER_DEVICE)).toEqual(new Set(["x1"]));
    expect(computeBackboneNames([], SOURCE_DEVICE).size).toBe(0);
  });
});

describe.each(ROLES)("backbone ports for the %s role", (role) => {
  beforeEach(() => {
    AUTH_STATE.user = { ...AUTH_STATE.user, role };
    serveLab();
  });

  it("the wiring dialog tags a shared port backbone and never pairs it, by click, drag, or 1:1", async () => {
    const onConfirm = vi.fn();
    withClient(
      <WiringDialog
        open
        sourceDeviceId={SOURCE_DEVICE}
        sourceDeviceName="sw-a"
        sourceTopologyType="PHYSICAL"
        targetDeviceId={TARGET_DEVICE}
        targetDeviceName="sw-b"
        targetTopologyType="PHYSICAL"
        defaultLayer="L2"
        onConfirm={onConfirm}
        onCancel={vi.fn()}
      />,
    );
    await waitFor(() =>
      expect(screen.getByTestId("port-row-sp2")).toHaveAttribute("data-status", "backbone"),
    );
    const eth2 = screen.getByTestId("port-row-sp2");
    expect(within(eth2).getByText("backbone")).toBeInTheDocument();
    expect(eth2).toHaveAttribute("aria-disabled", "true");
    expect(eth2).toHaveAttribute("tabindex", "-1");
    expect(eth2).toHaveAttribute(
      "title",
      "A backbone port: a shared link between switches uses it, so no drawn link can end on it",
    );
    expect(screen.getByTestId("port-row-tp3")).toHaveAttribute("data-status", "backbone");
    // An exclusive cable is not backbone.
    expect(screen.getByTestId("port-row-sp3")).toHaveAttribute("data-status", "free");

    // A click says why and arms nothing.
    clickRow(eth2);
    expect(
      screen.getByText(
        wholeText(
          "p",
          "eth2 is a backbone port: a shared link between switches uses it, so a drawn link cannot end on it",
        ),
      ),
    ).toBeInTheDocument();
    expect(eth2).toHaveAttribute("aria-pressed", "false");

    // Armed on a free port, a click on a backbone port completes nothing.
    clickRow(screen.getByTestId("port-row-sp1"));
    clickRow(screen.getByTestId("port-row-tp3"));
    // A drag from a free port onto a backbone port completes nothing.
    const tp1 = screen.getByTestId("port-row-tp1");
    fireEvent.mouseDown(screen.getByTestId("port-row-sp3"), { clientX: 0, clientY: 0 });
    fireEvent.mouseMove(window, { clientX: 50, clientY: 50 });
    fireEvent.mouseUp(screen.getByTestId("port-row-tp3"), { clientX: 50, clientY: 50 });
    expect(screen.getByTestId("port-row-tp3")).toHaveAttribute("data-status", "backbone");

    // 1:1 pairs only the free ports: eth1 and eth3 with 0/0/1 and 0/0/2.
    fireEvent.click(screen.getByRole("button", { name: /Connect 1:1 in order/ }));
    expect(tp1).toHaveAttribute("data-status", "session-wired");
    fireEvent.click(screen.getByRole("button", { name: /^Connect 2 lines$|^Add 2/ }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    const lines = onConfirm.mock.calls[0][0] as { sourcePortName: string; targetPortName: string }[];
    expect(lines.map((l) => [l.sourcePortName, l.targetPortName])).toEqual([
      ["eth1", "0/0/1"],
      ["eth3", "0/0/2"],
    ]);
  });

  it("the quick connect lists a shared port as backbone, disabled, and never connects it", async () => {
    const onConfirm = vi.fn();
    withClient(
      <QuickConnectPopover
        open
        sourceDeviceId={SOURCE_DEVICE}
        sourceDeviceName="sw-a"
        targetDeviceId={TARGET_DEVICE}
        targetDeviceName="sw-b"
        defaultLayer="L2"
        onConfirm={onConfirm}
        onCancel={vi.fn()}
        onEscalate={vi.fn()}
      />,
    );
    const option = await screen.findByRole("option", { name: "\u2068eth2\u2069 (backbone)", hidden: true });
    expect(option).toBeDisabled();
    expect(screen.getByRole("option", { name: "\u20680/0/3\u2069 (backbone)", hidden: true })).toBeDisabled();
    expect(screen.getByRole("option", { name: "\u2068eth3\u2069", hidden: true })).not.toBeDisabled();

    const [sourceSelect, targetSelect] = screen.getAllByRole("combobox");
    await waitFor(() => expect(sourceSelect).not.toBeDisabled());
    fireEvent.change(sourceSelect, { target: { value: "sp2" } });
    fireEvent.change(targetSelect, { target: { value: "tp1" } });
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
    fireEvent.change(sourceSelect, { target: { value: "sp1" } });
    expect(screen.getByRole("button", { name: "Connect" })).not.toBeDisabled();
  });

  it("the element attach dialog tags a shared port backbone and never selects it", async () => {
    const onConfirm = vi.fn();
    withClient(
      <ElementAttachDialog
        open
        deviceId={SOURCE_DEVICE}
        deviceName="sw-a"
        deviceTopologyType="PHYSICAL"
        elementLabel="Internet"
        elementType="internet"
        onConfirm={onConfirm}
        onCancel={vi.fn()}
      />,
    );
    await waitFor(() =>
      expect(screen.getByTestId("port-row-sp2")).toHaveAttribute("data-status", "backbone"),
    );
    clickRow(screen.getByTestId("port-row-sp2"));
    expect(screen.getByTestId("port-row-sp2")).toHaveAttribute("data-status", "backbone");
    expect(screen.getByRole("button", { name: "Attach" })).toBeDisabled();
  });
});
