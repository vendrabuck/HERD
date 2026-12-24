import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

import { COMMIT_HOLDS_CANVAS_TEXT, LiveEditBar } from "@/components/topology-editor/LiveEditBar";

function makeBar(overrides: Partial<Parameters<typeof LiveEditBar>[0]> = {}) {
  const onCommit = vi.fn();
  const onCancel = vi.fn();
  render(
    <LiveEditBar
      deviceCount={3}
      invalidEdgeCount={0}
      isCommitting={false}
      forkLoaded={true}
      reservationStatus="loaded"
      onCommit={onCommit}
      onCancel={onCancel}
      {...overrides}
    />,
  );
  return { onCommit, onCancel };
}

describe("LiveEditBar", () => {
  it("renders the live-edit banner and device count", () => {
    makeBar();
    expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
    expect(screen.getByText("3 devices")).toBeInTheDocument();
  });

  it("uses singular for a single device", () => {
    makeBar({ deviceCount: 1 });
    expect(screen.getByText("1 device")).toBeInTheDocument();
  });

  it("wires Commit and Cancel to their callbacks when valid", () => {
    const { onCommit, onCancel } = makeBar();
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCommit).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("blocks commit and warns when an edge is unreachable", () => {
    const { onCommit } = makeBar({ invalidEdgeCount: 2 });
    expect(
      screen.getByText("2 edges have no physical path; fix or remove them before committing."),
    ).toBeInTheDocument();
    const commit = screen.getByRole("button", { name: "Commit to reservation" });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
  });

  it("shows a committing state and disables both actions", () => {
    const { onCommit, onCancel } = makeBar({ isCommitting: true });
    const commit = screen.getByRole("button", { name: "Committing..." });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCommit).not.toHaveBeenCalled();
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("says the canvas is read-only for as long as a Commit is out, in a live region that stands before (issue #2288)", () => {
    const bar = (isCommitting: boolean) => (
      <LiveEditBar
        deviceCount={1}
        invalidEdgeCount={0}
        isCommitting={isCommitting}
        forkLoaded
        reservationStatus="loaded"
        onCommit={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    const { container, rerender } = render(bar(false));
    const region = container.querySelector('div[aria-live="polite"]');
    expect(region).toBeEmptyDOMElement();
    rerender(bar(true));
    expect(region).toHaveTextContent(COMMIT_HOLDS_CANVAS_TEXT);
    rerender(bar(false));
    expect(region).toBeEmptyDOMElement();
  });

  it("disables commit and reads 'Restoring version...' while a restore is under way (issue #2241)", () => {
    const { onCommit } = makeBar({ isRestoring: true });
    const commit = screen.getByRole("button", { name: "Restoring version..." });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
  });

  it("disables commit and says why, with no word on the draft, after a restore no answer settled (issue #2241)", () => {
    const { onCommit } = makeBar({ unsettledRestore: 3, autosaveStatus: "idle" });
    const commit = screen.getByRole("button", { name: "Commit to reservation" });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "v3 may already be stored as the draft, so this canvas is read-only and cannot be committed. Reload the page to see the stored draft, or restore v3 again.",
    );
    expect(screen.queryByText("Draft up to date")).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("disables commit and reads 'Loading fork...' while the fork has not hydrated yet", () => {
    const { onCommit } = makeBar({ forkLoaded: false });
    const commit = screen.getByRole("button", { name: "Loading fork..." });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
    // Cancel stays available: the user can still back out of live edit while
    // the fork is loading.
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("committing takes priority over the loading label if both were somehow true", () => {
    makeBar({ forkLoaded: false, isCommitting: true });
    expect(screen.getByRole("button", { name: "Committing..." })).toBeDisabled();
  });

  // Issue #1319: Commit needs the reservation's own device set, so it waits
  // for the reservation read and stays closed if that read failed.
  it("disables commit and reads 'Loading reservation...' while the reservation is loading", () => {
    const { onCommit } = makeBar({ reservationStatus: "loading" });
    const commit = screen.getByRole("button", { name: "Loading reservation..." });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("a failed reservation read disables commit and says so", () => {
    const { onCommit } = makeBar({ reservationStatus: "failed" });
    expect((screen.getByRole("alert")).textContent).toBe(
      "Could not load this reservation, so committing is disabled. Reload the page to try again.",
    );
    const commit = screen.getByRole("button", { name: "Commit to reservation" });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("a read refused as not the owner's says only the owner or an admin can commit, with no reload advice", () => {
    const { onCommit } = makeBar({ reservationStatus: "not-owner" });
    expect((screen.getByRole("alert")).textContent).toBe(
      "Only the reservation's owner or an admin can commit from this editor",
    );
    expect(screen.queryByText(/Reload the page/)).not.toBeInTheDocument();
    const commit = screen.getByRole("button", { name: "Commit to reservation" });
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(onCommit).not.toHaveBeenCalled();
  });

  it("the fork's loading label comes before the reservation's", () => {
    makeBar({ forkLoaded: false, reservationStatus: "loading" });
    expect(screen.getByRole("button", { name: "Loading fork..." })).toBeDisabled();
  });

  // Issue #1066: lines only the server's draft check flags are stated, never a
  // commit block (the save answers 200 for them and wires the rest).
  it("states server-reported lines without blocking commit", () => {
    const { onCommit } = makeBar({ serverInvalidEdgeCount: 2 });
    expect(
      screen.getByText(
        "2 lines failed the last draft check; committing does not wire them. Hover their labels for the reason.",
      ),
    ).toBeInTheDocument();
    const commit = screen.getByRole("button", { name: "Commit to reservation" });
    expect(commit).toBeEnabled();
    fireEvent.click(commit);
    expect(onCommit).toHaveBeenCalledTimes(1);
  });

  it("uses the singular for one server-reported line and says nothing for none", () => {
    makeBar({ serverInvalidEdgeCount: 1 });
    expect(
      screen.getByText(
        "1 line failed the last draft check; committing does not wire it. Hover its label for the reason.",
      ),
    ).toBeInTheDocument();
  });

  it("shows no server note when the count is zero or omitted", () => {
    makeBar();
    expect(screen.queryByText(/last draft check/)).not.toBeInTheDocument();
  });

  it("states a refused draft in the server's words with what to do, and leaves commit enabled", () => {
    makeBar({
      autosaveStatus: "error",
      autosaveRefusal:
        "The reservation's owner does not have access to one or more of the devices being added",
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Draft not saved: The reservation's owner does not have access to one or more of the devices being added. Remove the devices the owner cannot see from the canvas to save the draft.",
    );
    expect(screen.getByRole("button", { name: "Commit to reservation" })).toBeEnabled();
  });

  it("says nothing of a refusal when there is none", () => {
    makeBar({ autosaveStatus: "error", autosaveRefusal: null });
    expect(screen.queryByText(/Draft not saved/)).not.toBeInTheDocument();
    expect(screen.getByText("Draft save failed")).toBeInTheDocument();
  });
});
