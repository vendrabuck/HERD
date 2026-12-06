import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi, beforeAll, afterAll } from "vitest";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { flushPending } from "../flushPending";

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

describe("ConfirmDialog", () => {
  it("renders title and description", () => {
    render(
      <ConfirmDialog
        open={true}
        title="Delete Item"
        description="Are you sure?"
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    expect(screen.getByText("Delete Item")).toBeInTheDocument();
    expect(screen.getByText("Are you sure?")).toBeInTheDocument();
  });

  it("confirm button calls onConfirm and never onCancel", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        open={true}
        title="T"
        description="D"
        onConfirm={onConfirm}
        onCancel={onCancel}
      />
    );
    fireEvent.click(screen.getByText("Confirm"));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onCancel).not.toHaveBeenCalled();
  });

  // Issue #1142: every page's "Cancel issues no delete" guarantee rests on
  // this. A Cancel that also ran onConfirm would fire the page's destructive
  // handler, so the test must pin that onConfirm stays untouched.
  it("cancel button calls onCancel and never onConfirm", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        open={true}
        title="T"
        description="D"
        onConfirm={onConfirm}
        onCancel={onCancel}
      />
    );
    fireEvent.click(screen.getByText("Cancel"));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("the native cancel event (Escape) calls onCancel and never onConfirm", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    const { container } = render(
      <ConfirmDialog
        open={true}
        title="T"
        description="D"
        onConfirm={onConfirm}
        onCancel={onCancel}
      />
    );
    const dialog = container.querySelector("dialog")!;
    const event = new Event("cancel", { cancelable: true });
    fireEvent(dialog, event);
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
    // The handler prevents the browser's own close so the parent's open prop
    // stays the single source of truth.
    expect(event.defaultPrevented).toBe(true);
  });

  it("destructive mode applies red styling", () => {
    render(
      <ConfirmDialog
        open={true}
        title="T"
        description="D"
        destructive={true}
        confirmLabel="Delete"
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    const btn = screen.getByText("Delete");
    expect(btn.className).toContain("bg-red-600");
  });
});

