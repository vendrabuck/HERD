import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// The toast surface, spied so the tests can read every text a toast was given.
const toastSuccess = vi.fn();
const toastError = vi.fn();
const toastDismiss = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: (...args: unknown[]) => toastDismiss(...args),
  },
}));

// The real auth store, so client.ts's request interceptor works and the
// secret-absence checks read the real store.
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { MemoryDataRouter } from "../dataRouter";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { TEST_TOAST, renderedToast, toastText } from "../toastText";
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

// The router location as text, its state included: the memory router never
// writes window.history, so this is where a secret put in router state shows.
function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location">
      {location.pathname + location.search + location.hash + " " + JSON.stringify(location.state ?? null)}
    </output>
  );
}

// An in-app navigation away from the page, as a nav link would send it.
function LeaveButton() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate("/elsewhere")}>
      go elsewhere
    </button>
  );
}

// A data router, as the app uses: the page's leave guard calls useBlocker.
function renderPage() {
  client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={["/admin/api-tokens"]}>
        <Routes>
          <Route path="/admin/api-tokens" element={<ApiTokensPage />} />
          <Route path="/elsewhere" element={<p>elsewhere page</p>} />
        </Routes>
        <LocationProbe />
        <LeaveButton />
      </MemoryDataRouter>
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

let leakWatch: LeakWatch;

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  toastDismiss.mockClear();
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
  leakWatch = startLeakWatch();
});

afterEach(() => {
  stopLeakWatch(leakWatch);
});

/**
 * Every place IAM-APITOK-13 forbids the raw token that a test can read, read
 * now (the shared check in ../secretLeaks.ts says what it cannot see).
 */
function placesHoldingToken(secret = SECRET): string[] {
  return placesHoldingSecret(secret, {
    client,
    toastCalls: [...toastSuccess.mock.calls, ...toastError.mock.calls],
    watch: leakWatch,
    shownField: "API token",
  });
}

/** Each error toast's text (a render function's rendered text, its Dismiss left out) and options. */
function errorToasts(): { text: string; options: unknown }[] {
  return toastError.mock.calls.map(([message, options]) => ({ text: toastText(message), options }));
}

// The toasts that say a token may exist unseen never time out.
const UNTIL_DISMISSED = { duration: Infinity };
// The late-answer toast names the token between U+2068 and U+2069, the
// plain-text form of <bdi>, and breaks a long name inside the toast.
const LATE_OPTIONS = { className: "[overflow-wrap:anywhere]", duration: Infinity };
const LATE_TOAST = {
  text: 'API token "\u2068slow-bot\u2069" was created but could not be shown. Revoke it and create another.',
  options: LATE_OPTIONS,
};

/** The toast's message renders a button named Dismiss, which dismisses that toast. */
function expectDismissible(message: unknown) {
  const view = render(<>{renderedToast(message)}</>);
  toastDismiss.mockClear();
  fireEvent.click(within(view.container).getByRole("button", { name: "Dismiss" }));
  expect(toastDismiss.mock.calls).toEqual([[TEST_TOAST.id]]);
  view.unmount();
}

