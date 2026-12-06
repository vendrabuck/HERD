// Shared harness for the config editor page tests: answers the config service's
// reads with a schema and stored values, renders ConfigPage signed in, and records
// the values of every save the page sends. A test that checks toasts mocks
// react-hot-toast in its own file.
import { http, HttpResponse } from "msw";
import { render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import { server } from "./mocks/server";
import { ConfigPage } from "@/pages/ConfigPage";
import { useConfigStore } from "@/stores/configStore";

export function openConfigEditor(
  schema: object[],
  values: Record<string, unknown>,
  save: () => Response,
): Record<string, unknown>[] {
  const sent: Record<string, unknown>[] = [];
  server.use(
    http.get("/api/config/status", () =>
      HttpResponse.json({ configured: true, password_changed: true }),
    ),
    http.get("/api/config/schema", () => HttpResponse.json({ fields: schema })),
    http.get("/api/config/settings", () => HttpResponse.json({ values })),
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

/** The control under a field's label (the page renders label, control, description). */
export function fieldControl(label: string): HTMLInputElement | HTMLSelectElement {
  const field = screen.getByText(label, { selector: "label" }).parentElement as HTMLElement;
  return field.querySelector("input, select") as HTMLInputElement | HTMLSelectElement;
}
