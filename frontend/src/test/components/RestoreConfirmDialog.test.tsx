import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { RestoreConfirmDialog } from "@/components/topology-editor/RestoreConfirmDialog";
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
