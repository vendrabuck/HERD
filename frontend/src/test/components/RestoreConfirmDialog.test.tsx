import { cleanup, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  RestoreConfirmDialog,
  type BlockingReservation,
} from "@/components/topology-editor/RestoreConfirmDialog";
import { useAuthStore } from "@/stores/authStore";
import type { TopologyVersion } from "@/types/topology.types";

const VERSION: TopologyVersion = {
  id: "v-1",
  topology_id: "t-1",
  version_number: 3,
  name: "core lab",
  description: null,
  created_by: "u-1",
  author_name: "admin",
  created_at: "2026-01-01T00:00:00Z",
  restored_from_id: null,
};

function renderDialog(version: TopologyVersion) {
  return render(<RestoreConfirmDialog open version={version} onClose={vi.fn()} onConfirm={vi.fn()} />);
}

describe("RestoreConfirmDialog", () => {
  it("offers to restore the stored name, quoted, as the checkbox's name", () => {
    renderDialog(VERSION);
    expect(screen.getByRole("checkbox", { name: 'Also restore the topology name to "core lab"' })).not.toBeChecked();
  });

  it("holds a stored name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    renderDialog({ ...VERSION, name: "core\u2069\u202E lab\u2029\u2067x" });
    const label = screen.getByRole("checkbox").closest("label") as HTMLElement;
    const bdis = label.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe("core\u202E lab \u2067x\u2069");
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(label.textContent).toBe('Also restore the topology name to "core\u202E lab \u2067x\u2069"');
  });
});

// Issue #2153: a blocking reservation by purpose and owner where the server sent
// them, which it does only for one the viewer may see; never its whole id.
describe("RestoreConfirmDialog names the blocking reservations", () => {
  const BLOCKING: BlockingReservation[] = [
    { id: "7b20d4aa-0000-0000-0000-000000000001", status: "ACTIVE", purpose: "Core soak", owner_name: "alice" },
    { id: "99990000-0000-0000-0000-000000000002", status: "PENDING" },
  ];
  const TWINS: BlockingReservation[] = ["11111111", "22222222"].map((id) => ({
    id,
    status: "ACTIVE",
    purpose: "Core soak",
    owner_name: "alice",
  }));

  function rowsFor(role: string, blockingReservations = BLOCKING) {
    useAuthStore.setState({ user: { id: "me", role, username: "u", email: "u@example.com" } } as never);
    render(
      <RestoreConfirmDialog
        open
        version={VERSION}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        blockingReservations={blockingReservations}
      />,
    );
    return screen.getAllByRole("listitem").map((li) => li.textContent);
  }

  beforeEach(() => useAuthStore.setState({ user: null } as never));

  it("says another user's reservation to a regular user the server hid one from", () => {
    expect(rowsFor("user")).toEqual([
      "\u2068Core soak\u2069 (\u2068alice\u2069), ACTIVE",
      "another user's reservation, PENDING",
    ]);
    expect(document.body.textContent).not.toMatch(/7b20d4aa|99990000/);
  });

  it("says it of an entry that holds only a status, whoever reads", () => {
    const hidden = [{ status: "ACTIVE" }, { status: "PENDING" }];
    const said = ["another user's reservation, ACTIVE", "another user's reservation, PENDING"];
    expect(rowsFor("user", hidden)).toEqual(said);
    cleanup();
    expect(rowsFor("admin", hidden)).toEqual(said);
  });

  it("gives an admin the short id after the name, and alone without one", () => {
    expect(rowsFor("admin")).toEqual([
      "\u2068Core soak\u2069 (\u2068alice\u2069) 7b20d4aa, ACTIVE",
      "reservation 99990000, PENDING",
    ]);
  });

  it("tells an admin two bookings of one purpose, owner, and status apart, and nobody else by an id", () => {
    const name = "\u2068Core soak\u2069 (\u2068alice\u2069)";
    expect(rowsFor("admin", TWINS)).toEqual([`${name} 11111111, ACTIVE`, `${name} 22222222, ACTIVE`]);
    cleanup();
    expect(rowsFor("user", TWINS)).toEqual([`${name}, ACTIVE`, `${name}, ACTIVE`]);
  });
});
