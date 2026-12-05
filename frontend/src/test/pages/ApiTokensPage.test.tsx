import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// The toast surface, spied so the tests can read every text a toast was given.
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
  },
}));

// The real auth store, so client.ts's request interceptor works and the
// secret-absence checks read the real store.
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { ApiTokensPage } from "@/pages/admin/ApiTokensPage";

const SECRET = "Zq9-raw-api-token-value-shown-exactly-once-7Kp";
const STAMP = "2030-01-01T00:00:00Z";

const USERS = [
  { id: "u-super", username: "root-admin", role: "superadmin", is_active: true },
  { id: "u-admin", username: "ci-admin", role: "admin", is_active: true },
  { id: "u-user", username: "ci-bot", role: "user", is_active: true },
  { id: "u-old", username: "old-bot", role: "user", is_active: false },
].map((u) => ({
  ...u,
  email: `${u.username}@example.com`,
  full_name: u.username,
  contact_email: null,
  phone: null,
  created_at: STAMP,
}));

function token(overrides: Record<string, unknown>) {
  return {
    id: "t-1",
    name: "nightly-ci",
    principal_id: "u-user",
    role: "user",
    is_active: true,
    expires_at: null,
    last_used_at: null,
    created_at: STAMP,
    ...overrides,
  };
}

let tokens: ReturnType<typeof token>[] = [];
let posts: unknown[] = [];
let deletes: string[] = [];
let createAnswer: () => Response | Promise<Response>;
let client: QueryClient;

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search + location.hash}</output>;
}

function renderPage() {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/admin/api-tokens"]}>
        <Routes>
          <Route
            path="*"
            element={
              <>
                <ApiTokensPage />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function signIn(role: string) {
  useAuthStore.setState({
    user: { id: "viewer", role, username: "viewer", email: "v@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

const consoleMethods = ["log", "info", "warn", "error", "debug"] as const;
let consoleSpies: ReturnType<typeof vi.spyOn>[] = [];

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  tokens = [];
  posts = [];
  deletes = [];
  window.localStorage.clear();
  window.sessionStorage.clear();
  createAnswer = () => {
    const body = posts[posts.length - 1] as Record<string, unknown>;
    const created = token({
      id: "t-new",
      name: body.name,
      principal_id: body.principal_id,
      role: body.role,
      expires_at: body.expires_at ?? null,
    });
    tokens = [created, ...tokens];
    const { is_active: _active, last_used_at: _used, created_at: _at, ...answer } = created;
    return HttpResponse.json({ ...answer, token: SECRET }, { status: 201 });
  };
  signIn("superadmin");
  server.use(
    http.get("/api/auth/tokens", () => HttpResponse.json(tokens)),
    http.post("/api/auth/tokens", async ({ request }) => {
      posts.push(await request.json());
      return createAnswer();
    }),
    http.delete("/api/auth/tokens/:id", ({ params }) => {
      deletes.push(String(params.id));
      tokens = tokens.map((t) => (t.id === params.id ? { ...t, is_active: false } : t));
      return new HttpResponse(null, { status: 204 });
    }),
    http.get("/api/auth/users", () =>
      HttpResponse.json({ items: USERS, total: USERS.length, skip: 0, limit: 500 }),
    ),
  );
  consoleSpies = consoleMethods.map((m) => vi.spyOn(console, m));
});

afterEach(() => {
  consoleSpies.forEach((s) => s.mockRestore());
});

// Every string reachable from a value, objects, arrays, Maps and Sets
// included, without tripping on cycles.
function stringsIn(value: unknown, seen = new Set<unknown>()): string[] {
  if (typeof value === "string") return [value];
  if (value === null || typeof value !== "object" || seen.has(value)) return [];
  seen.add(value);
  const parts: unknown[] =
    value instanceof Map
      ? [...value.keys(), ...value.values()]
      : value instanceof Set
        ? [...value]
        : Object.values(value as Record<string, unknown>);
  return parts.flatMap((part) => stringsIn(part, seen));
}

const storeModules = import.meta.glob<Record<string, unknown>>("/src/stores/*.ts", { eager: true });

/** Every place IAM-APITOK-13 forbids the raw token, read now. */
function placesHoldingSecret(): string[] {
  const found: string[] = [];
  const holds = (v: unknown) => stringsIn(v).some((s) => s.includes(SECRET));
  if (holds(client.getQueryCache().getAll().map((q) => q.state))) found.push("query cache");
  if (holds(client.getMutationCache().getAll().map((m) => m.state))) found.push("mutation cache");
  for (const [file, mod] of Object.entries(storeModules)) {
    for (const [name, exported] of Object.entries(mod)) {
      const getState = (exported as { getState?: () => unknown })?.getState;
      if (typeof getState === "function" && holds(getState())) found.push(`${file} ${name}`);
    }
  }
  for (const storage of [window.localStorage, window.sessionStorage]) {
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i) ?? "";
      if (key.includes(SECRET) || (storage.getItem(key) ?? "").includes(SECRET)) found.push("storage");
    }
  }
  if (window.location.href.includes(SECRET)) found.push("window location");
  if (screen.getByTestId("location").textContent?.includes(SECRET)) found.push("router location");
  if (holds([...toastSuccess.mock.calls, ...toastError.mock.calls])) found.push("toast");
  if (holds(consoleSpies.map((s) => s.mock.calls))) found.push("console");
  if (document.title.includes(SECRET)) found.push("document title");
  return found;
}

async function openCreate() {
  fireEvent.click(screen.getByRole("button", { name: "Create Token" }));
  const dialog = await screen.findByRole("dialog", { name: "Create API token" });
  // The principal picker fills once the account list answers.
  await within(dialog).findByRole("option", { name: "ci-bot (user)" });
  return dialog;
}

function fillForm(dialog: HTMLElement, values: { name?: string; principal?: string; role?: string }) {
  if (values.name !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: values.name } });
  }
  if (values.principal !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Principal"), { target: { value: values.principal } });
  }
  if (values.role !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Role"), { target: { value: values.role } });
  }
}

