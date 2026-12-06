import "@testing-library/jest-dom";
import { server } from "./mocks/server";

// jsdom does not implement HTMLDialogElement.showModal/close. Tests that
// mount the Modal component (which calls showModal in a useEffect) crash
// without these stubs. Real browsers and Playwright are unaffected.
// close() on an open dialog fires `close` in a later task, as a browser does,
// so a test can close a dialog natively and see the page answer it. What
// these stubs do not model: the top layer, making the rest of the page inert,
// moving focus on open and close, and the browser's close watcher (Escape
// pressed again with no user activation between closes the dialog without a
// cancelable `cancel` event). That last one is pinned only by the e2e
// Escape-twice step in tests/e2e/test_api_tokens_playwright.py.
if (typeof HTMLDialogElement !== "undefined") {
  HTMLDialogElement.prototype.showModal = function showModal() {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close = function close() {
    if (!this.hasAttribute("open")) return;
    this.removeAttribute("open");
    setTimeout(() => this.dispatchEvent(new Event("close")), 0);
  };
}

// jsdom has no ResizeObserver. react-window (the wiring dialog's port-column
// virtualization) references it unconditionally on mount; without a stub
// every test that renders a virtualized list throws before assertions run.
// A no-op is fine here: tests drive layout via each row's own defaultHeight
// fallback, not real resize events.
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}

beforeAll(() => server.listen({ onUnhandledRequest: "bypass" }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());
