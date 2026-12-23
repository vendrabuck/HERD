import { render, screen, fireEvent, within } from "@testing-library/react";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({ default: { error: toastError, success: vi.fn() } }));

import { ForkHistoryPanel } from "@/components/topology-editor/ForkHistoryPanel";
import type { UseForkVersionPreviewResult } from "@/hooks/useForkVersionPreview";
import type { ForkCanvasDiff } from "@/lib/forkDiff";
import type { ForkVersionSummary } from "@/types/reservation.types";

// The <dialog>-based ConfirmDialog is opened by these showModal/close stubs
// (same pattern as ForkConflictDialog.test.tsx).
beforeAll(() => {
  HTMLDialogElement.prototype.showModal = function showModal() {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close = function close() {
    this.removeAttribute("open");
  };
});

const V1: ForkVersionSummary = {
  id: "v1",
  fork_id: "f1",
  version_number: 1,
  restored_from_id: null,
  created_at: "2026-08-01T00:00:00Z",
};
const V2_RESTORED: ForkVersionSummary = {
  id: "v2",
  fork_id: "f1",
  version_number: 2,
  restored_from_id: "v1",
  created_at: "2026-08-02T00:00:00Z",
};

function makePreview(overrides: Partial<UseForkVersionPreviewResult> = {}): UseForkVersionPreviewResult {
  return {
    mode: "idle",
    isActive: false,
    keptDraft: null,
    previewVersion: null,
    previewLoading: false,
    startPreview: vi.fn(),
    diffBase: null,
    diffCompareLabel: null,
    diffLoading: false,
    diffResult: null,
    startDiff: vi.fn(),
    exit: vi.fn(),
    restoreVersion: vi.fn().mockResolvedValue(undefined),
    isRestoring: false,
    unsettledRestore: null,
    ...overrides,
  };
}

beforeEach(() => {
  toastError.mockClear();
});

/** The text of each line under the diff list headed `heading`. */
function diffLines(heading: string): string[] {
  const list = screen.getByText(heading).nextElementSibling as HTMLElement;
  return Array.from(list.querySelectorAll("li"), (li) => li.textContent ?? "");
}

describe("ForkHistoryPanel", () => {
  it("shows the restored marker on a version carrying restored_from_id", () => {
    render(
      <ForkHistoryPanel
        versions={[V1, V2_RESTORED]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={makePreview()}
        onClose={vi.fn()}
      />,
    );
    // v1 has no marker; only v2 (restored_from_id set) does.
    const restoreMarkers = screen.getAllByText("restore");
    expect(restoreMarkers).toHaveLength(1);
  });

  it("shows a draft-restored chip derived from draft_restored_from_id, not a new version row", () => {
    // Contract (revised 2026-08-28): restore appends no fork_versions row, so
    // the version list is unchanged; only the fork's draft_restored_from_id
    // (echoed here as the prop) signals the pending, unsaved restore.
    render(
      <ForkHistoryPanel
        versions={[V1, V2_RESTORED]}
        isActiveReservation={false}
        draftRestoredFromId={V1.id}
        preview={makePreview()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("Draft restored from version 1 (unsaved)")).toBeInTheDocument();
    // Still exactly two version rows (both from fixtures, none synthesized).
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(screen.getByText("v2")).toBeInTheDocument();
  });

  it("shows no draft-restored chip when draft_restored_from_id is null", () => {
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={makePreview()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.queryByText(/Draft restored from/)).not.toBeInTheDocument();
  });

  it("renders Restore only for an ACTIVE reservation", () => {
    const { rerender } = render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={makePreview()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Restore" })).not.toBeInTheDocument();

    rerender(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation
        draftRestoredFromId={null}
        preview={makePreview()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "Restore" })).toBeInTheDocument();
  });

  it("Preview calls preview.startPreview with the clicked version", () => {
    const preview = makePreview();
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(preview.startPreview).toHaveBeenCalledWith(V1);
  });

  it("Diff opens a compare-target picker and calls startDiff with the chosen target", () => {
    const preview = makePreview();
    render(
      <ForkHistoryPanel
        versions={[V1, V2_RESTORED]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Diff" })[0]);
    // Default target is "current draft"; Compare fires startDiff against it.
    fireEvent.click(screen.getByRole("button", { name: "Compare" }));
    expect(preview.startDiff).toHaveBeenCalledWith(V1, { kind: "current" });
  });

  it("Diff against a specific version passes that version as the compare target", () => {
    const preview = makePreview();
    render(
      <ForkHistoryPanel
        versions={[V1, V2_RESTORED]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Diff" })[0]);
    fireEvent.change(screen.getByLabelText("Diff v1 against"), { target: { value: V2_RESTORED.id } });
    fireEvent.click(screen.getByRole("button", { name: "Compare" }));
    expect(preview.startDiff).toHaveBeenCalledWith(V1, { kind: "version", version: V2_RESTORED });
  });

  it("renders the added/removed lists from a resolved diff result", () => {
    const diffResult: ForkCanvasDiff = {
      addedNodes: [
        {
          id: "n2",
          type: "deviceNode",
          position: { x: 0, y: 0 },
          data: { device: { id: "d2", name: "leaf-2" }, label: "leaf-2", topologyType: "PHYSICAL" },
        },
      ] as unknown as ForkCanvasDiff["addedNodes"],
      removedNodes: [],
      addedEdges: [
        {
          id: "e1",
          source: "n1",
          target: "n2",
          data: { layer: "L1", source_port_name: "et1", target_port_name: "et2" },
        },
      ] as unknown as ForkCanvasDiff["addedEdges"],
      removedEdges: [],
      routingChangedNodes: [],
    };
    const preview = makePreview({
      mode: "diff",
      diffBase: V1,
      diffCompareLabel: "current draft",
      diffResult,
    });
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("Added devices (1)")).toBeInTheDocument();
    expect(screen.getByText("leaf-2")).toBeInTheDocument();
    expect(screen.getByText("Added connections (1)")).toBeInTheDocument();
    expect(diffLines("Added connections (1)")).toEqual(["L1: et1 - et2"]);
    expect(screen.queryByText(/Removed devices/)).not.toBeInTheDocument();
  });

  // ADR 0014 phase 2 (issue #34) review fix F12: a render test for the
  // "Routing changed on <device>: +A routes, -B routes" line, which had no
  // direct coverage (only forkDiff.ts's own unit tests covered the numbers
  // that feed it).
  it("renders the routing-changed line with the device's label and the added/removed counts", () => {
    const diffResult: ForkCanvasDiff = {
      addedNodes: [],
      removedNodes: [],
      addedEdges: [],
      removedEdges: [],
      routingChangedNodes: [
        {
          node: {
            id: "n1",
            type: "deviceNode",
            position: { x: 0, y: 0 },
            data: { device: { id: "d1", name: "core-sw-1" }, label: "core-sw-1", topologyType: "PHYSICAL" },
          },
          added: 2,
          removed: 1,
        },
      ] as unknown as ForkCanvasDiff["routingChangedNodes"],
    };
    const preview = makePreview({
      mode: "diff",
      diffBase: V1,
      diffCompareLabel: "current draft",
      diffResult,
    });
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("Routing changed (1)")).toBeInTheDocument();
    expect(diffLines("Routing changed (1)")).toEqual(["Routing changed on core-sw-1: +2 routes, -1 routes"]);
  });

  it("holds a port or device name with a stray U+2069, an open isolate, and a separator in its <bdi>, each line around it exact (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const diffResult: ForkCanvasDiff = {
      addedNodes: [],
      removedNodes: [],
      addedEdges: [
        { id: "e1", source: "n1", target: "n2", data: { layer: "L1", source_port_name: "et\u2069\u202E1", target_port_name: "et\u2029\u2067x" } },
      ] as unknown as ForkCanvasDiff["addedEdges"],
      removedEdges: [
        { id: "e2", source: "n1", target: "n2", data: { layer: "L2", source_port_name: "p\u2069\u202E1" } },
        { id: "e3", source: "n1", target: "n2", data: { layer: "L2" } },
      ] as unknown as ForkCanvasDiff["removedEdges"],
      routingChangedNodes: [
        {
          node: { id: "n1", type: "deviceNode", position: { x: 0, y: 0 }, data: { label: "sw\u2069\u202E-1\u2029\u2067x" } },
          added: 1,
          removed: 0,
        },
      ] as unknown as ForkCanvasDiff["routingChangedNodes"],
    };
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={makePreview({ mode: "diff", diffBase: V1, diffCompareLabel: "current draft", diffResult })}
        onClose={vi.fn()}
      />,
    );
    expect(diffLines("Added connections (1)")).toEqual(["L1: et\u202E1 - et \u2067x\u2069"]);
    expect(diffLines("Removed connections (2)")).toEqual(["L2: p\u202E1", "L2: unnamed ports"]);
    expect(diffLines("Routing changed (1)")).toEqual(["Routing changed on sw\u202E-1 \u2067x\u2069: +1 routes, -0 routes"]);
    const bdis = Array.from(document.querySelectorAll("li bdi"));
    expect(bdis.map((b) => b.textContent)).toEqual(["et\u202E1", "et \u2067x\u2069", "p\u202E1", "sw\u202E-1 \u2067x\u2069"]);
    bdis.forEach((b) => expect(b).toHaveClass("[overflow-wrap:anywhere]"));
  });

  it("reads 'unnamed ports' for a line whose port names are both null or both absent, with no isolate (issue #1854)", () => {
    const diffResult: ForkCanvasDiff = {
      addedNodes: [],
      removedNodes: [],
      addedEdges: [
        { id: "e1", source: "n1", target: "n2", data: { layer: "L2", source_port_name: null, target_port_name: null } },
        { id: "e2", source: "n1", target: "n2", data: { layer: "L1", source_port_name: undefined, target_port_name: undefined } },
        { id: "e3", source: "n1", target: "n2", data: { layer: "L3", source_port_name: null, target_port_name: "et9" } },
      ] as unknown as ForkCanvasDiff["addedEdges"],
      removedEdges: [],
      routingChangedNodes: [],
    };
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={makePreview({ mode: "diff", diffBase: V1, diffCompareLabel: "current draft", diffResult })}
        onClose={vi.fn()}
      />,
    );
    expect(diffLines("Added connections (3)")).toEqual(["L2: unnamed ports", "L1: unnamed ports", "L3: et9"]);
    expect(Array.from(document.querySelectorAll("li bdi")).map((b) => b.textContent)).toEqual(["et9"]);
  });

  it("Restore opens a confirm dialog and only calls restoreVersion after confirming", () => {
    const preview = makePreview();
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(preview.restoreVersion).not.toHaveBeenCalled();
    expect(screen.getByText(/Nothing is wired until you click Commit to reservation/)).toBeInTheDocument();

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Restore v1?")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    expect(preview.restoreVersion).toHaveBeenCalledWith(V1);
  });

  it("while a Commit is out Restore says why, keeps focus, and does nothing, its open confirmation included (issue #2289)", () => {
    const reason = "Not available while a Commit is under way. Restore once it has ended.";
    const preview = makePreview();
    const panel = (isCommitting: boolean) => (
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation
        draftRestoredFromId={null}
        preview={preview}
        isCommitting={isCommitting}
        onClose={vi.fn()}
      />
    );
    const { rerender } = render(panel(true));
    const restore = screen.getByRole("button", { name: "Restore" });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveAccessibleDescription(reason);
    expect(restore).toHaveAttribute("title", reason);
    restore.focus();
    fireEvent.click(restore);
    expect(restore).toHaveFocus();
    expect(screen.queryByRole("dialog")).toBeNull();
    // Reading a version sends nothing, so it stays available.
    expect(screen.getByRole("button", { name: "Preview" })).toBeEnabled();

    rerender(panel(false));
    expect(restore).not.toHaveAttribute("aria-disabled");
    expect(restore).not.toHaveAttribute("title");
    fireEvent.click(restore);
    const dialog = screen.getByRole("dialog");
    const confirm = within(dialog).getByRole("button", { name: "Restore" });
    expect(dialog).not.toHaveTextContent(reason);
    rerender(panel(true));
    expect(dialog).toHaveTextContent(reason);
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(preview.restoreVersion).not.toHaveBeenCalled();
    rerender(panel(false));
    fireEvent.click(confirm);
    expect(preview.restoreVersion).toHaveBeenCalledWith(V1);
  });

  it("Restore cancel does not call restoreVersion", () => {
    const preview = makePreview();
    render(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(preview.restoreVersion).not.toHaveBeenCalled();
  });

  it("Compare against a picked version that has since disappeared from versions shows an error instead of throwing", () => {
    const preview = makePreview();
    const { rerender } = render(
      <ForkHistoryPanel
        versions={[V1, V2_RESTORED]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Diff" })[0]);
    fireEvent.change(screen.getByLabelText("Diff v1 against"), { target: { value: V2_RESTORED.id } });

    // The picked target (v2) drops out of the versions list before Compare
    // is clicked, e.g. a stale render racing a fresh versions prop.
    rerender(
      <ForkHistoryPanel
        versions={[V1]}
        isActiveReservation={false}
        draftRestoredFromId={null}
        preview={preview}
        onClose={vi.fn()}
      />,
    );

    expect(() => fireEvent.click(screen.getByRole("button", { name: "Compare" }))).not.toThrow();
    expect(toastError).toHaveBeenCalledWith("That version is no longer available");
    expect(preview.startDiff).not.toHaveBeenCalled();
  });
});