async function createToken() {
  const dialog = await openCreate();
  fillForm(dialog, { name: "deploy-bot", principal: "u-admin", role: "admin" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
  return screen.findByRole("dialog", { name: "API token created" });
}

function optionLabels(select: HTMLElement): string[] {
  return within(select).getAllByRole("option").map((o) => o.textContent ?? "");
}

describe("ApiTokensPage list (IAM-APITOK-12)", () => {
  it("renders one row per token with principal, role, and status, and Revoke only on rows not revoked", async () => {
    tokens = [
      token({ id: "t-a", name: "active-token", principal_id: "u-admin", role: "admin", expires_at: "2999-01-01T00:00:00Z" }),
      token({ id: "t-e", name: "expired-token", expires_at: "2000-01-01T00:00:00Z", last_used_at: STAMP }),
      token({ id: "t-r", name: "revoked-token", is_active: false }),
      token({ id: "t-x", name: "revoked-and-expired", is_active: false, expires_at: "2000-01-01T00:00:00Z" }),
      token({ id: "t-o", name: "orphan-token", principal_id: "99999999-0000-0000-0000-000000000000" }),
    ];
    renderPage();
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Name",
      "Principal",
      "Role",
      "Status",
      "Expires",
      "Last Used",
      "Created",
      "Actions",
    ]);
    const row = (name: string) => screen.getByRole("cell", { name }).closest("tr") as HTMLElement;
    await waitFor(() => expect(within(row("active-token")).getByText("ci-admin")).toBeInTheDocument());

    expect(within(row("active-token")).getByText("Active")).toBeInTheDocument();
    expect(within(row("active-token")).getByText("admin")).toBeInTheDocument();
    expect(within(row("expired-token")).getByText("Expired")).toBeInTheDocument();
    expect(within(row("revoked-token")).getByText("Revoked")).toBeInTheDocument();
    expect(within(row("revoked-and-expired")).getByText("Revoked")).toBeInTheDocument();
    // An account the list does not hold shows its id's first 8 characters.
    expect(within(row("orphan-token")).getByText("99999999...")).toBeInTheDocument();
    // No expiry and never used both read "Never".
    expect(within(row("revoked-token")).getAllByText("Never")).toHaveLength(2);

    for (const name of ["active-token", "expired-token", "orphan-token"]) {
      expect(within(row(name)).getByRole("button", { name: `Revoke API token ${name}` })).toBeInTheDocument();
    }
    for (const name of ["revoked-token", "revoked-and-expired"]) {
      expect(within(row(name)).queryByRole("button", { name: /Revoke/ })).not.toBeInTheDocument();
    }
  });

  it("an empty list shows the empty state, not a table", async () => {
    renderPage();
    expect(await screen.findByText("No API tokens yet")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});

describe("ApiTokensPage one-time token display (IAM-APITOK-13)", () => {
  it("shows the token once with copy and the warning, and holds it nowhere else, before or after close", async () => {
    renderPage();
    await screen.findByText("No API tokens yet");
    const shown = await createToken();

    expect(posts).toEqual([{ name: "deploy-bot", principal_id: "u-admin", role: "admin" }]);
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
    expect(within(shown).getByRole("button", { name: "Copy API token" })).toHaveFocus();
    expect(within(shown).getByText(/You will not see it again/)).toBeInTheDocument();
    expect(within(shown).getByText("deploy-bot")).toBeInTheDocument();
    expect(toastSuccess).toHaveBeenCalledWith("API token created");
    // The list refetched and shows the new row, without the token.
    expect(await screen.findByRole("cell", { name: "deploy-bot" })).toBeInTheDocument();
    expect(screen.getByRole("table").textContent).not.toContain(SECRET);

    // While it is on screen, the dialog is the only holder.
    expect(placesHoldingSecret()).toEqual([]);

    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog", { name: "API token created" })).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingSecret()).toEqual([]);

    // Reopening starts an empty form; the token does not come back.
    const again = await openCreate();
    expect(within(again).getByLabelText("Name")).toHaveValue("");
    expect(within(again).getByLabelText("Principal")).toHaveValue("");
    expect(document.body.innerHTML).not.toContain(SECRET);
  });

  it.each([
    ["Done", (d: HTMLElement) => fireEvent.click(within(d).getByRole("button", { name: "Done" }))],
    ["the close button", (d: HTMLElement) => fireEvent.click(within(d).getByRole("button", { name: "Close dialog" }))],
    ["Escape", (d: HTMLElement) => fireEvent(d, new Event("cancel", { cancelable: true }))],
  ])("closing with %s drops the token from the document", async (_how, close) => {
    renderPage();
    const shown = await createToken();
    expect(document.body.innerHTML).toContain(SECRET);
    close(shown);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingSecret()).toEqual([]);
  });

  it("does not close while the create request is in flight, so its answer is still shown", async () => {
    let release: () => void = () => {};
    const answer = createAnswer;
    createAnswer = async () => {
      await new Promise<void>((resolve) => {
        release = resolve;
      });
      return answer();
    };
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();

    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBeInTheDocument();

    await act(async () => {
      release();
    });
    const shown = await screen.findByRole("dialog", { name: "API token created" });
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
  });

  it("sends the expiry as the instant the local field names", async () => {
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "expiring", principal: "u-user" });
    fireEvent.change(within(dialog).getByLabelText("Expires (optional)"), {
      target: { value: "2031-03-04T05:06" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await screen.findByRole("dialog", { name: "API token created" });
    const sent = posts[0] as { expires_at: string };
    const back = new Date(sent.expires_at);
    expect(sent.expires_at.endsWith("Z")).toBe(true);
    expect([back.getFullYear(), back.getMonth(), back.getDate(), back.getHours(), back.getMinutes()]).toEqual([
      2031, 2, 4, 5, 6,
    ]);
  });
});

describe("ApiTokensPage create form mirrors the server's role rules (IAM-APITOK-14)", () => {
  it("an admin is offered no superadmin principal and no superadmin role", async () => {
    signIn("admin");
    renderPage();
    const dialog = await openCreate();
    expect(optionLabels(within(dialog).getByLabelText("Principal"))).toEqual([
      "Select an account",
      "ci-admin (admin)",
      "ci-bot (user)",
      "old-bot (user, inactive)",
    ]);
    fillForm(dialog, { principal: "u-admin" });
    expect(optionLabels(within(dialog).getByLabelText("Role"))).toEqual(["user", "admin"]);
    fillForm(dialog, { principal: "u-user" });
    expect(optionLabels(within(dialog).getByLabelText("Role"))).toEqual(["user"]);
  });

  it("a superadmin is offered every account, and roles up to the principal's", async () => {
    renderPage();
    const dialog = await openCreate();
    expect(optionLabels(within(dialog).getByLabelText("Principal"))).toEqual([
      "Select an account",
      "ci-admin (admin)",
      "ci-bot (user)",
      "old-bot (user, inactive)",
      "root-admin (superadmin)",
    ]);
    fillForm(dialog, { principal: "u-super" });
    expect(optionLabels(within(dialog).getByLabelText("Role"))).toEqual(["user", "admin", "superadmin"]);
  });

  it("the role waits for a principal, and falls back to user when the new principal cannot carry it", async () => {
    renderPage();
    const dialog = await openCreate();
    const roleSelect = within(dialog).getByLabelText("Role");
    expect(roleSelect).toBeDisabled();
    fillForm(dialog, { principal: "u-super", role: "superadmin" });
    expect(roleSelect).toHaveValue("superadmin");
    fillForm(dialog, { principal: "u-admin" });
    expect(roleSelect).toHaveValue("user");
    fillForm(dialog, { role: "admin" });
    fillForm(dialog, { principal: "u-super" });
    expect(roleSelect).toHaveValue("admin");
  });

  it("sends the role the select shows after the principal changes, never a role the new principal cannot carry", async () => {
    // A select whose value matches no option shows its first option, so the
    // displayed value alone cannot prove the fallback: the request body does.
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "fallback", principal: "u-super", role: "superadmin" });
    fillForm(dialog, { principal: "u-user" });
    expect(within(dialog).getByLabelText("Role")).toHaveValue("user");
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await screen.findByRole("dialog", { name: "API token created" });
    expect(posts).toEqual([{ name: "fallback", principal_id: "u-user", role: "user" }]);
  });

  it("an inactive account can be the principal, as the server allows", async () => {
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "dormant", principal: "u-old" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await screen.findByRole("dialog", { name: "API token created" });
    expect(posts).toEqual([{ name: "dormant", principal_id: "u-old", role: "user" }]);
  });

  it("a failed account list shows the load error inside the dialog", async () => {
    server.use(
      http.get("/api/auth/users", () => HttpResponse.json({ detail: "auth is down" }, { status: 503 })),
    );
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Create Token" }));
    const dialog = await screen.findByRole("dialog", { name: "Create API token" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Could not load accounts. auth is down");
  });
});

describe("ApiTokensPage create refusals", () => {
  it.each([
    ["no name", { principal: "u-user" }, "Name is required"],
    ["no principal", { name: "x" }, "Principal is required"],
  ])("%s is refused in a toast, with no request", async (_case, values, message) => {
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, values);
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await flushPending();
    expect(toastError).toHaveBeenCalledWith(message);
    expect(posts).toEqual([]);
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBeInTheDocument();
  });

  it("a half-typed expiry is refused, never sent as a token that never expires", async () => {
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "x", principal: "u-user" });
    const expiry = within(dialog).getByLabelText("Expires (optional)");
    Object.defineProperty(expiry, "validity", { value: { badInput: true }, configurable: true });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await flushPending();
    expect(toastError).toHaveBeenCalledWith("Enter a complete expiry date and time, or clear the field");
    expect(posts).toEqual([]);
  });

  it.each([
    [
      "a 422 validation list",
      422,
      {
        detail: [
          {
            type: "string_too_long",
            loc: ["body", "name"],
            msg: "String should have at most 100 characters",
            input: "x",
          },
        ],
      },
      "name: String should have at most 100 characters",
    ],
    [
      "a 403 rank refusal",
      403,
      { detail: "Cannot mint a token whose role or principal exceeds your own role" },
      "Cannot mint a token whose role or principal exceeds your own role",
    ],
    [
      "a 400 role refusal",
      400,
      { detail: "Token role cannot exceed the principal's role" },
      "Token role cannot exceed the principal's role",
    ],
    ["a 404 principal", 404, { detail: "Principal user not found" }, "Principal user not found"],
  ])("%s shows the server's text and keeps the form", async (_case, status, body, text) => {
    createAnswer = () => HttpResponse.json(body, { status });
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "kept-name", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBeInTheDocument();
    expect(within(dialog).getByLabelText("Name")).toHaveValue("kept-name");
    expect(toastSuccess).not.toHaveBeenCalled();
  });
});