async function openCreate() {
  fireEvent.click(screen.getByRole("button", { name: "Create Token" }));
  const dialog = await screen.findByRole("dialog", { name: "Create API token" });
  // The principal picker fills once the account list answers.
  await within(dialog).findByRole("option", { name: (_name, element) => (element as HTMLOptionElement).value === "u-user" });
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

// The facts shown beside the new token, by their labels.
function summary(shown: HTMLElement): Record<string, string> {
  const facts: Record<string, string> = {};
  for (const term of shown.querySelectorAll("dt")) {
    facts[term.textContent ?? ""] = term.nextElementSibling?.textContent ?? "";
  }
  return facts;
}

// Hold every later create answer; the returned function answers the latest
// request to arrive.
function holdCreate(): () => Promise<void> {
  let release: () => void = () => {};
  const answer = createAnswer;
  createAnswer = async () => {
    await new Promise<void>((resolve) => {
      release = resolve;
    });
    return answer();
  };
  return () =>
    act(async () => {
      release();
    });
}

const QUESTION = { name: "Leave without saving?" };

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

function optionLabels(select: HTMLElement): string[] {
  return within(select).getAllByRole("option").map((o) => o.textContent ?? "");
}

describe("ApiTokensPage list (IAM-APITOK-12)", () => {
  it("renders one row per token with principal, role, and status, and Revoke only on rows not revoked", async () => {
    // Served in no order of name, status, or creation time: the page keeps
    // the route's order (IAM-APITOK-12).
    tokens = [
      token({ id: "t-a", name: "active-token", principal_id: "u-admin", role: "admin", expires_at: "2999-01-01T00:00:00Z", created_at: "2030-01-02T00:00:00Z" }),
      token({ id: "t-e", name: "expired-token", expires_at: "2000-01-01T00:00:00Z", last_used_at: STAMP, created_at: "2030-01-05T00:00:00Z" }),
      token({ id: "t-r", name: "revoked-token", is_active: false, created_at: "2030-01-01T00:00:00Z" }),
      token({ id: "t-x", name: "revoked-and-expired", is_active: false, expires_at: "2000-01-01T00:00:00Z", created_at: "2030-01-04T00:00:00Z" }),
      token({ id: "t-o", name: "orphan-token", principal_id: "99999999-0000-0000-0000-000000000000", created_at: "2030-01-03T00:00:00Z" }),
    ];
    renderPage();
    const table = await screen.findByRole("table");
    const bodyRows = within(table).getAllByRole("row").slice(1);
    expect(bodyRows.map((r) => within(r).getAllByRole("cell")[0].textContent)).toEqual([
      "active-token",
      "expired-token",
      "revoked-token",
      "revoked-and-expired",
      "orphan-token",
    ]);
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
    // An account the list does not hold reads as words, its id in the tooltip (issue #2152).
    expect(within(row("orphan-token")).getByText("Unknown account")).toHaveAttribute(
      "title",
      "Account id 99999999-0000-0000-0000-000000000000",
    );
    expect(row("orphan-token")).not.toHaveTextContent(/9999/);
    // No expiry and never used both read "Never".
    expect(within(row("revoked-token")).getAllByText("Never")).toHaveLength(2);

    for (const name of ["active-token", "expired-token", "orphan-token"]) {
      expect(within(row(name)).getByRole("button", { name: `Revoke API token ${name}` })).toBeInTheDocument();
    }
    for (const name of ["revoked-token", "revoked-and-expired"]) {
      expect(within(row(name)).queryByRole("button", { name: /Revoke/ })).not.toBeInTheDocument();
    }
  });

  it("marks the principal of a token whose account is inactive, which the exchange refuses whatever the status", async () => {
    tokens = [
      token({ id: "t-d", name: "dormant-active", principal_id: "u-old" }),
      token({ id: "t-v", name: "dormant-revoked", principal_id: "u-old", is_active: false }),
      token({ id: "t-l", name: "live-token", principal_id: "u-user" }),
    ];
    renderPage();
    await screen.findByRole("table");
    const principalCell = (name: string) =>
      within(screen.getByRole("cell", { name }).closest("tr") as HTMLElement).getAllByRole("cell")[1];
    await waitFor(() => expect(principalCell("dormant-active")).toHaveTextContent("old-bot(account inactive)"));
    const dormantRow = screen.getByRole("cell", { name: "dormant-active" }).closest("tr") as HTMLElement;
    expect(within(dormantRow).getByText("Active")).toBeInTheDocument();
    expect(principalCell("dormant-revoked")).toHaveTextContent("old-bot(account inactive)");
    expect(principalCell("live-token").textContent).toBe("ci-bot");
  });

  it("an empty list shows the empty state, not a table", async () => {
    renderPage();
    expect(await screen.findByText("No API tokens yet")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});

describe("ApiTokensPage one-time token display (IAM-APITOK-13)", () => {
  it("says Unknown account for a created token whose principal the account list lacks, never its id (issue #2152)", async () => {
    const other = "5c1fa0de-1111-4222-8333-444455556666";
    createAnswer = () =>
      HttpResponse.json({ ...token({ id: "t-new", name: "deploy-bot", principal_id: other }), token: SECRET }, { status: 201 });
    renderPage();
    await screen.findByText("No API tokens yet");
    const shown = await createToken();
    expect(summary(shown).Principal).toBe("Unknown account");
    expect(within(shown).getByText("Unknown account")).toHaveAttribute("title", `Account id ${other}`);
  });

  it("shows the token once with copy and the warning, and holds it nowhere else, before or after close", async () => {
    renderPage();
    await screen.findByText("No API tokens yet");
    const shown = await createToken();

    expect(posts).toEqual([{ name: "deploy-bot", principal_id: "u-admin", role: "admin" }]);
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
    expect(within(shown).getByRole("button", { name: "Copy API token" })).toHaveFocus();
    expect(within(shown).getByText(/You will not see it again/)).toBeInTheDocument();
    expect(summary(shown)).toEqual({ Name: "deploy-bot", Principal: "ci-admin", Role: "admin", Expires: "Never" });
    expect(toastSuccess).toHaveBeenCalledWith("API token created");
    // The list refetched and shows the new row, without the token.
    expect(await screen.findByRole("cell", { name: "deploy-bot" })).toBeInTheDocument();
    expect(screen.getByRole("table").textContent).not.toContain(SECRET);

    // While it is on screen, the dialog is the only holder.
    expect(placesHoldingToken()).toEqual([]);

    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog", { name: "API token created" })).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingToken()).toEqual([]);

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
    expect(placesHoldingToken()).toEqual([]);
  });

  it("a token holding characters that markup escapes is held nowhere else either", async () => {
    // Serialized markup writes & < > and " as entities, so only the escaped
    // form of this value is in the document's markup.
    const MARKUP_SECRET = 'Zq9&token<with>"markup"-7Kp';
    const answer = createAnswer;
    createAnswer = async () => {
      const body = (await (await answer()).json()) as Record<string, unknown>;
      return HttpResponse.json({ ...body, token: MARKUP_SECRET }, { status: 201 });
    };
    renderPage();
    const shown = await createToken();
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(MARKUP_SECRET);
    expect(document.documentElement.outerHTML).not.toContain(MARKUP_SECRET);
    expect(document.documentElement.outerHTML).toContain("Zq9&amp;token&lt;with&gt;&quot;markup&quot;-7Kp");
    expect(placesHoldingToken(MARKUP_SECRET)).toEqual([]);
    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "API token created" })).not.toBeInTheDocument());
    expect(placesHoldingToken(MARKUP_SECRET)).toEqual([]);
  });

  it("does not close while the create request is in flight, so its answer is still shown", async () => {
    const release = holdCreate();
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    const creating = await within(dialog).findByRole("button", { name: "Creating..." });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    // A second click cannot send a second request.
    expect(creating).toBeDisabled();
    fireEvent.click(creating);

    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBeInTheDocument();

    await release();
    const shown = await screen.findByRole("dialog", { name: "API token created" });
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(1);
  });

  it("stays open through repeated Escapes and a native close while the request is out, and shows its answer", async () => {
    const release = holdCreate();
    renderPage();
    const dialog = (await openCreate()) as HTMLDialogElement;
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    const create = within(dialog).getByRole("button", { name: "Create" });
    create.focus();
    fireEvent.click(create);
    // The same element, disabled: a focused element removed from the dialog
    // would fire no focusout, and the dialog would not take focus back.
    expect(
      await within(dialog).findByRole("button", { name: "Creating..." }),
      "a replaced button would fire no focusout, so focus would not come back",
    ).toBe(create);

    // Chrome moves focus from the focused Create button to the body once it
    // is disabled, with a focusout toward nothing; jsdom does the same in its
    // focus fixup, at the next tick of its rendering-update timer (a 1000/60 ms
    // setInterval that runs while a fixup or an animation frame callback is
    // pending), so where focus is in between depends on timing (#1790). The
    // dialog takes focus back, and Escape then targets it.
    await waitFor(() => expect(document.activeElement).toBe(dialog));
    for (let i = 0; i < 3; i += 1) {
      expect(fireEvent.keyDown(document.activeElement as Element, { key: "Escape" })).toBe(false);
    }
    expect(dialog.open).toBe(true);
    // What Chrome does on a repeated Escape with no click between: it closes
    // the dialog itself, with no cancelable `cancel` first. jsdom has no close
    // watcher, so close() from outside stands in for it.
    dialog.close();
    await waitFor(() => expect(dialog.open).toBe(true));
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBe(dialog);

    await release();
    const shown = await screen.findByRole("dialog", { name: "API token created" });
    expect(shown).toBe(dialog);
    expect(dialog.open).toBe(true);
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(1);
    expect(toastError).not.toHaveBeenCalled();

    // Done closes it, and Create Token opens an empty form again.
    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(dialog.open).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Create Token" }));
    expect(await screen.findByRole("dialog", { name: "Create API token" })).toBe(dialog);
  });

  it("takes focus back from the disabled Create button on every request: a refused one, then a second submit", async () => {
    // Each request disables the focused Create button, so focus leaves it for
    // nothing once per request; the dialog must take it back each time, or an
    // Escape during the second request would target the body.
    const created = createAnswer;
    let answered = 0;
    createAnswer = () => {
      answered += 1;
      return answered === 1 ? HttpResponse.json({ detail: "Principal user not found" }, { status: 404 }) : created();
    };
    // Every request is held until the test releases it, so the button stays
    // disabled until the dialog holds focus.
    const release = holdCreate();
    renderPage();
    const dialog = (await openCreate()) as HTMLDialogElement;
    fillForm(dialog, { name: "second-try", principal: "u-user" });
    const create = within(dialog).getByRole("button", { name: "Create" });

    for (let attempt = 1; attempt <= 2; attempt += 1) {
      create.focus();
      expect(document.activeElement).toBe(create);
      fireEvent.click(create);
      expect(
        await within(dialog).findByRole("button", { name: "Creating..." }),
        "a replaced button would fire no focusout, so focus would not come back",
      ).toBe(create);
      await waitFor(() => expect(document.activeElement).toBe(dialog));
      expect(fireEvent.keyDown(dialog, { key: "Escape" })).toBe(false);
      expect(dialog.open).toBe(true);
      // The handler records the request and is held in the same step, so once
      // it is recorded, release() answers this request and not an earlier one.
      await waitFor(() => expect(posts).toHaveLength(attempt));
      await release();
      if (attempt === 1) {
        await waitFor(() => expect(toastError).toHaveBeenCalledWith("Principal user not found"));
        expect(await within(dialog).findByRole("button", { name: "Create" })).toBe(create);
        expect(screen.getByRole("dialog", { name: "Create API token" })).toBe(dialog);
      }
    }

    const shown = await screen.findByRole("dialog", { name: "API token created" });
    expect(shown).toBe(dialog);
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(2);
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it("an answer that lands after the page unmounted is reported as created but not shown, never as a success", async () => {
    const release = holdCreate();
    const view = renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });

    view.unmount();
    await release();
    await waitFor(() => expect(errorToasts()).toEqual([LATE_TOAST]));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(posts).toHaveLength(1);
    // The list is marked for a refetch, so the row shows when the page is back.
    expect(client.getQueryState(["apiTokens"])?.isInvalidated).toBe(true);
    expect(placesHoldingToken()).toEqual([]);
  });

  it("the late-answer toast stays until dismissed, and its Dismiss button closes it", async () => {
    const release = holdCreate();
    const view = renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });
    view.unmount();
    await release();
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(options).toEqual(LATE_OPTIONS);
    expectDismissible(message);
  });

  it("the late-answer toast isolates the name between U+2068 and U+2069 and breaks it anywhere", async () => {
    // A name with a right-to-left override and no break opportunity, at the
    // route's limit of 100 characters.
    const RLO_NAME = "\u202e" + "x".repeat(99);
    const release = holdCreate();
    const view = renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: RLO_NAME, principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });
    view.unmount();
    await release();
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: `API token "\u2068${RLO_NAME}\u2069" was created but could not be shown. Revoke it and create another.`,
          options: LATE_OPTIONS,
        },
      ]),
    );
    // The name is text in the toast, never an element of its own.
    const shown = render(<>{renderedToast(toastError.mock.calls[0][0])}</>);
    expect(shown.container.textContent).toContain(RLO_NAME);
    expect(shown.container.querySelector("bdi, a, [href]")).toBe(null);
  });

  it("sends the expiry as the instant the local field names", async () => {
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "expiring", principal: "u-user" });
    fireEvent.change(within(dialog).getByLabelText("Expires (optional)"), {
      target: { value: "2031-03-04T05:06" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    const shown = await screen.findByRole("dialog", { name: "API token created" });
    // The panel shows the expiry as the same local date and time.
    expect(summary(shown)).toEqual({
      Name: "expiring",
      Principal: "ci-bot",
      Role: "user",
      Expires: new Date(2031, 2, 4, 5, 6).toLocaleString(),
    });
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
      "\u2068ci-admin\u2069 (admin)",
      "\u2068ci-bot\u2069 (user)",
      "\u2068old-bot\u2069 (user, inactive)",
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
      "\u2068ci-admin\u2069 (admin)",
      "\u2068ci-bot\u2069 (user)",
      "\u2068old-bot\u2069 (user, inactive)",
      "\u2068root-admin\u2069 (superadmin)",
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

  it("a name of spaces is sent, since the server's rule is only min_length=1", async () => {
    // The client check must never be stricter than the server's.
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "   ", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await screen.findByRole("dialog", { name: "API token created" });
    expect(posts).toEqual([{ name: "   ", principal_id: "u-user", role: "user" }]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a past expiry is sent, and the server's refusal is shown with the form kept", async () => {
    // The server judges an expiry by its own clock (IAM-APITOK-5); the page never
    // refuses one first, so it is never stricter than the server.
    createAnswer = () =>
      HttpResponse.json(
        { detail: [{ type: "value_error", loc: ["body", "expires_at"], msg: "expires_at must be in the future" }] },
        { status: 422 },
      );
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "dead-on-arrival", principal: "u-user" });
    const expiry = within(dialog).getByLabelText("Expires (optional)");
    fireEvent.change(expiry, { target: { value: "2000-01-01T00:00" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("expires_at: expires_at must be in the future"));
    expect(posts).toEqual([
      {
        name: "dead-on-arrival",
        principal_id: "u-user",
        role: "user",
        expires_at: new Date(2000, 0, 1, 0, 0).toISOString(),
      },
    ]);
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBeInTheDocument();
    expect(expiry).toHaveValue("2000-01-01T00:00");
    expect(within(dialog).getByLabelText("Name")).toHaveValue("dead-on-arrival");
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
    ["a 422 with no detail", 422, {}, "Failed to create API token"],
    ["a 503 from the gateway with no detail", 503, {}, "Failed to create API token"],
  ])("%s shows the server's text and keeps the form", async (_case, status, body, text) => {
    createAnswer = () => HttpResponse.json(body, { status });
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "kept-name", principal: "u-user" });
    const listReads = client.getQueryState(["apiTokens"])?.dataUpdateCount ?? 0;
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    // A refusal the server wrote: never "may have been created".
    expect(toastError).toHaveBeenCalledTimes(1);
    // The list is refetched whatever the outcome.
    await waitFor(() => expect(client.getQueryState(["apiTokens"])?.dataUpdateCount).toBe(listReads + 1));
    expect(screen.getByRole("dialog", { name: "Create API token" })).toBeInTheDocument();
    expect(within(dialog).getByLabelText("Name")).toHaveValue("kept-name");
    expect(toastSuccess).not.toHaveBeenCalled();
  });
});

