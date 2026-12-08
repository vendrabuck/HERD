import { render, screen } from "@testing-library/react";
import { describe, it, expect } from "vitest";
import { FieldDataWithheldNotice } from "@/components/devices/FieldDataWithheldNotice";

// INV-DEV-20: the notice for a device inventory answered with field_data_withheld
// true (INV-DEV-19). Its words are pinned whole: each sentence must stay exactly
// true of INV-DEV-19, CFG-EXEC-17, and what the device page's Save sends.

const HEADING = "Some stored field values are not shown";
const LEFT_OUT =
  "Part of this device's stored field data is nested too deeply to show, so those values are left out here.";
const ADMIN_DRIVER = "No driver runs against this device until its fields are saved again.";
const USER_DRIVER = "No driver runs against this device until an admin saves its fields again.";
const SAVE =
  "Saving the fields replaces the stored field data with the values this page holds, so the values left out are deleted.";

describe("FieldDataWithheldNotice (INV-DEV-20)", () => {
  it("tells an admin what is left out, that no driver runs, and what saving does", () => {
    render(<FieldDataWithheldNotice withheld={true} canSave={true} />);
    const notice = screen.getByRole("status");
    expect(screen.getByText(HEADING)).toBeInTheDocument();
    expect(screen.getByText(`${LEFT_OUT} ${ADMIN_DRIVER}`)).toBeInTheDocument();
    expect(screen.getByText(SAVE)).toBeInTheDocument();
    expect(notice.querySelectorAll("p")).toHaveLength(3);
  });

  it("tells a user who cannot save that an admin must, and says nothing about saving", () => {
    render(<FieldDataWithheldNotice withheld={true} canSave={false} />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.getByText(HEADING)).toBeInTheDocument();
    expect(screen.getByText(`${LEFT_OUT} ${USER_DRIVER}`)).toBeInTheDocument();
    expect(screen.queryByText(SAVE)).toBeNull();
    expect(screen.getByRole("status").querySelectorAll("p")).toHaveLength(2);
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
