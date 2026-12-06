import { HttpResponse } from "msw";
import { screen, fireEvent, waitFor, within } from "@testing-library/react";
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

// Issue #1752 (OPS-CONFIG-36): the config service accepts LOG_LEVEL in any case and
// as WARN or FATAL, which the dropdown does not list, and a file from before the
// rule may hold a value no option names. The page shows such a stored value as
// itself. These are the config service's own entries (config_schema.py), trimmed to
// what the page reads.
const dropdown = (key: string, label: string, options: string[], dflt: string) => ({
  key,
  label,
  type: "dropdown",
  required: false,
  group: "Logging",
  secret: false,
  default: dflt,
  options,
  description: "",
});
const LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];
const SCHEMA = [
  dropdown("LOG_LEVEL", "Log Level", LEVELS, "INFO"),
  dropdown("AI_PROVIDER", "AI Provider", ["anthropic", "openai_compat"], "anthropic"),
];
const LOG_LEVEL_REFUSAL =
  "LOG_LEVEL must be a logging level name in any case: DEBUG, INFO, WARNING, ERROR, " +
  "CRITICAL, NOTSET, WARN, or FATAL";

function openEditor(stored: Record<string, unknown>, save: () => Response) {
  return openConfigEditor(SCHEMA, stored, save);
}

function select(label: string): HTMLSelectElement {
  const control = fieldControl(label);
  expect(control).toBeInstanceOf(HTMLSelectElement);
  return control as HTMLSelectElement;
}

function optionValues(el: HTMLSelectElement): string[] {
  return within(el)
    .getAllByRole("option")
    .map((o) => (o as HTMLOptionElement).value);
}

const saved = () => HttpResponse.json({ message: "Configuration saved" });

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
  useConfigStore.getState().clearConfigToken();
});

describe("ConfigPage dropdown with a stored value it does not list (issue #1752)", () => {
  it.each(["debug", "WARN", "Info"])(
    "shows a stored LOG_LEVEL of %s as itself and a save sends it unchanged",
    async (level) => {
      const sent = openEditor({ LOG_LEVEL: level, AI_PROVIDER: "anthropic" }, saved);
      const el = await waitFor(() => select("Log Level"));
      expect(el.value).toBe(level);
      expect(el.selectedOptions[0].textContent).toBe(level);
      expect(optionValues(el)).toEqual(["", level, ...LEVELS]);
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(sent).toHaveLength(1));
      expect(sent[0].LOG_LEVEL).toBe(level);
      await waitFor(() => expect(toastSuccess).toHaveBeenCalled());
    },
  );

  it("adds no option for a stored value the dropdown lists", async () => {
    openEditor({ LOG_LEVEL: "WARNING", AI_PROVIDER: "anthropic" }, saved);
    const el = await waitFor(() => select("Log Level"));
    expect(el.value).toBe("WARNING");
    expect(optionValues(el)).toEqual(["", ...LEVELS]);
    expect(optionValues(select("AI Provider"))).toEqual(["", "anthropic", "openai_compat"]);
  });

  it("drops the stored value's option once another is picked, so it cannot be picked back", async () => {
    const sent = openEditor({ LOG_LEVEL: "debug", AI_PROVIDER: "anthropic" }, saved);
    const el = await waitFor(() => select("Log Level"));
    fireEvent.change(el, { target: { value: "ERROR" } });
    expect(el.value).toBe("ERROR");
    expect(optionValues(el)).toEqual(["", ...LEVELS]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].LOG_LEVEL).toBe("ERROR");
  });

  it("shows any dropdown's unlisted stored value, and a save that sends a refused one shows the refusal", async () => {
    const sent = openEditor({ LOG_LEVEL: "verbose", AI_PROVIDER: "openai" }, () =>
      HttpResponse.json(
        {
          detail: {
            errors: ["AI_PROVIDER must be one of anthropic, openai_compat", LOG_LEVEL_REFUSAL],
          },
        },
        { status: 422 },
      ),
    );
    const provider = await waitFor(() => select("AI Provider"));
    expect(provider.value).toBe("openai");
    expect(optionValues(provider)).toEqual(["", "openai", "anthropic", "openai_compat"]);
    expect(select("Log Level").value).toBe("verbose");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const alert = await screen.findByTestId("save-refusal");
    expect(alert.textContent).toContain(LOG_LEVEL_REFUSAL);
    expect(sent).toHaveLength(1);
    expect([sent[0].LOG_LEVEL, sent[0].AI_PROVIDER]).toEqual(["verbose", "openai"]);
  });
});