describe("ApiTokensPage revoke (IAM-APITOK-12)", () => {
  beforeEach(() => {
    tokens = [token({ id: "t-1", name: "nightly-ci" })];
  });

  it("asks first, and Cancel sends nothing", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke API token nightly-ci" }));
    const confirm = screen.getByRole("dialog", { name: "Revoke API token" });
    expect(confirm).toHaveAccessibleDescription(/^Revoke "nightly-ci"\? It can no longer be exchanged/);
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await flushPending();
    expect(deletes).toEqual([]);
    expect(screen.queryByRole("dialog", { name: "Revoke API token" })).not.toBeInTheDocument();
  });

  it("Revoke revokes that token, toasts, and the row turns Revoked with no action", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke API token nightly-ci" }));
    fireEvent.click(
      within(screen.getByRole("dialog", { name: "Revoke API token" })).getByRole("button", { name: "Revoke" }),
    );
    await waitFor(() => expect(deletes).toEqual(["t-1"]));
    expect(toastSuccess).toHaveBeenCalledWith("API token revoked");
    expect(await screen.findByText("Revoked")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Revoke API token nightly-ci" })).not.toBeInTheDocument();
  });

  it("a failed revoke shows the server's text", async () => {
    server.use(
      http.delete("/api/auth/tokens/:id", () =>
        HttpResponse.json({ detail: "Not enough permissions" }, { status: 403 }),
      ),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke API token nightly-ci" }));
    fireEvent.click(
      within(screen.getByRole("dialog", { name: "Revoke API token" })).getByRole("button", { name: "Revoke" }),
    );
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Not enough permissions"));
    expect(screen.getByText("Active")).toBeInTheDocument();
  });
});
