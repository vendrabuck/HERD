import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";

/**
 * Wait until the topology editor accepts input (issues #1566 and #1588).
 *
 * The editor ignores a drop, a connection, an AI proposal, and the write
 * actions until its own canvas load has landed (`canvasReady`, issue #1315).
 * That flag flips in a promise callback AFTER the render that first shows the
 * topology's name, the canvas element, or (in live edit) the fork's nodes in
 * the store, so a test that acts as soon as one of those appears races the
 * flip: on a slow runner the event reaches a handler that still reads false and
 * is dropped, and a later wait for its effect times out. Seeding the store
 * before the flip races the load's own clear of the store as well. In live
 * edit the fork's `.finally` callback also sets `forkLoaded`, which gates the
 * Commit button, in the same callback as the flag.
 *
 * Two signals, both required. The toolbar's History button is `disabled`
 * exactly while the flag is false, and it exists only once the page is past its
 * loading return, so waiting for it enabled is the positive signal. The
 * "Loading canvas..." cover is shown while the flag is false, but ONLY once the
 * page is past its loading return: while the topology query is still loading
 * the page renders "Loading topology..." with no cover, and in live edit the
 * fork effect fills the store whatever the topology query is doing, so the
 * cover's absence alone can be read before the page has rendered it at all.
 *
 * Every test that renders `TopologyEditorPage` and then acts on the canvas or a
 * toolbar button calls this first (the render helpers of the editor test files
 * call it for their tests). A test that renders the page's failed-topology
 * view must not call it: that view has no toolbar.
 */
export async function waitForCanvasReady(): Promise<void> {
  await waitFor(() => {
    expect(screen.getByRole("button", { name: "History" })).toBeEnabled();
    expect(screen.queryByText("Loading canvas...")).not.toBeInTheDocument();
  });
}
