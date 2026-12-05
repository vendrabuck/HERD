import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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
import { configSaveRefusalText } from "@/lib/errors";

// ADR 0016 phase 6 (issue #37): the config page renders the schema as it comes,
// so the OIDC group and the oidc method appear with no page code of their own.
// These fields are the config service's own entries (config_schema.py), trimmed
// to what the page reads.
const text = (key: string, label: string, extra: object = {}) => ({
  key,
  label,
  type: "string",
  required: false,
  group: "OIDC",
  secret: false,
  description: "",
  ...extra,
});
const SCHEMA = [
  {
    key: "AUTH_METHOD",
    label: "Authentication Method",
    type: "dropdown",
    required: false,
    group: "Authentication",
    secret: false,
    default: "local",
    options: ["local", "ldap", "oidc"],
    description: "",
  },
  text("LDAP_SERVER_URL", "LDAP Server URL", { group: "LDAP" }),
  text("OIDC_ISSUER", "Issuer URL"),
  text("OIDC_CLIENT_ID", "Client ID"),
  text("OIDC_CLIENT_SECRET", "Client Secret", { type: "password", secret: true }),
  text("OIDC_REDIRECT_URI", "Redirect URI"),
  text("OIDC_SCOPES", "Scopes", { default: "openid email profile" }),
  text("OIDC_ID_TOKEN_ALGORITHM", "ID Token Algorithm", {
    type: "dropdown",
    default: "RS256",
    options: ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"],
  }),
  text("OIDC_REQUIRE_HTTPS", "Require HTTPS", {
    type: "dropdown",
    default: "true",
    options: ["true", "false"],
  }),
];

function openEditor(values: Record<string, string>, save: () => Response) {
  const sent: Record<string, unknown>[] = [];
  server.use(
    http.get("/api/config/status", () =>
      HttpResponse.json({ configured: true, password_changed: true }),
    ),
    http.get("/api/config/schema", () => HttpResponse.json({ fields: SCHEMA })),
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
  const client = new QueryClient({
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
function control(label: string): HTMLInputElement | HTMLSelectElement {
  const field = screen.getByText(label, { selector: "label" }).parentElement as HTMLElement;
  return field.querySelector("input, select") as HTMLInputElement | HTMLSelectElement;
}

const saved = () => HttpResponse.json({ message: "Configuration saved" });

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
  useConfigStore.getState().clearConfigToken();
});

describe("ConfigPage OIDC settings (ADR 0016 phase 6)", () => {
  it("offers oidc as a method and renders the OIDC group after LDAP's", async () => {
    openEditor({ AUTH_METHOD: "local" }, saved);
    const method = (await waitFor(() => control("Authentication Method"))) as HTMLSelectElement;
    expect([...method.options].map((o) => o.value)).toEqual(["", "local", "ldap", "oidc"]);
    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(headings).toEqual(["Authentication", "LDAP", "OIDC"]);
    for (const label of ["Issuer URL", "Client ID", "Client Secret", "Redirect URI", "Scopes"]) {
      expect(control(label)).toBeTruthy();
    }
  });

  it("renders the client secret as a password input that shows the mask, never a value", async () => {
    openEditor({ AUTH_METHOD: "oidc", OIDC_CLIENT_SECRET: "********" }, saved);
    const secret = (await waitFor(() => control("Client Secret"))) as HTMLInputElement;
    expect(secret.type).toBe("password");
    expect(secret.placeholder).toBe("password");
    expect(secret.value).toBe("********");
  });

  it("submits the chosen method, every OIDC value, the defaults, and the untouched mask", async () => {
    const sent = openEditor({ AUTH_METHOD: "local", OIDC_CLIENT_SECRET: "********" }, saved);
    const method = (await waitFor(() => control("Authentication Method"))) as HTMLSelectElement;
    fireEvent.change(method, { target: { value: "oidc" } });
    fireEvent.change(control("Issuer URL"), {
      target: { value: "https://idp.example.com/realms/herd" },
    });
    fireEvent.change(control("Client ID"), { target: { value: "herd" } });
    fireEvent.change(control("Redirect URI"), {
      target: { value: "https://herd.example.com/api/auth/oidc/callback" },
    });
    fireEvent.change(control("ID Token Algorithm"), { target: { value: "ES256" } });
    fireEvent.change(control("Require HTTPS"), { target: { value: "false" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      AUTH_METHOD: "oidc",
      OIDC_ISSUER: "https://idp.example.com/realms/herd",
      OIDC_CLIENT_ID: "herd",
      OIDC_CLIENT_SECRET: "********",
      OIDC_REDIRECT_URI: "https://herd.example.com/api/auth/oidc/callback",
      OIDC_SCOPES: "openid email profile",
      OIDC_ID_TOKEN_ALGORITHM: "ES256",
      OIDC_REQUIRE_HTTPS: "false",
    });
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Configuration saved"));
  });

  it("names every refused setting when the save is refused", async () => {
    const errors = [
      "OIDC_ISSUER must be an absolute https URL",
      "OIDC_CLIENT_ID is required when AUTH_METHOD is oidc",
    ];
    openEditor({ AUTH_METHOD: "oidc" }, () =>
      HttpResponse.json({ detail: { errors } }, { status: 422 }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(errors.join("; ")));
  });

  it("names the refused settings on Save and Restart too, and restarts nothing", async () => {
    let applied = 0;
    server.use(
      http.post("/api/config/apply", () => {
        applied += 1;
        return HttpResponse.json({ restarted: [], errors: [] });
      }),
    );
    openEditor({ AUTH_METHOD: "oidc" }, () =>
      HttpResponse.json(
        { detail: { errors: ["OIDC_SCOPES must include openid when AUTH_METHOD is oidc"] } },
        { status: 422 },
      ),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Save and Restart" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "OIDC_SCOPES must include openid when AUTH_METHOD is oidc",
      ),
    );
    expect(applied).toBe(0);
    expect(within(document.body).queryByTestId("restart-result")).toBeNull();
  });
});

describe("configSaveRefusalText (OPS-CONFIG-35)", () => {
  const failure = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

  it.each([
    ["one entry", failure(422, { errors: ["A is required"] }), "A is required"],
    ["every entry, in order", failure(422, { errors: ["A x", "B y"] }), "A x; B y"],
    ["skipping empty and non-string entries", failure(422, { errors: ["", 3, "B y"] }), "B y"],
    ["no usable entry", failure(422, { errors: ["", null] }), null],
    ["a validation list", failure(422, [{ msg: "x" }]), null],
    ["a string detail", failure(422, "Settings must be valid UTF-8 text"), null],
    ["another status", failure(403, { errors: ["A is required"] }), null],
    ["no answer", new Error("Network Error"), null],
  ])("%s", (_name, err, expected) => {
    expect(configSaveRefusalText(err)).toBe(expected);
  });
});