// A promise the test settles itself.
function deferred() {
  let resolve: () => void = () => {};
  let reject: (reason: unknown) => void = () => {};
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderConfirm(onConfirm: () => unknown, onCancel = vi.fn(), open = true) {
  const view = render(
    <ConfirmDialog open={open} title="T" description="D" onConfirm={onConfirm} onCancel={onCancel} />,
  );
  return {
    ...view,
    onCancel,
    confirm: screen.getByRole("button", { name: "Confirm", hidden: true }),
    cancel: screen.getByRole("button", { name: "Cancel", hidden: true }),
    dialog: view.container.querySelector("dialog") as HTMLDialogElement,
  };
}

function expectWaiting(confirm: HTMLElement, cancel: HTMLElement) {
  expect(confirm).toBeDisabled();
  expect(confirm).toHaveAttribute("aria-disabled", "true");
  expect(confirm).toHaveAttribute("aria-busy", "true");
  expect(cancel).toBeDisabled();
}

function expectReady(confirm: HTMLElement, cancel: HTMLElement) {
  expect(confirm).toBeEnabled();
  expect(confirm).not.toHaveAttribute("aria-disabled");
  expect(confirm).not.toHaveAttribute("aria-busy");
  expect(cancel).toBeEnabled();
}

describe("ConfirmDialog while the promise onConfirm returned is out", () => {
  // An open dialog, as a browser shows it, so its buttons take focus and keys;
  // the stubs above leave it closed.
  let stubs: { showModal: () => void; close: () => void };
  beforeAll(() => {
    stubs = { showModal: HTMLDialogElement.prototype.showModal, close: HTMLDialogElement.prototype.close };
    HTMLDialogElement.prototype.showModal = function showModal(this: HTMLDialogElement) {
      this.setAttribute("open", "");
    };
    HTMLDialogElement.prototype.close = function close(this: HTMLDialogElement) {
      this.removeAttribute("open");
    };
  });
  afterAll(() => {
    HTMLDialogElement.prototype.showModal = stubs.showModal;
    HTMLDialogElement.prototype.close = stubs.close;
  });

  it("a double click calls onConfirm once, and both buttons wait for the answer", async () => {
    const out = deferred();
    const onConfirm = vi.fn(() => out.promise);
    const { confirm, cancel } = renderConfirm(onConfirm);
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expectWaiting(confirm, cancel);
    await act(async () => {
      out.resolve();
    });
    expectReady(confirm, cancel);
  });

  it("two activations in one task, before the next render, call onConfirm once", async () => {
    const out = deferred();
    const onConfirm = vi.fn(() => out.promise);
    const { confirm, cancel } = renderConfirm(onConfirm);
    act(() => {
      confirm.click();
      confirm.click();
    });
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expectWaiting(confirm, cancel);
    await act(async () => {
      out.resolve();
    });
  });

  it.each([
    ["Enter", "{Enter}{Enter}"],
    ["Space", "[Space][Space]"],
  ])("pressing %s twice on Confirm calls onConfirm once", async (_key, keys) => {
    const user = userEvent.setup();
    const out = deferred();
    const onConfirm = vi.fn(() => out.promise);
    const { confirm, cancel } = renderConfirm(onConfirm);
    confirm.focus();
    await user.keyboard(keys);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expectWaiting(confirm, cancel);
    await act(async () => {
      out.resolve();
    });
  });

  it("is enabled again after a rejection, which stays the owner's: one left unhandled is still reported", async () => {
    const reported: unknown[] = [];
    const onUnhandled = (reason: unknown) => reported.push(reason);
    process.on("unhandledRejection", onUnhandled);
    try {
      const out = deferred();
      const refusal = new Error("refused");
      const onConfirm = vi.fn(() => out.promise);
      const { confirm, cancel } = renderConfirm(onConfirm);
      fireEvent.click(confirm);
      expectWaiting(confirm, cancel);
      await act(async () => {
        out.reject(refusal);
      });
      expectReady(confirm, cancel);
      await flushPending(20);
      expect(reported).toEqual([refusal]);
      // A second Confirm after the answer is the admin's choice, and is sent.
      fireEvent.click(confirm);
      expect(onConfirm).toHaveBeenCalledTimes(2);
      await act(async () => {
        out.resolve();
      });
    } finally {
      process.off("unhandledRejection", onUnhandled);
    }
  });

  it("Cancel, Escape, and the cancel event do not reach onCancel while it is out, and do once it settled", async () => {
    const out = deferred();
    const { confirm, cancel, dialog, onCancel } = renderConfirm(() => out.promise);
    fireEvent.click(confirm);
    fireEvent.click(cancel);
    fireEvent.keyDown(dialog, { key: "Escape" });
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    expect(onCancel).not.toHaveBeenCalled();
    await act(async () => {
      out.resolve();
    });
    fireEvent.click(cancel);
    expect(onCancel).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(2);
  });

  it("a Confirm that disables itself gives focus to the dialog, where Escape is still the dialog's to answer", async () => {
    const out = deferred();
    const { confirm, dialog, onCancel } = renderConfirm(() => out.promise);
    confirm.focus();
    fireEvent.click(confirm);
    // Chrome moves focus from a focused control that turns disabled to the
    // body, with a focusout toward nothing; jsdom does the same in its focus
    // fixup, at the next tick of its rendering-update timer (a 1000/60 ms
    // setInterval that runs while a fixup or an animation frame callback is
    // pending).
    await waitFor(() => expect(document.activeElement).toBe(dialog));
    // The dialog's keydown handler takes the Escape (its default is
    // cancelled, so the browser does not close the dialog), and refuses it.
    expect(fireEvent.keyDown(dialog, { key: "Escape" })).toBe(false);
    expect(onCancel).not.toHaveBeenCalled();
    await act(async () => {
      out.resolve();
    });
    expect(fireEvent.keyDown(dialog, { key: "Escape" })).toBe(false);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("an owner that closes the dialog before its promise settles finds it enabled when it opens again", async () => {
    const out = deferred();
    const onConfirm = vi.fn(() => out.promise);
    const onCancel = vi.fn();
    const { confirm, cancel, rerender } = renderConfirm(onConfirm, onCancel);
    fireEvent.click(confirm);
    expectWaiting(confirm, cancel);
    const dialog = (open: boolean) => (
      <ConfirmDialog open={open} title="T" description="D" onConfirm={onConfirm} onCancel={onCancel} />
    );
    rerender(dialog(false));
    rerender(dialog(true));
    expectReady(confirm, cancel);
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(2);
    // The first promise settling later does not end the second one's wait.
    await act(async () => {
      out.resolve();
    });
    expectReady(confirm, cancel);
  });

  it("a handler that returns nothing is unchanged: every click calls it and nothing waits", () => {
    const onConfirm = vi.fn();
    const { confirm, cancel } = renderConfirm(onConfirm);
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    act(() => {
      confirm.click();
      confirm.click();
    });
    expect(onConfirm).toHaveBeenCalledTimes(4);
    expectReady(confirm, cancel);
  });
});
