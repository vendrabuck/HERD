import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { OneTimeSecretPanel } from "@/components/admin/OneTimeSecretPanel";

const SECRET = "raw-secret-value-shown-once";

function stubClipboard(writeText: ((text: string) => Promise<void>) | undefined) {
  Object.defineProperty(navigator, "clipboard", {
    value: writeText ? { writeText } : undefined,
    configurable: true,
  });
}

afterEach(() => {
  Reflect.deleteProperty(navigator, "clipboard");
});

function renderPanel(onDone = vi.fn()) {
  render(
    <OneTimeSecretPanel label="API token" noun="API token" value={SECRET} onDone={onDone}>
      <p>created-summary</p>
    </OneTimeSecretPanel>,
  );
  return onDone;
}

describe("OneTimeSecretPanel (IAM-APITOK-13)", () => {
  it("shows the value read-only under its label, described by the one-time note", () => {
    renderPanel();
    const field = screen.getByRole("textbox", { name: "API token" });
    expect(field).toHaveValue(SECRET);
    expect(field).toHaveAttribute("readonly");
    // Kept out of the form state a browser saves for autofill and session restore.
    expect(field).toHaveAttribute("autocomplete", "off");
    expect(field).toHaveAccessibleDescription(
      "Copy this API token now. You will not see it again: no page or request shows it later, and closing this dialog discards it.",
    );
    expect(screen.getByText("created-summary")).toBeInTheDocument();
  });

  it("moves focus to the copy button, which the note also describes", () => {
    renderPanel();
    const copy = screen.getByRole("button", { name: "Copy API token" });
    expect(copy).toHaveFocus();
    expect(copy).toHaveAccessibleDescription(/You will not see it again/);
  });

  it("copies the exact value and announces it in the status region", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    stubClipboard(writeText);
    renderPanel();
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("");
    fireEvent.click(screen.getByRole("button", { name: "Copy API token" }));
    await waitFor(() => expect(status).toHaveTextContent("Copied to the clipboard."));
    expect(writeText).toHaveBeenCalledExactlyOnceWith(SECRET);
  });

  it("says to copy by hand when the clipboard refuses", async () => {
    stubClipboard(() => Promise.reject(new Error("denied")));
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Copy API token" }));
    expect(await screen.findByText("Could not copy. Select the value and copy it by hand.")).toBeInTheDocument();
    expect(screen.queryByText("Copied to the clipboard.")).not.toBeInTheDocument();
  });

  it("says to copy by hand when the browser has no clipboard (a plain-http page)", async () => {
    stubClipboard(undefined);
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Copy API token" }));
    expect(await screen.findByText("Could not copy. Select the value and copy it by hand.")).toBeInTheDocument();
  });

  it("selects the whole value when the field takes focus, for a copy by hand", () => {
    renderPanel();
    const field = screen.getByRole("textbox", { name: "API token" }) as HTMLInputElement;
    fireEvent.focus(field);
    expect(field.selectionStart).toBe(0);
    expect(field.selectionEnd).toBe(SECRET.length);
  });

  it("Done calls onDone", () => {
    const onDone = renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(onDone).toHaveBeenCalledTimes(1);
  });
});
