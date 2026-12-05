import { useState } from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { BulkImportExport } from "@/components/ui/BulkImportExport";

/*
 * While a dialog's `open` prop is true it stays open and modal whatever the
 * browser does natively, and every close request reaches the owner once
 * (useModalDialog, behind Modal, ConfirmDialog, and BulkImportExport).
 *
 * jsdom has no close watcher, no top layer, and no dialog focus handling.
 * This file swaps in a dialog model that does what a browser does with focus:
 * showModal() remembers the focused element and focuses the first focusable
 * descendant, close() puts focus back on the remembered element and fires
 * `close` in a later task. It still cannot show the browser closing a dialog
 * on a repeated Escape by itself (no cancelable `cancel` first); the tests
 * stand that in with `dialog.close()` from outside, which takes the same
 * native-close path, and the e2e Escape-twice step in
 * tests/e2e/test_api_tokens_playwright.py is the pin in a real browser.
 */

const FOCUSABLE = "button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]";
const previouslyFocused = new WeakMap<HTMLDialogElement, Element | null>();
const realShowModal = HTMLDialogElement.prototype.showModal;
const realClose = HTMLDialogElement.prototype.close;

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function showModal(this: HTMLDialogElement) {
    if (this.hasAttribute("open")) return;
    previouslyFocused.set(this, document.activeElement);
    this.setAttribute("open", "");
    (this.querySelector(FOCUSABLE) as HTMLElement | null)?.focus();
  };
  HTMLDialogElement.prototype.close = function close(this: HTMLDialogElement) {
    if (!this.hasAttribute("open")) return;
    this.removeAttribute("open");
    const back = previouslyFocused.get(this);
    if (back instanceof HTMLElement) back.focus();
    else (document.activeElement as HTMLElement | null)?.blur();
    setTimeout(() => this.dispatchEvent(new Event("close")), 0);
  };
});

afterEach(() => {
  HTMLDialogElement.prototype.showModal = realShowModal;
  HTMLDialogElement.prototype.close = realClose;
});

/** Let the `close` event, fired in a later task, run, and React settle. */
async function nextTask() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

function escape(target: Element, init: KeyboardEventInit = {}): boolean {
  // fireEvent returns false when a handler cancelled the key's default action,
  // which is what stops a browser's own close request.
  return fireEvent.keyDown(target, { key: "Escape", ...init });
}

/**
 * An owner that refuses to close while `refusing` is set, as the API token
 * dialog does while its create request is out, and closes otherwise.
 */
function Owner({
  refusing,
  onClose,
  children,
}: {
  refusing: boolean;
  onClose: () => void;
  children?: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Open it
      </button>
      <Modal
        open={open}
        title="Owned"
        onClose={() => {
          onClose();
          if (!refusing) setOpen(false);
        }}
      >
        <input aria-label="Field" defaultValue="hello world" />
        {children}
      </Modal>
    </>
  );
}

function dialogEl(name: string): HTMLDialogElement {
  return screen.getByRole("dialog", { name }) as HTMLDialogElement;
}

function openOwner(refusing: boolean, children?: React.ReactNode) {
  const onClose = vi.fn();
  render(
    <Owner refusing={refusing} onClose={onClose}>
      {children}
    </Owner>,
  );
  const opener = screen.getByRole("button", { name: "Open it" });
  opener.focus();
  fireEvent.click(opener);
  const dialog = dialogEl("Owned");
  const field = within(dialog).getByLabelText("Field") as HTMLInputElement;
  return { onClose, opener, dialog, field };
}

