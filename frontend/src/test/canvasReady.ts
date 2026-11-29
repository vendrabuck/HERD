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
 * before the flip races the load's own clear of the store as well.
 *
 * The "Loading canvas..." cover is rendered exactly while the flag is false, so
 * its removal is the condition to wait for. Every test that renders
 * `TopologyEditorPage` and then acts on the canvas or a toolbar button calls
 * this first (the render helpers of the editor test files call it for their
 * tests).
 */
export async function waitForCanvasReady(): Promise<void> {
  await waitFor(() => expect(screen.queryByText("Loading canvas...")).not.toBeInTheDocument());
}
