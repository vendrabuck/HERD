import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";
import { beforeEach, describe, it, expect, vi } from "vitest";

import { ForkConflictDialog, HIDDEN_HOLDER_TEXT } from "@/components/topology-editor/ForkConflictDialog";
import { createQueryClient } from "@/lib/createQueryClient";
import { STRING_DETAIL_MAX_LENGTH } from "@/lib/errors";
import { useAuthStore } from "@/stores/authStore";
import type { ForkConflictDetail } from "@/types/reservation.types";
import { server } from "../mocks/server";

// The <dialog>-based Modal is opened by the setup.ts showModal stub, which sets
// the `open` attribute so its contents are in the accessibility tree.

const DETAIL: ForkConflictDetail = {
  message: "One or more ports are already claimed by another active reservation",
  conflicts: [
    { reservation_id: "res-aaaa1111", device_id: "dev-bbbb2222", port: "Ethernet1" },
    { reservation_id: "res-cccc3333", device_id: "dev-dddd4444", port: "Ethernet7" },
  ],
};

let batchBodies: string[][];
// The devices the batch read answers with, by id.
let batchNames: Record<string, string>;

function setRole(role: string) {
  useAuthStore.setState({
    user: { id: "me", role, username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

/** The port badge whose whole text is `text` (the port's name sits in a <bdi>). */
function portBadge(text: string) {
  return screen.getByText((_, el) => el?.tagName === "SPAN" && el.textContent === text);
}

function renderDialog(ui: ReactElement) {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  batchBodies = [];
  batchNames = {};
  setRole("admin");
  server.use(
    http.post("/api/inventory/devices/batch", async ({ request }) => {
      const { device_ids } = (await request.json()) as { device_ids: string[] };
      batchBodies.push(device_ids);
      return HttpResponse.json({
        items: device_ids
          .filter((id) => id in batchNames)
          .map((id) => ({ id, name: batchNames[id], template_name: "t" })),
      });
    }),
  );
});

describe("ForkConflictDialog", () => {
  it("renders the backend message and every blocking reservation, device, and port", async () => {
    renderDialog(<ForkConflictDialog open detail={DETAIL} onClose={vi.fn()} />);

    expect(
      screen.getByText("One or more ports are already claimed by another active reservation"),
    ).toBeInTheDocument();

    // Each conflict row surfaces its port, device, and holding reservation; for an
    // admin, a device the batch read does not name reads Unknown device (issue
    // #2141), never its id, and a holder the server did not name keeps its
    // short id.
    expect(portBadge("port Ethernet1")).toBeInTheDocument();
    expect(portBadge("port Ethernet7")).toBeInTheDocument();
    await waitFor(() => expect(batchBodies).toEqual([["dev-bbbb2222", "dev-dddd4444"]]));
    await waitFor(() => expect(screen.getAllByText("Unknown device")).toHaveLength(2));
    expect(document.body.textContent).not.toContain("dev-bbbb");
    expect(document.body.textContent).not.toContain("dev-dddd");
    expect(screen.getAllByTestId("conflict-holder").map((p) => p.textContent)).toEqual([
      "held by reservation res-aaaa",
      "held by reservation res-cccc",
    ]);
  });

  it("keeps-the-drawing guidance is shown so the user knows to rework", () => {
    renderDialog(<ForkConflictDialog open detail={DETAIL} onClose={vi.fn()} />);
    expect(screen.getByText(/Your drawing is kept on the canvas/)).toBeInTheDocument();
  });

  // Issue #1406: the narrower lets a body without `message` through, and a
  // string one may be blank or very long; the dialog's sentence is then its
  // own, or the server's cut to the shared detail bound.
  it.each([
    ["no message", undefined],
    ["a blank message", "   "],
  ])("shows its own sentence for %s", (_name, message) => {
    renderDialog(<ForkConflictDialog open detail={{ ...DETAIL, message }} onClose={vi.fn()} />);
    expect(
      screen.getByText("One or more ports are already claimed by another active reservation."),
    ).toBeInTheDocument();
    expect(portBadge("port Ethernet1")).toBeInTheDocument();
  });

  it("cuts a very long message to the shared detail bound", () => {
    const long = "x".repeat(STRING_DETAIL_MAX_LENGTH * 2);
    renderDialog(<ForkConflictDialog open detail={{ ...DETAIL, message: long }} onClose={vi.fn()} />);
    const shown = screen.getByText(/^x+\.\.\.$/).textContent ?? "";
    expect(shown).toHaveLength(STRING_DETAIL_MAX_LENGTH);
  });

  it("renders markup in the message as text, never as HTML", () => {
    const markup = '<img src="x" alt="injected"><b>bold</b>';
    const { container } = renderDialog(
      <ForkConflictDialog open detail={{ ...DETAIL, message: markup }} onClose={vi.fn()} />,
    );
    expect(screen.getByText(markup)).toBeInTheDocument();
    expect(container.ownerDocument.querySelector("img[alt='injected']")).toBeNull();
  });

  it("closes from the Back to editing button", () => {
    const onClose = vi.fn();
    renderDialog(<ForkConflictDialog open detail={DETAIL} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "Back to editing" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

// Issue #2068: each row names its device as the viewer can see it and its holder
// by owner and window where the server named them, in a fixed neutral form where
// it did not.
describe("ForkConflictDialog names the device and the holder (issue #2068)", () => {
  const START = "2026-12-14T09:00:00Z";
  const END = "2026-12-15T17:00:00Z";
  const window = `(${new Date(START).toLocaleString()} to ${new Date(END).toLocaleString()})`;
  const NAMED: ForkConflictDetail = {
    message: "x",
    conflicts: [
      {
        reservation_id: "7b20d4aa-0000-0000-0000-000000000001",
        device_id: "3f9a1c2e-0000-0000-0000-000000000001",
        port: "eth3",
        purpose: "Firmware soak",
        owner_name: "Pat Lee",
        start_time: START,
        end_time: END,
      },
      {
        reservation_id: "99990000-0000-0000-0000-000000000002",
        device_id: "5e5e5e5e-0000-0000-0000-000000000002",
        port: "eth9",
      },
    ],
  };

  function rows() {
    return screen.getAllByRole("listitem");
  }

  it("names the device and the owner with the window for a regular user, and says a hidden holder and device are not visible", async () => {
    setRole("user");
    batchNames = { "3f9a1c2e-0000-0000-0000-000000000001": "core-sw-2" };
    renderDialog(<ForkConflictDialog open detail={NAMED} onClose={vi.fn()} />);
    await waitFor(() => expect(within(rows()[0]).getByText("core-sw-2")).toBeInTheDocument());
    expect(within(rows()[1]).getByText("Hidden device")).toBeInTheDocument();
    expect(screen.getAllByTestId("conflict-holder").map((p) => p.textContent)).toEqual([
      `held by \u2068Firmware soak\u2069 (\u2068Pat Lee\u2069) ${window}`,
      "held by a reservation you cannot see",
    ]);
    expect(HIDDEN_HOLDER_TEXT).toBe("held by a reservation you cannot see");
    // A regular user is never shown a reservation's short id: nothing of theirs maps it.
    expect(document.body.textContent).not.toContain("7b20d4aa");
    expect(document.body.textContent).not.toContain("99990000");
    expect(document.body.textContent).not.toContain("5e5e5e5e");
  });

  it("names the owner and window with the short id for an admin, and says Unknown device for a device nothing names", async () => {
    setRole("admin");
    batchNames = { "3f9a1c2e-0000-0000-0000-000000000001": "core-sw-2" };
    renderDialog(<ForkConflictDialog open detail={NAMED} onClose={vi.fn()} />);
    await waitFor(() => expect(within(rows()[0]).getByText("core-sw-2")).toBeInTheDocument());
    expect(within(rows()[1]).getByText("Unknown device")).toBeInTheDocument();
    expect(screen.queryByText("Hidden device")).toBeNull();
    expect(document.body.textContent).not.toContain("5e5e5e5e");
    expect(screen.getAllByTestId("conflict-holder").map((p) => p.textContent)).toEqual([
      `held by \u2068Firmware soak\u2069 (\u2068Pat Lee\u2069) 7b20d4aa ${window}`,
      "held by reservation 99990000",
    ]);
  });

  it("says Loading name while the batch read is out and Unknown device after it failed, never the id, for a regular user too", async () => {
    setRole("user");
    server.use(
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        batchBodies.push(((await request.json()) as { device_ids: string[] }).device_ids);
        return HttpResponse.json({ detail: "Auth service unavailable" }, { status: 503 });
      }),
    );
    renderDialog(<ForkConflictDialog open detail={NAMED} onClose={vi.fn()} />);
    expect(within(rows()[0]).getByText("Loading name")).toBeInTheDocument();
    await waitFor(() => expect(batchBodies).toHaveLength(1));
    await waitFor(() => expect(within(rows()[0]).getByText("Unknown device")).toBeInTheDocument());
    expect(screen.queryByText("Hidden device")).toBeNull();
    expect(document.body.textContent).not.toContain("3f9a1c2e");
  });

  it("renders an owner name or a device name holding markup as text", async () => {
    setRole("user");
    batchNames = { "3f9a1c2e-0000-0000-0000-000000000001": "<b>sw</b>" };
    const marked: ForkConflictDetail = {
      conflicts: [
        { ...NAMED.conflicts[0], purpose: "<b>soak</b>", owner_name: '<img src="x" alt="owner">' },
      ],
    };
    const { container } = renderDialog(
      <ForkConflictDialog open detail={marked} onClose={vi.fn()} />,
    );
    expect(await screen.findByText("<b>sw</b>")).toBeInTheDocument();
    expect(screen.getByTestId("conflict-holder").textContent).toBe(
      `held by \u2068<b>soak</b>\u2069 (\u2068<img src="x" alt="owner">\u2069) ${window}`,
    );
    expect(container.ownerDocument.querySelector("img[alt='owner']")).toBeNull();
    expect(container.ownerDocument.querySelector("b")).toBeNull();
  });

  it.each([[""], ["   "]])(
    "treats an owner name of %j with no purpose as not named",
    async (blank) => {
      const unnamed: ForkConflictDetail = {
        conflicts: [{ ...NAMED.conflicts[0], purpose: blank, owner_name: blank }],
      };
      setRole("user");
      const user = renderDialog(<ForkConflictDialog open detail={unnamed} onClose={vi.fn()} />);
      expect(screen.getByTestId("conflict-holder").textContent).toBe(HIDDEN_HOLDER_TEXT);
      user.unmount();
      setRole("admin");
      renderDialog(<ForkConflictDialog open detail={unnamed} onClose={vi.fn()} />);
      expect(screen.getByTestId("conflict-holder").textContent).toBe("held by reservation 7b20d4aa");
    },
  );

  // Issue #2153: either one alone names the holder when the other is blank.
  it.each([
    [{ purpose: "Firmware soak", owner_name: "" }, "\u2068Firmware soak\u2069"],
    [{ purpose: null, owner_name: "Pat Lee" }, "a reservation of \u2068Pat Lee\u2069"],
    [{ purpose: undefined, owner_name: "Pat Lee" }, "a reservation of \u2068Pat Lee\u2069"],
  ])("names the holder by %j", (name, holder) => {
    setRole("user");
    const detail: ForkConflictDetail = { conflicts: [{ ...NAMED.conflicts[0], ...name }] };
    renderDialog(<ForkConflictDialog open detail={detail} onClose={vi.fn()} />);
    expect(screen.getByTestId("conflict-holder").textContent).toBe(`held by ${holder} ${window}`);
  });

  it("asks nothing while the dialog is closed", async () => {
    renderDialog(<ForkConflictDialog open={false} detail={NAMED} onClose={vi.fn()} />);
    await new Promise((r) => setTimeout(r, 50));
    expect(batchBodies).toEqual([]);
  });
});
