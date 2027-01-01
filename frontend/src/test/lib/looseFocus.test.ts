import { afterEach, expect, it } from "vitest";
import { isFocusLoose } from "@/lib/looseFocus";

afterEach(() => document.body.replaceChildren());

it("the focus is free where nothing has it or a control that is off does, and not in one that is used", () => {
  const box = document.body.appendChild(document.createElement("input"));
  expect(isFocusLoose()).toBe(true);
  box.focus();
  expect(isFocusLoose()).toBe(false);
  // jsdom leaves the focus on a control that is switched off, as a browser does for a moment.
  box.disabled = true;
  expect(document.activeElement).toBe(box);
  expect(isFocusLoose()).toBe(true);
});
