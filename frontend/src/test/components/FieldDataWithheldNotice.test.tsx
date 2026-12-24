import { render, screen } from "@testing-library/react";
import { describe, it, expect } from "vitest";
import { FieldDataWithheldNotice } from "@/components/devices/FieldDataWithheldNotice";

// INV-DEV-20: the notice for a device inventory answered with field_data_withheld
// true (INV-DEV-19). Its words are pinned whole, in order, and nothing else: each
// sentence must stay exactly true of INV-DEV-19, INV-RED-6, CFG-EXEC-17, and what the
// device page's Save sends. The assertions read the notice's text, never its markup, so
// splitting or joining its paragraphs changes nothing here.

const HEADING = "Some stored field values are not shown";
const LEFT_OUT =
  "Part of this device's stored field data is nested too deeply to show, so those values are left out here.";
const ADMIN_DRIVER = "No driver runs against this device until its fields are saved again.";
const USER_LEFT_OUT =
  "Some of this device's stored field values cannot be shown, so they are left out here.";
const USER_ASK = "Ask an admin to check the device and its template.";
const SAVE =
  "Saving this device replaces the stored field data with the values this page holds, so the values left out are deleted.";

/**
 * The notice says exactly `sentences`, in order, and nothing more: each is in
 * its whitespace-normalized text, and with all whitespace removed the text is
 * the sentences joined, whatever elements hold them.
 */
function expectSays(notice: HTMLElement, sentences: string[]) {
  for (const sentence of sentences) expect(notice).toHaveTextContent(sentence);
  const bare = (text: string) => text.replace(/\s+/g, "");
  expect(bare(notice.textContent ?? "")).toBe(bare(sentences.join("")));
}

describe("FieldDataWithheldNotice (INV-DEV-20)", () => {
  it("tells an admin what is left out, that no driver runs, and what saving does", () => {
    render(<FieldDataWithheldNotice withheld={true} canSave={true} />);
    expectSays(screen.getByRole("status"), [HEADING, LEFT_OUT, ADMIN_DRIVER, SAVE]);
  });

  // Two causes reach a role that cannot edit (INV-DEV-19, INV-RED-6), and the answer
  // does not say which, so the notice names neither and claims nothing of drivers.
  it("tells a user who cannot save to ask an admin, and names no cause, driver, or save", () => {
    render(<FieldDataWithheldNotice withheld={true} canSave={false} />);
    const notice = screen.getByRole("status");
    expectSays(notice, [HEADING, USER_LEFT_OUT, USER_ASK]);
    expect(notice).not.toHaveTextContent(SAVE);
    expect(notice).not.toHaveTextContent(ADMIN_DRIVER);
  });

  it.each([
    ["false", false],
    ["missing", undefined],
    ["null", null],
    ["the string true", "true"],
  ])("renders nothing when the flag is %s", (_label, withheld) => {
    for (const canSave of [true, false]) {
      const { container, unmount } = render(
        <FieldDataWithheldNotice withheld={withheld} canSave={canSave} />,
      );
      expect(container).toBeEmptyDOMElement();
      unmount();
    }
  });
});