describe("useModalDialog through Modal", () => {
  it("an Escape asks the owner once and cancels the key's default action; a refusing owner keeps it open", () => {
    const { onClose, dialog, field } = openOwner(true);
    field.focus();
    const notPrevented = escape(field);
    expect(notPrevented).toBe(false);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(dialog.open).toBe(true);
    expect(document.activeElement).toBe(field);
  });

  it.each([2, 3, 10])("%i Escapes in a row with a refusing owner: one request each, still open, focus kept", (n) => {
    const { onClose, dialog, field } = openOwner(true);
    field.focus();
    field.setSelectionRange(3, 3);
    for (let i = 0; i < n; i += 1) expect(escape(field)).toBe(false);
    expect(onClose).toHaveBeenCalledTimes(n);
    expect(dialog.open).toBe(true);
    expect(document.activeElement).toBe(field);
    expect(field.selectionStart).toBe(3);
  });

  it("an Escape aimed at the dialog itself counts too", () => {
    const { onClose, dialog } = openOwner(true);
    expect(escape(dialog)).toBe(false);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("with an allowing owner the first Escape closes it, focus returns to the opener, and it stays closed", async () => {
    const { onClose, opener, dialog, field } = openOwner(false);
    field.focus();
    escape(field);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(dialog.open).toBe(false);
    expect(document.activeElement).toBe(opener);
    // The close event Modal's own close fires must not bring it back.
    await nextTask();
    expect(dialog.open).toBe(false);
    expect(onClose).toHaveBeenCalledTimes(1);
    // And the opener opens it again.
    fireEvent.click(opener);
    expect(dialog.open).toBe(true);
  });

  it("other keys are not close requests", () => {
    const { onClose, dialog, field } = openOwner(true);
    expect(fireEvent.keyDown(field, { key: "Enter" })).toBe(true);
    expect(fireEvent.keyDown(field, { key: "a" })).toBe(true);
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog.open).toBe(true);
  });

  it("an Escape while an input method is composing ends the composition only", () => {
    const { onClose, dialog, field } = openOwner(false);
    // Default still cancelled, so the browser cannot close it either.
    expect(escape(field, { isComposing: true })).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog.open).toBe(true);
  });

  it("a native close while open is true reopens it, puts focus back where it was, and asks once", async () => {
    const { onClose, dialog, field } = openOwner(true);
    field.focus();
    field.setSelectionRange(3, 3);
    dialog.close();
    expect(dialog.open).toBe(false);
    await nextTask();
    expect(dialog.open).toBe(true);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(field);
    expect(field.selectionStart).toBe(3);
  });

  it.each([2, 3, 10])("%i native closes in a row with a refusing owner: reopened each time, one request each", async (n) => {
    const { onClose, dialog } = openOwner(true);
    for (let i = 0; i < n; i += 1) {
      dialog.close();
      await nextTask();
      expect(dialog.open).toBe(true);
    }
    expect(onClose).toHaveBeenCalledTimes(n);
  });

  it("a native close with an allowing owner asks once and ends closed; the opener opens it again", async () => {
    const { onClose, opener, dialog } = openOwner(false);
    dialog.close();
    await nextTask();
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(dialog.open).toBe(false);
    await nextTask();
    expect(dialog.open).toBe(false);
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(opener);
    expect(dialog.open).toBe(true);
  });

  it("a cancel event the page may refuse is refused and asks once", () => {
    const { onClose, dialog } = openOwner(true);
    const cancel = new Event("cancel", { cancelable: true });
    dialog.dispatchEvent(cancel);
    expect(cancel.defaultPrevented).toBe(true);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(dialog.open).toBe(true);
  });

  it("a cancel the page cannot refuse, then the native close, asks once in all", async () => {
    const { onClose, dialog } = openOwner(true);
    dialog.dispatchEvent(new Event("cancel", { cancelable: false }));
    dialog.close();
    await nextTask();
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(dialog.open).toBe(true);
  });

  it("an Escape a widget inside handles and stops does not reach the dialog, and the browser cannot close it", () => {
    const widget = vi.fn();
    const { onClose, dialog } = openOwner(false, (
      <input
        aria-label="Combobox"
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            widget();
            e.stopPropagation();
          }
        }}
      />
    ));
    const combo = within(dialog).getByLabelText("Combobox");
    combo.focus();
    expect(escape(combo)).toBe(false);
    expect(widget).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog.open).toBe(true);
    expect(document.activeElement).toBe(combo);
  });

  it("a widget that stops Escape with a native listener is honoured the same way", () => {
    const { onClose, dialog } = openOwner(false, <input aria-label="Native widget" />);
    const widget = within(dialog).getByLabelText("Native widget");
    widget.addEventListener("keydown", (e) => {
      if (e.key === "Escape") e.stopPropagation();
    });
    widget.focus();
    expect(escape(widget)).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog.open).toBe(true);
  });

  it("an Escape in a nested dialog closes only the inner one; the next closes the outer", () => {
    function Nested({ onOuter, onInner }: { onOuter: () => void; onInner: () => void }) {
      const [outer, setOuter] = useState(true);
      const [inner, setInner] = useState(true);
      return (
        <Modal
          open={outer}
          title="Outer"
          onClose={() => {
            onOuter();
            setOuter(false);
          }}
        >
          <button type="button">Outer button</button>
          <ConfirmDialog
            open={inner}
            title="Inner"
            description="Sure?"
            onConfirm={() => setInner(false)}
            onCancel={() => {
              onInner();
              setInner(false);
            }}
          />
        </Modal>
      );
    }
    const onOuter = vi.fn();
    const onInner = vi.fn();
    render(<Nested onOuter={onOuter} onInner={onInner} />);
    const outer = dialogEl("Outer");
    const inner = dialogEl("Inner");
    escape(within(inner).getByRole("button", { name: "Cancel" }));
    expect(onInner).toHaveBeenCalledTimes(1);
    expect(onOuter).not.toHaveBeenCalled();
    expect(inner.open).toBe(false);
    expect(outer.open).toBe(true);
    escape(within(outer).getByRole("button", { name: "Outer button" }));
    expect(onOuter).toHaveBeenCalledTimes(1);
    expect(onInner).toHaveBeenCalledTimes(1);
    expect(outer.open).toBe(false);
  });

  it("closing through open=false asks nothing and does not reopen", async () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <Modal open={true} title="Plain" onClose={onClose}>
        body
      </Modal>,
    );
    const dialog = dialogEl("Plain");
    rerender(
      <Modal open={false} title="Plain" onClose={onClose}>
        body
      </Modal>,
    );
    expect(dialog.open).toBe(false);
    await nextTask();
    expect(dialog.open).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("useModalDialog through ConfirmDialog and BulkImportExport", () => {
  it("a ConfirmDialog whose owner refuses stays open through Escapes and a native close", async () => {
    const onCancel = vi.fn();
    render(
      <ConfirmDialog open={true} title="Refusing" description="d" onConfirm={vi.fn()} onCancel={onCancel} />,
    );
    const dialog = dialogEl("Refusing");
    const cancelButton = within(dialog).getByRole("button", { name: "Cancel" });
    for (let i = 0; i < 3; i += 1) expect(escape(cancelButton)).toBe(false);
    dialog.close();
    await nextTask();
    expect(dialog.open).toBe(true);
    expect(onCancel).toHaveBeenCalledTimes(4);
  });

  it("the bulk import dialog closed natively ends closed with its state reset, and Import opens it again", async () => {
    render(
      <BulkImportExport
        resourceLabel="devices"
        onExport={vi.fn().mockResolvedValue(undefined)}
        onImport={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    const dialog = dialogEl("Import devices");
    dialog.close();
    await nextTask();
    expect(dialog.open).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    expect(dialog.open).toBe(true);
    expect(escape(dialog)).toBe(false);
    expect(dialog.open).toBe(false);
  });
});
