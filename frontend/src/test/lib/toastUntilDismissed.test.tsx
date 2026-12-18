import { act, fireEvent, render, screen, within } from "@testing-library/react";
import toast, { Toaster } from "react-hot-toast";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  toastErrorUntilDismissed,
  toastSuccessUntilDismissed,
  toastSuccessWithAction,
} from "@/lib/toastUntilDismissed";

// The REAL react-hot-toast Toaster, so the test sees what the admin sees: a
// toast that outlives the default four seconds, and a Dismiss that removes it.

// jsdom has no matchMedia; react-hot-toast reads prefers-reduced-motion
// through it while positioning a toast (the same stub as App.test.tsx).
beforeAll(() => {
  vi.stubGlobal(
    "matchMedia",
    (query: string) =>
      ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }) as MediaQueryList,
  );
});

afterAll(() => {
  vi.unstubAllGlobals();
});

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  act(() => {
    toast.remove();
  });
  vi.useRealTimers();
});

const TEXT = "No usable answer came back, so the webhook may have been registered without its signing key being shown.";

function advance(ms: number) {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

describe("toastErrorUntilDismissed", () => {
  it("stays past the default error duration, in the polite status region, until its Dismiss button closes it", () => {
    render(<Toaster />);
    act(() => {
      toastErrorUntilDismissed(TEXT);
      // A plain error toast beside it, which the same Toaster times out.
      toast.error("plain error");
    });
    expect(screen.getByText("plain error")).toBeInTheDocument();
    // The timeout marks a toast dismissed; the render that follows schedules
    // its removal, which the second advance runs.
    advance(60_000);
    advance(5_000);
    expect(screen.queryByText("plain error")).not.toBeInTheDocument();
    const status = screen.getByText(TEXT).closest('[role="status"]') as HTMLElement;
    expect(status).toHaveAttribute("aria-live", "polite");

    fireEvent.click(within(status).getByRole("button", { name: "Dismiss" }));
    advance(5_000);
    expect(screen.queryByText(TEXT)).not.toBeInTheDocument();
  });

  it("passes a class to the toast's box and returns the toast's id", () => {
    render(<Toaster />);
    let id = "";
    act(() => {
      id = toastErrorUntilDismissed(TEXT, { className: "[overflow-wrap:anywhere]" });
    });
    expect(screen.getByText(TEXT).closest(".\\[overflow-wrap\\:anywhere\\]")).not.toBeNull();
    act(() => {
      toast.dismiss(id);
    });
    advance(5_000);
    expect(screen.queryByText(TEXT)).not.toBeInTheDocument();
  });
});

describe("toastSuccessUntilDismissed", () => {
  it("stays past the default success duration until its Dismiss button closes it, with the class on its box", () => {
    render(<Toaster />);
    act(() => {
      toastSuccessUntilDismissed(TEXT, { className: "[overflow-wrap:anywhere]" });
      toast.success("plain success");
    });
    advance(60_000);
    advance(5_000);
    expect(screen.queryByText("plain success")).not.toBeInTheDocument();
    const status = screen.getByText(TEXT).closest('[role="status"]') as HTMLElement;
    expect(screen.getByText(TEXT).closest(".\\[overflow-wrap\\:anywhere\\]")).not.toBeNull();

    fireEvent.click(within(status).getByRole("button", { name: "Dismiss" }));
    advance(5_000);
    expect(screen.queryByText(TEXT)).not.toBeInTheDocument();
  });
});

describe("toastSuccessWithAction", () => {
  it("stays past the default success duration with its action and Dismiss; the action closes it, then runs", () => {
    render(<Toaster />);
    const onAction = vi.fn();
    act(() => {
      toastSuccessWithAction("Reservation created", { label: "Open reservation", onAction });
      toast.success("plain success");
    });
    advance(60_000);
    advance(5_000);
    expect(screen.queryByText("plain success")).not.toBeInTheDocument();
    const status = screen.getByText("Reservation created").closest('[role="status"]') as HTMLElement;
    expect(within(status).getByRole("button", { name: "Dismiss" })).toBeInTheDocument();

    fireEvent.click(within(status).getByRole("button", { name: "Open reservation" }));
    expect(onAction).toHaveBeenCalledTimes(1);
    advance(5_000);
    expect(screen.queryByText("Reservation created")).not.toBeInTheDocument();
  });

  it("Dismiss closes it without running the action", () => {
    render(<Toaster />);
    const onAction = vi.fn();
    act(() => {
      toastSuccessWithAction("Reservation created", { label: "Open reservation", onAction });
    });
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    advance(5_000);
    expect(screen.queryByText("Reservation created")).not.toBeInTheDocument();
    expect(onAction).not.toHaveBeenCalled();
  });
});

describe("toastSuccessWithAction with an id", () => {
  it("a second toast under the same id replaces the first instead of stacking, and offers the latest action", () => {
    render(<Toaster />);
    const first = vi.fn();
    const second = vi.fn();
    act(() => {
      toastSuccessWithAction("Reservation created", { label: "Open reservation", onAction: first }, { id: "same" });
    });
    act(() => {
      toastSuccessWithAction("Reservation created", { label: "Open reservation", onAction: second }, { id: "same" });
    });
    advance(1_000);
    expect(screen.getAllByText("Reservation created")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Open reservation" }));
    expect(second).toHaveBeenCalledTimes(1);
    expect(first).not.toHaveBeenCalled();
  });

  it("without an id, two toasts stack", () => {
    render(<Toaster />);
    act(() => {
      toastSuccessWithAction("Reservation created", { label: "Open reservation", onAction: vi.fn() });
      toastSuccessWithAction("Reservation created", { label: "Open reservation", onAction: vi.fn() });
    });
    expect(screen.getAllByText("Reservation created")).toHaveLength(2);
  });
});