describe("ApiTokensPage create answer lost or unusable (IAM-APITOK-13)", () => {
  const LOST_TEXT =
    "No usable answer came back, so the API token may have been created without being shown. Check the list before creating another, and revoke it if it is there.";

  // The server creates the token, then the page gets no usable answer.
  function createThen(answer: () => Response): void {
    const create = createAnswer;
    createAnswer = async () => {
      await create();
      return answer();
    };
  }

  const LOST: [string, () => Response][] = [
    ["a network error", () => HttpResponse.error()],
    ["a 500 from the service", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["a 502 from the gateway", () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["a 504 from the gateway", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    [
      "an unreadable 2xx",
      () => new HttpResponse("<!doctype html><title>x</title>", { status: 201, headers: { "Content-Type": "text/html" } }),
    ],
    ["a 201 of {}", () => HttpResponse.json({}, { status: 201 })],
    ["a 201 whose token is not a string", () => HttpResponse.json({ ...tokens[0], token: 42 }, { status: 201 })],
    [
      "a 201 with the token but a name that is an object",
      () => HttpResponse.json({ ...tokens[0], name: { text: "x" }, token: SECRET }, { status: 201 }),
    ],
  ];

  it.each(LOST)(
    "after %s the page says it may have been created, keeps the form, and the refetched list shows the row",
    async (_case, answer) => {
      createThen(answer);
      renderPage();
      await screen.findByText("No API tokens yet");
      const dialog = await openCreate();
      fillForm(dialog, { name: "lost-bot", principal: "u-user" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));

      await waitFor(() => expect(errorToasts()).toEqual([{ text: LOST_TEXT, options: UNTIL_DISMISSED }]));
      expect(toastSuccess).not.toHaveBeenCalled();
      // Refetched whatever the outcome: the row the server created shows.
      expect(await screen.findByRole("cell", { name: "lost-bot" })).toBeInTheDocument();
      expect(screen.getByRole("dialog", { name: "Create API token" })).toBe(dialog);
      expect(within(dialog).getByLabelText("Name")).toHaveValue("lost-bot");
      expect(within(dialog).getByRole("button", { name: "Create" })).toBeEnabled();
      expect(document.body.innerHTML).not.toContain(SECRET);
      expect(placesHoldingToken()).toEqual([]);
    },
  );

  it("the may-have-been-created toast stays until dismissed, and its Dismiss button closes it", async () => {
    createThen(() => HttpResponse.error());
    renderPage();
    await screen.findByText("No API tokens yet");
    const dialog = await openCreate();
    fillForm(dialog, { name: "lost-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(options).toEqual(UNTIL_DISMISSED);
    expect(toastText(message)).toBe(LOST_TEXT);
    expectDismissible(message);
  });

  it("a retry after a lost answer is the admin's choice, and the row is on the page before they make it", async () => {
    createThen(() => HttpResponse.error());
    renderPage();
    await screen.findByText("No API tokens yet");
    const dialog = await openCreate();
    fillForm(dialog, { name: "lost-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(errorToasts()).toEqual([{ text: LOST_TEXT, options: UNTIL_DISMISSED }]));
    expect(await screen.findByRole("cell", { name: "lost-bot" })).toBeInTheDocument();
    expect(posts).toHaveLength(1);

    createAnswer = () => {
      const created = token({ id: "t-second", name: "lost-bot" });
      tokens = [created, ...tokens];
      const { is_active: _active, last_used_at: _used, created_at: _at, ...answer } = created;
      return HttpResponse.json({ ...answer, token: SECRET }, { status: 201 });
    };
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    const shown = await screen.findByRole("dialog", { name: "API token created" });
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(2);
    await waitFor(() => expect(screen.getAllByRole("cell", { name: "lost-bot" })).toHaveLength(2));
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

  it.each([
    ["a stray U+2069", "ci\u2069\u202E-bot", "ci\u202E-bot"],
    ["an open U+2066", "ci\u2066x", "ci\u2066x\u2069"],
    ["an open U+2067", "\u05D0\u2067x", "\u05D0\u2067x\u2069"],
    ["an open U+2068", "ci\u2068\u202Ex", "ci\u2068\u202Ex\u2069"],
    ["a U+2029", "ci\u2029\u202E-bot", "ci \u202E-bot"],
    ["a U+000A", "ci\n\u202E-bot", "ci \u202E-bot"],
    ["all of them", "ci\u2069\u202Ea\u2029\u2067b", "ci\u202Ea \u2067b\u2069"],
  ])("the confirmation holds a name with %s contained in its <bdi>, the sentence around it exact", async (_case, name, shown) => {
    // The stray U+2069 is dropped, a separator is a space, an open isolate is closed (issue #1841).
    tokens = [token({ id: "t-1", name })];
    renderPage();
    // The row's action label keeps the raw name.
    fireEvent.click(await screen.findByRole("button", { name: `Revoke API token ${name}` }));
    const confirm = screen.getByRole("dialog", { name: "Revoke API token" });
    const text = document.getElementById(confirm.getAttribute("aria-describedby") ?? "") as HTMLElement;
    const bdis = text.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe(shown);
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(text.textContent).toBe(
      `Revoke "${shown}"? It can no longer be exchanged for an access token; an access token it already got stays ` +
        "valid until it expires. A revoked token cannot be restored.",
    );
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

  it.each([
    ["a 500", () => new HttpResponse("oops", { status: 500 })],
    ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["a network error", () => HttpResponse.error()],
  ])("a revoke with no usable answer (%s) says it may have happened, until dismissed, and refetches the list", async (_case, answer) => {
    server.use(http.delete("/api/auth/tokens/:id", answer));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke API token nightly-ci" }));
    const reads = client.getQueryState(["apiTokens"])?.dataUpdateCount ?? 0;
    // The revoke happened after all: the refetched list shows it.
    tokens = [token({ id: "t-1", name: "nightly-ci", is_active: false })];
    fireEvent.click(
      within(screen.getByRole("dialog", { name: "Revoke API token" })).getByRole("button", { name: "Revoke" }),
    );
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: "No usable answer came back, so the API token may have been revoked. Check the list before trying again.",
          options: UNTIL_DISMISSED,
        },
      ]),
    );
    expectDismissible(toastError.mock.calls[0][0]);
    expect(toastSuccess).not.toHaveBeenCalled();
    await waitFor(() => expect(client.getQueryState(["apiTokens"])?.dataUpdateCount).toBe(reads + 1));
    expect(await screen.findByText("Revoked")).toBeInTheDocument();
  });

  it("a refused revoke refetches the list too", async () => {
    server.use(
      http.delete("/api/auth/tokens/:id", () => HttpResponse.json({ detail: "Not enough permissions" }, { status: 403 })),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke API token nightly-ci" }));
    const reads = client.getQueryState(["apiTokens"])?.dataUpdateCount ?? 0;
    fireEvent.click(
      within(screen.getByRole("dialog", { name: "Revoke API token" })).getByRole("button", { name: "Revoke" }),
    );
    await waitFor(() => expect(errorToasts()).toEqual([{ text: "Not enough permissions", options: undefined }]));
    await waitFor(() => expect(client.getQueryState(["apiTokens"])?.dataUpdateCount).toBe(reads + 1));
  });

  it("a double click on Revoke's confirm sends one request; both buttons wait for the answer", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.delete("/api/auth/tokens/:id", async ({ params }) => {
        deletes.push(String(params.id));
        await held;
        tokens = tokens.map((t) => (t.id === params.id ? { ...t, is_active: false } : t));
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke API token nightly-ci" }));
    const confirm = screen.getByRole("dialog", { name: "Revoke API token" });
    const button = within(confirm).getByRole("button", { name: "Revoke" });
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(deletes).toHaveLength(1));
    expect(button).toBeDisabled();
    expect(within(confirm).getByRole("button", { name: "Cancel" })).toBeDisabled();
    // Neither Escape nor a third click while it is out reads as a cancel or sends again.
    fireEvent.keyDown(confirm, { key: "Escape" });
    fireEvent.click(button);
    await flushPending();
    expect(screen.getByRole("dialog", { name: "Revoke API token" })).toBe(confirm);
    await act(async () => {
      release();
    });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Revoke API token" })).not.toBeInTheDocument());
    expect(deletes).toEqual(["t-1"]);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
  });
});

describe("ApiTokensPage asks before leaving while a token is at stake (IAM-APITOK-13)", () => {
  it("asks while the request is out and while the token is shown; Keep editing stays", async () => {
    const release = holdCreate();
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });

    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    const whileOut = await screen.findByRole("dialog", QUESTION);
    expect(whileOut).toHaveAccessibleDescription(
      "An API token is being created. If you leave now, it is created but never shown, and you will have to revoke it.",
    );
    fireEvent.click(within(whileOut).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument());
    expect(screen.getByTestId("location")).toHaveTextContent("/admin/api-tokens");

    await release();
    const shown = await screen.findByRole("dialog", { name: "API token created" });
    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    const whileShown = await screen.findByRole("dialog", QUESTION);
    expect(whileShown).toHaveAccessibleDescription(
      "This API token is shown only once. If you leave, you will not see it again.",
    );
    fireEvent.click(within(whileShown).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument());
    expect(screen.getByTestId("location")).toHaveTextContent("/admin/api-tokens");
    expect(within(shown).getByRole("textbox", { name: "API token" })).toHaveValue(SECRET);
  });

  it("Leave while the request is out goes, and the late answer is reported as created but not shown", async () => {
    const release = holdCreate();
    renderPage();
    const dialog = await openCreate();
    fillForm(dialog, { name: "slow-bot", principal: "u-user" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });

    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    fireEvent.click(within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();

    await release();
    await waitFor(() => expect(errorToasts()).toEqual([LATE_TOAST]));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingToken()).toEqual([]);
  });

  // Each state in which nothing is at stake, set up on a rendered page.
  const NOTHING_AT_STAKE: Record<string, () => Promise<void>> = {
    "with the dialog closed": async () => {},
    "with a filled form": async () => {
      const dialog = await openCreate();
      fillForm(dialog, { name: "draft", principal: "u-user" });
    },
    "after Done": async () => {
      const shown = await createToken();
      fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    },
    "after a refused create": async () => {
      createAnswer = () => HttpResponse.json({ detail: "Principal user not found" }, { status: 404 });
      const dialog = await openCreate();
      fillForm(dialog, { name: "refused", principal: "u-user" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith("Principal user not found"));
      await within(dialog).findByRole("button", { name: "Create" });
    },
  };

  it.each(Object.keys(NOTHING_AT_STAKE))("does not ask %s", async (state) => {
    renderPage();
    await screen.findByText("No API tokens yet");
    await NOTHING_AT_STAKE[state]();
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument();
  });
});
