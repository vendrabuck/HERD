import { HttpResponse } from "msw";
import { screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess },
}));

import { fieldControl, openConfigEditor } from "../configEditorHarness";
import { useConfigStore } from "@/stores/configStore";
import { CONFIG_SAVE_REFUSED_TOAST } from "@/lib/errors";

// Issue #1752 (OPS-CONFIG-36): a number setting is a whole number, and the schema
// carries the bounds the services hold it to. These are the config service's own
// entries (config_schema.py), trimmed to what the page reads.
const number = (key: string, label: string, extra: object = {}) => ({
  key,
  label,
  type: "number",
  required: false,
  group: "AI Integration",
  secret: false,
  description: "",
  ...extra,
});
const SCHEMA = [
  number("AI_GENERATE_MAX_REPAIRS", "AI Generate Max Repairs", { default: 2, min: 0, max: 5 }),
  number("AI_RESOLVER_MAX_SEARCH_STEPS", "AI Resolver Max Search Steps", {
    default: 5000,
    min: 1,
  }),
  number("AUTH_ACCESS_TOKEN_EXPIRE_MINUTES", "Access Token Expiry (minutes)", {
    default: 30,
    group: "Authentication",
  }),
];
const MAX_REPAIRS_REFUSAL = "AI_GENERATE_MAX_REPAIRS must be a whole number from 0 to 5";

function openEditor(save: () => Response) {
  return openConfigEditor(SCHEMA, { AI_GENERATE_MAX_REPAIRS: 2 }, save);
}

function control(label: string): HTMLInputElement {
  return fieldControl(label) as HTMLInputElement;
}

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
  useConfigStore.getState().clearConfigToken();
});

describe("ConfigPage number settings (issue #1752)", () => {
  it("gives each number input the schema's bounds and a whole-number step", async () => {
    openEditor(() => HttpResponse.json({ message: "Configuration saved" }));
    const repairs = await waitFor(() => control("AI Generate Max Repairs"));
    expect(repairs.type).toBe("number");
    expect([repairs.min, repairs.max, repairs.step]).toEqual(["0", "5", "1"]);
    const steps = control("AI Resolver Max Search Steps");
    expect([steps.min, steps.max, steps.step]).toEqual(["1", "", "1"]);
    const minutes = control("Access Token Expiry (minutes)");
    expect([minutes.min, minutes.max, minutes.step]).toEqual(["", "", "1"]);
  });

  it("sends a value past the bound and shows the config service's refusal above Save", async () => {
    const sent = openEditor(() =>
      HttpResponse.json({ detail: { errors: [MAX_REPAIRS_REFUSAL] } }, { status: 422 }),
    );
    const repairs = await waitFor(() => control("AI Generate Max Repairs"));
    fireEvent.change(repairs, { target: { value: "9" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const alert = await screen.findByTestId("save-refusal");
    expect(alert.textContent).toContain(MAX_REPAIRS_REFUSAL);
    expect(sent).toHaveLength(1);
    expect(sent[0].AI_GENERATE_MAX_REPAIRS).toBe(9);
    expect(toastError).toHaveBeenCalledWith(CONFIG_SAVE_REFUSED_TOAST);
    expect(toastSuccess).not.toHaveBeenCalled();
  });
});
