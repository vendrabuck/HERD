import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess },
}));

import { server } from "../mocks/server";
import { ConfigPage } from "@/pages/ConfigPage";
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
  const sent: Record<string, unknown>[] = [];
  server.use(
    http.get("/api/config/status", () =>
      HttpResponse.json({ configured: true, password_changed: true }),
    ),
    http.get("/api/config/schema", () => HttpResponse.json({ fields: SCHEMA })),
    http.get("/api/config/settings", () =>
      HttpResponse.json({ values: { AI_GENERATE_MAX_REPAIRS: 2 } }),
    ),
    http.get("/api/config/apply/last", () =>
      HttpResponse.json({ id: null, state: "none", result: null, finished_at: null }),
    ),
    http.put("/api/config/settings", async ({ request }) => {
      sent.push(((await request.json()) as { values: Record<string, unknown> }).values);
      return save();
    }),
  );
  useConfigStore.getState().setConfigToken("ct");
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConfigPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return sent;
}

function control(label: string): HTMLInputElement {
  const field = screen.getByText(label, { selector: "label" }).parentElement as HTMLElement;
  return field.querySelector("input") as HTMLInputElement;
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
