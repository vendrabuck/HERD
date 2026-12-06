import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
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
import { CONFIG_SAVE_REFUSED_TOAST, configSaveRefusalText } from "@/lib/errors";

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

  // Seven refused settings, as the config service words them: about 800 characters
  // joined, too long to read in a toast's few seconds.
  const SEVEN = [
    "OIDC_ISSUER must be an absolute https URL (http when OIDC_REQUIRE_HTTPS is false) with a host, in printable ASCII, with no user name or password, no query or fragment, and no .. path segment when AUTH_METHOD is oidc",
    "OIDC_CLIENT_ID is required when AUTH_METHOD is oidc",
    "OIDC_CLIENT_SECRET is required when AUTH_METHOD is oidc",
    "OIDC_REDIRECT_URI must be an absolute https URL (http when OIDC_REQUIRE_HTTPS is false) with a host, in printable ASCII, with no user name or password, no query or fragment, and no .. path segment, whose path ends in /oidc/callback and holds only letters, digits, and - . _ ~ / % when AUTH_METHOD is oidc",
    "OIDC_SCOPES must include openid when AUTH_METHOD is oidc",
    "OIDC_USERNAME_CLAIM is required when AUTH_METHOD is oidc",
    "OIDC_EMAIL_CLAIM is required when AUTH_METHOD is oidc",
  ];
  const refusedWith = (errors: string[]) => () =>
    HttpResponse.json({ detail: { errors } }, { status: 422 });
  const refusal = () => screen.queryByTestId("save-refusal");

  it("names every refused setting above the buttons, where it stays, when the save is refused", async () => {
    openEditor({ AUTH_METHOD: "oidc" }, refusedWith(SEVEN));
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    const shown = await screen.findByRole("alert");
    expect(shown).toBe(refusal());
    expect(shown.textContent).toBe("Configuration not saved" + SEVEN.join("; "));
    for (const message of SEVEN) expect(shown.textContent).toContain(message);
    // The text comes through as text, never markup.
    expect(shown.querySelectorAll("p")).toHaveLength(2);
    // It sits above the Save buttons, not over them.
    const save = screen.getByRole("button", { name: "Save" });
    expect(shown.compareDocumentPosition(save) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith(CONFIG_SAVE_REFUSED_TOAST);
  });

  it("renders a refusal that looks like markup as text", async () => {
    const hostile = "OIDC_ISSUER <b>bold</b> <img src=x onerror=alert(1)>";
    openEditor({ AUTH_METHOD: "oidc" }, refusedWith([hostile]));
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    const shown = await screen.findByRole("alert");
    expect(shown.textContent).toBe("Configuration not saved" + hostile);
    expect(shown.querySelector("b, img")).toBeNull();
  });

  it("clears the refusal when a setting is edited", async () => {
    openEditor({ AUTH_METHOD: "oidc" }, refusedWith(SEVEN));
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    await screen.findByRole("alert");
    fireEvent.change(control("Client ID"), { target: { value: "herd" } });
    expect(refusal()).toBeNull();
  });

  it("clears the refusal on the next save, and shows the new one if that is refused too", async () => {
    const answers = [refusedWith(SEVEN), refusedWith([SEVEN[1]]), saved];
    openEditor({ AUTH_METHOD: "oidc" }, () => answers.shift()!());
    const save = await screen.findByRole("button", { name: "Save" });
    fireEvent.click(save);
    await waitFor(() => expect(refusal()?.textContent).toContain(SEVEN[0]));
    fireEvent.click(save);
    await waitFor(() => expect(refusal()?.textContent).toBe("Configuration not saved" + SEVEN[1]));
    fireEvent.click(save);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Configuration saved"));
    expect(refusal()).toBeNull();
  });

  it("clears the refusal when the next save fails another way, which a toast reports", async () => {
    const answers = [
      refusedWith(SEVEN),
      () => HttpResponse.json({ detail: "Internal Server Error" }, { status: 500 }),
    ];
    openEditor({ AUTH_METHOD: "oidc" }, () => answers.shift()!());
    const save = await screen.findByRole("button", { name: "Save" });
    fireEvent.click(save);
    await screen.findByRole("alert");
    fireEvent.click(save);
    await waitFor(() => expect(toastError).toHaveBeenLastCalledWith("Internal Server Error"));
    expect(refusal()).toBeNull();
  });

  it("clears the refusal when Save and Restart saves", async () => {
    server.use(
      http.post("/api/config/apply", () => HttpResponse.json({ restarted: ["auth"], errors: [] })),
    );
    const answers = [refusedWith(SEVEN), saved];
    openEditor({ AUTH_METHOD: "oidc" }, () => answers.shift()!());
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    await screen.findByRole("alert");
    fireEvent.click(screen.getByRole("button", { name: "Save and Restart" }));
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Configuration saved, restarting services..."),
    );
    expect(refusal()).toBeNull();
  });

  it("names the refused settings on Save and Restart too, and restarts nothing", async () => {
    let applied = 0;
    server.use(
      http.post("/api/config/apply", () => {
        applied += 1;
        return HttpResponse.json({ restarted: [], errors: [] });
      }),
    );
    openEditor(
      { AUTH_METHOD: "oidc" },
      refusedWith(["OIDC_SCOPES must include openid when AUTH_METHOD is oidc"]),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Save and Restart" }));
    const shown = await screen.findByRole("alert");
    expect(shown.textContent).toBe(
      "Configuration not saved" + "OIDC_SCOPES must include openid when AUTH_METHOD is oidc",
    );
    expect(toastError).toHaveBeenCalledWith(CONFIG_SAVE_REFUSED_TOAST);
    expect(applied).toBe(0);
    expect(within(document.body).queryByTestId("restart-result")).toBeNull();
  });

  it("shows the config service's reason, and no form, when the read names a second spelling", async () => {
    const detail =
      "AUTH_METHOD is also in config.json as auth_method, a second spelling the config service refuses; remove auth_method from /data/herd-config/config.json by hand";
    openEditor({}, saved);
    server.use(
      http.get("/api/config/settings", () => HttpResponse.json({ detail }, { status: 409 })),
    );
    const shown = await screen.findByRole("alert");
    expect(shown.textContent).toContain(`Could not load the saved configuration. ${detail}`);
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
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
