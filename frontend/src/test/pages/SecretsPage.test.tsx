import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
// leak checks read the real store.
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { MemoryDataRouter } from "../dataRouter";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { TEST_TOAST, renderedToast, toastText } from "../toastText";
import { SecretsPage } from "@/pages/admin/SecretsPage";
import { CARRIAGE_RETURN_NOTICE, LINE_BREAK_NOTICE, NO_FILLED_ENTRY_TEXT, ONE_LINE_FIELD_NOTICE } from "@/lib/secrets";

// The value an admin types. The service never answers it, so the page must
// hold it in the one field it is typed into and nowhere else.
const VALUE = "Vx9-typed-secret-value-never-returned-4Kq";
const STAMP = "2030-01-01T00:00:00Z";
const PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE\nAAAAAAABAAAAMw==\n-----END OPENSSH PRIVATE KEY-----\n";

function secret(overrides: Record<string, unknown>) {
  return {
    id: "s-1",
    name: "pve-root",
    type: "password",
    description: null as string | null,
    managed_by: null as string | null,
    key_version: 1,
    created_by: "u-admin",
    updated_by: "u-admin",
    created_at: STAMP,
    updated_at: STAMP,
    ...overrides,
  };
}

type Row = ReturnType<typeof secret>;

let secrets: Row[] = [];
let posts: unknown[] = [];
let puts: { id: string; body: unknown }[] = [];
// The raw JSON text of each create and each update, as the server received it.
let postTexts: string[] = [];
let putTexts: string[] = [];
let deletes: string[] = [];
let rotations = 0;
let reveals = 0;
// Every request under the secrets API that the page is not documented to make
// (the list, create, update, delete, and rotate routes), as "METHOD path".
let unexpected: string[] = [];
let createAnswer: () => Response | Promise<Response>;
let updateAnswer: (id: string, body: Record<string, unknown>) => Response | Promise<Response>;
let deleteAnswer: (id: string) => Response | Promise<Response>;
let rotateAnswer: () => Response | Promise<Response>;
let client: QueryClient;

function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location">
      {location.pathname + location.search + location.hash + " " + JSON.stringify(location.state ?? null)}
    </output>
  );
}

function LeaveButton() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate("/elsewhere")}>
      go elsewhere
    </button>
  );
}

function renderPage() {
  client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={["/admin/secrets"]}>
        <Routes>
          <Route path="/admin/secrets" element={<SecretsPage />} />
          <Route path="/elsewhere" element={<p>elsewhere page</p>} />
        </Routes>
        <LocationProbe />
        <LeaveButton />
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

let leakWatch: LeakWatch;

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  toastDismiss.mockClear();
  secrets = [];
  posts = [];
  puts = [];
  postTexts = [];
  putTexts = [];
  deletes = [];
  rotations = 0;
  reveals = 0;
  unexpected = [];
  window.localStorage.clear();
  window.sessionStorage.clear();
  createAnswer = () => {
    const body = posts[posts.length - 1] as Record<string, unknown>;
    const created = secret({
      id: `s-new-${posts.length}`,
      name: body.name,
      type: body.type ?? "generic",
      description: body.description ?? null,
    });
    secrets = [...secrets, created];
    return HttpResponse.json(created, { status: 201 });
  };
  updateAnswer = (id, body) => {
    const row = secrets.find((s) => s.id === id);
    if (!row) return HttpResponse.json({ detail: "Secret not found" }, { status: 404 });
    const updated = {
      ...row,
      type: (body.type as string) ?? row.type,
      description: body.description === undefined ? row.description : (body.description as string | null),
      updated_at: "2030-02-01T00:00:00Z",
    };
    secrets = secrets.map((s) => (s.id === id ? updated : s));
    return HttpResponse.json(updated);
  };
  deleteAnswer = (id) => {
    secrets = secrets.filter((s) => s.id !== id);
    return new HttpResponse(null, { status: 204 });
  };
  rotateAnswer = () => {
    const version = Math.max(1, ...secrets.map((s) => s.key_version)) + 1;
    secrets = secrets.map((s) => ({ ...s, key_version: version }));
    return HttpResponse.json({ new_version: version, reencrypted: secrets.length });
  };
  useAuthStore.setState({
    user: { id: "viewer", role: "admin", username: "viewer", email: "v@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
  server.use(
    http.get("/api/secrets/secrets", () => HttpResponse.json(secrets)),
    http.post("/api/secrets/secrets", async ({ request }) => {
      const text = await request.text();
      postTexts.push(text);
      posts.push(JSON.parse(text));
      return createAnswer();
    }),
    http.put("/api/secrets/secrets/:id", async ({ request, params }) => {
      const text = await request.text();
      putTexts.push(text);
      const body = JSON.parse(text) as Record<string, unknown>;
      puts.push({ id: String(params.id), body });
      return updateAnswer(String(params.id), body);
    }),
    http.delete("/api/secrets/secrets/:id", ({ params }) => {
      deletes.push(String(params.id));
      return deleteAnswer(String(params.id));
    }),
    http.post("/api/secrets/keys/rotate", () => {
      rotations += 1;
      return rotateAnswer();
    }),
    // The reveal route: the page must never call it.
    http.get("/api/secrets/secrets/:id/value", ({ request }) => {
      reveals += 1;
      unexpected.push(`GET ${new URL(request.url).pathname}`);
      return HttpResponse.json({ id: "x", name: "x", data: { password: VALUE } });
    }),
    // Anything else under the secrets API, whatever its method or shape (a
    // single read, a by-name read, an internal route, a prefetch): last, so
    // every handler above answers first.
    http.all("/api/secrets/*", ({ request }) => {
      unexpected.push(`${request.method} ${new URL(request.url).pathname}`);
      return HttpResponse.json({ detail: "not a route the page uses" }, { status: 500 });
    }),
  );
  leakWatch = startLeakWatch();
});

afterEach(() => {
  stopLeakWatch(leakWatch);
  // OPS-SECRET-25: no test, whatever it did, made the page read a value, or
  // made any request under the secrets API but the five it is documented to make.
  expect(reveals).toBe(0);
  expect(unexpected).toEqual([]);
});

/** Every place OPS-SECRET-27 forbids the typed value that a test can read, read now. */
function placesHoldingValue(value = VALUE, shownField = "Entry 1 value"): string[] {
  return placesHoldingSecret(value, {
    client,
    toastCalls: [...toastSuccess.mock.calls, ...toastError.mock.calls],
    watch: leakWatch,
    shownField,
  });
}

function errorToasts(): { text: string; options: unknown }[] {
  return toastError.mock.calls.map(([message, options]) => ({ text: toastText(message), options }));
}

function expectDismissible(message: unknown) {
  const view = render(<>{renderedToast(message)}</>);
  toastDismiss.mockClear();
  fireEvent.click(within(view.container).getByRole("button", { name: "Dismiss" }));
  expect(toastDismiss.mock.calls).toEqual([[TEST_TOAST.id]]);
  view.unmount();
}

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

const QUESTION = { name: "Leave without saving?" };
const UNTIL_DISMISSED = { duration: Infinity };
const BROKEN_UNTIL_DISMISSED = { className: "[overflow-wrap:anywhere]", duration: Infinity };
const CREATE_LOST_TEXT =
  "No usable answer came back, so the secret may have been created. Check the list before creating it again.";
const EDIT_LOST_TEXT = "No usable answer came back, so the change may have been saved. Check the list before trying again.";
const ROTATE_LOST_TEXT =
  "No usable answer came back, so the encryption key may have been rotated, and the rotation may still be in progress. Reload the page in a moment; rotating again is safe.";
const ROTATE_CONFIRMATION_TEXT =
  "Re-encrypt every stored secret, webhook signing keys included, under a new data key. No value changes, and SECRETS_KEK stays as it is. " +
  "This is not the answer to a leaked credential (replace that secret's value) or to a leaked SECRETS_KEK (follow the SECRETS_KEK_PREVIOUS " +
  "steps in docs/OPERATIONS.md, Secrets-service key rotation). With more than one secrets replica, do not run it while the replicas run " +
  "different SECRETS_KEK values.";
const LOCKED_DESCRIPTION_HINT =
  "This description has a line break, which this one-line field cannot hold, so it is kept as it is. Replace description empties the field for a new description, or none; a description with a line break is set through the API.";
const REPLACED_DESCRIPTION_HINT =
  "A new description replaces the stored one; left empty, the description is cleared. At most 1024 characters. Shown in the list; never put a credential here.";
const SAVING_TEXT =
  "A secret is being stored. If you leave now, it may be stored anyway, and this page will not confirm it.";

async function openCreate() {
  fireEvent.click(await screen.findByRole("button", { name: "Create Secret" }));
  return screen.findByRole("dialog", { name: "Create secret" });
}

function fillCreate(
  dialog: HTMLElement,
  values: { name?: string; type?: string; description?: string; key?: string; value?: string; multiline?: boolean },
) {
  if (values.name !== undefined) fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: values.name } });
  if (values.type !== undefined) fireEvent.change(within(dialog).getByLabelText("Type"), { target: { value: values.type } });
  if (values.description !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Description (optional)"), { target: { value: values.description } });
  }
  if (values.multiline) fireEvent.click(within(dialog).getByRole("checkbox", { name: "Entry 1 multi-line value" }));
  if (values.key !== undefined) fireEvent.change(within(dialog).getByLabelText("Entry 1 key"), { target: { value: values.key } });
  if (values.value !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Entry 1 value"), { target: { value: values.value } });
  }
}

/**
 * Fill the entries from the first, adding one with Add entry for each after it.
 * The dialog starts with one empty entry.
 */
function fillEntries(dialog: HTMLElement, entries: readonly (readonly [string, string])[]) {
  entries.forEach(([key, value], index) => {
    const number = index + 1;
    if (index > 0) fireEvent.click(within(dialog).getByRole("button", { name: "Add entry" }));
    fireEvent.change(within(dialog).getByLabelText(`Entry ${number} key`), { target: { value: key } });
    fireEvent.change(within(dialog).getByLabelText(`Entry ${number} value`), { target: { value } });
  });
}

// Keys an admin may choose that are also names JavaScript objects use, in the
// order typed, and the JSON text of the entries as the server must receive
// them: every entry, each value as typed, in the order the page's object holds
// its keys (array-index keys such as "0" and "1" first, ascending, then the
// rest in the order typed; the service orders the stored entries by key anyway).
const OBJECT_NAMED_ENTRIES = [
  ["b", "v-b"],
  ["constructor", "v-constructor"],
  ["toString", "v-toString"],
  ["__proto__", "v-proto"],
  ["1", "v-1"],
  ["0", "v-0"],
  ["hasOwnProperty", "v-hasOwnProperty"],
  ["valueOf", "v-valueOf"],
  ["prototype", "v-prototype"],
  ["Password", "v-Password"],
  ["password", "v-password"],
] as const;
const OBJECT_NAMED_DATA_TEXT =
  '{"0":"v-0","1":"v-1","b":"v-b","constructor":"v-constructor","toString":"v-toString","__proto__":"v-proto",' +
  '"hasOwnProperty":"v-hasOwnProperty","valueOf":"v-valueOf","prototype":"v-prototype","Password":"v-Password","password":"v-password"}';

function hold(answer: () => Response | Promise<Response>): { answer: () => Promise<Response>; release: () => Promise<void> } {
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  return {
    answer: async () => {
      await held;
      return answer();
    },
    release: () =>
      act(async () => {
        release();
      }),
  };
}

function rowOf(name: string): HTMLElement {
  return screen.getByRole("cell", { name }).closest("tr") as HTMLElement;
}

describe("SecretsPage list (OPS-SECRET-25)", () => {
  it("lists every secret no service manages, in the route's order, with metadata only and actions named for it", async () => {
    secrets = [
      secret({ id: "s-a", name: "pve-root", type: "password", description: "lab login", key_version: 3 }),
      secret({ id: "s-m", name: "webhook-signing-key-1", type: "token", managed_by: "integration" }),
      secret({ id: "s-b", name: "aws-ci", type: "api_key", description: null }),
      secret({ id: "s-c", name: "legacy", type: "some_old_type" }),
    ];
    renderPage();
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Name",
      "Type",
      "Description",
      "Key version",
      "Updated",
      "Actions",
    ]);
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((r) => within(r).getAllByRole("cell").map((c) => c.textContent))).toEqual([
      ["pve-root", "Password", "lab login", "3", new Date(STAMP).toLocaleString(), "EditDelete"],
      ["aws-ci", "API key", "", "1", new Date(STAMP).toLocaleString(), "EditDelete"],
      ["legacy", "some_old_type", "", "1", new Date(STAMP).toLocaleString(), "EditDelete"],
    ]);
    // The managed secret is not on the page at all.
    expect(document.body.textContent).not.toContain("webhook-signing-key-1");
    for (const name of ["pve-root", "aws-ci", "legacy"]) {
      expect(within(rowOf(name)).getByRole("button", { name: `Edit secret ${name}` })).toBeEnabled();
      expect(within(rowOf(name)).getByRole("button", { name: `Delete secret ${name}` })).toBeEnabled();
    }
    // A name is text, never a link.
    expect(screen.queryAllByRole("link", { hidden: true })).toEqual([]);
  });

  it("shows the empty state when there is no secret, or only managed ones", async () => {
    secrets = [secret({ managed_by: "integration", name: "webhook-signing-key-9" })];
    renderPage();
    expect(await screen.findByText("No secrets yet")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("each row's actions end with the name, and the confirmation and the edit title isolate it", async () => {
    const tricky = "\u202Eevil-name-" + "x".repeat(120);
    secrets = [secret({ id: "s-t", name: tricky })];
    renderPage();
    const del = await screen.findByRole("button", { name: `Delete secret ${tricky}` });
    expect(del.getAttribute("aria-label")?.endsWith(tricky)).toBe(true);
    // In the table cell, too, the name is isolated and breaks anywhere.
    const cellName = within(rowOf(tricky)).getAllByRole("cell")[0].querySelector("bdi");
    expect(cellName?.textContent).toBe(tricky);
    expect(cellName).toHaveClass("[overflow-wrap:anywhere]");

    fireEvent.click(del);
    const confirm = await screen.findByRole("dialog", { name: "Delete secret" });
    const bdi = confirm.querySelector("bdi");
    expect(bdi?.textContent).toBe(tricky);
    expect(bdi).toHaveClass("[overflow-wrap:anywhere]");
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));

    fireEvent.click(screen.getByRole("button", { name: `Edit secret ${tricky}` }));
    const edit = await screen.findByRole("dialog", { name: `Edit secret "${tricky}"` });
    expect(edit.querySelector("h2 bdi")?.textContent).toBe(tricky);
  });

  it("a name or description holding a stray U+2069, an open isolate, or a separator is contained in its <bdi>", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed (issue #1841).
    const name = "db\u2069\u202E-root";
    const shown = "db\u202E-root";
    secrets = [secret({ id: "s-t", name, description: "lab\u2029\u2067note" })];
    renderPage();
    await screen.findByRole("cell", { name: shown });
    const row = rowOf(shown);
    const cells = within(row).getAllByRole("cell");
    expect(cells[0].querySelector("bdi")?.textContent).toBe(shown);
    expect(cells[2].querySelector("bdi")?.textContent).toBe("lab \u2067note\u2069");

    fireEvent.click(within(row).getByRole("button", { name: `Delete secret ${name}` }));
    const confirm = await screen.findByRole("dialog", { name: "Delete secret" });
    expect(confirm.querySelector("bdi")?.textContent).toBe(shown);
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));

    fireEvent.click(within(row).getByRole("button", { name: `Edit secret ${name}` }));
    const edit = await screen.findByRole("dialog", { name: `Edit secret "${shown}"` });
    expect(edit.querySelector("h2 bdi")?.textContent).toBe(shown);
  });
});

describe("SecretsPage create (OPS-SECRET-26, OPS-SECRET-27)", () => {
  it("sends what was typed as typed, closes, and holds the value nowhere but its field, before or after close", async () => {
    renderPage();
    await screen.findByText("No secrets yet");
    const dialog = await openCreate();
    const valueField = within(dialog).getByLabelText("Entry 1 value");
    expect(valueField).toHaveAttribute("type", "password");
    expect(valueField).toHaveAttribute("autocomplete", "off");
    expect(valueField).toHaveAttribute("placeholder", "password");
    expect(within(dialog).getByLabelText("Type")).toHaveValue("generic");

    fillCreate(dialog, { name: " pve-root ", type: "password", description: "lab login", key: "password", value: `  ${VALUE}  ` });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add entry" }));
    fireEvent.change(within(dialog).getByLabelText("Entry 2 key"), { target: { value: "username" } });
    fireEvent.change(within(dialog).getByLabelText("Entry 2 value"), { target: { value: "svc" } });

    // While typed, the value is in its field and nowhere else.
    expect(placesHoldingValue()).toEqual([]);

    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
    // Nothing trimmed: the name and the value keep their spaces.
    expect(posts).toEqual([
      {
        name: " pve-root ",
        type: "password",
        description: "lab login",
        data: { password: `  ${VALUE}  `, username: "svc" },
      },
    ]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Create secret" })).not.toBeInTheDocument());
    expect(await screen.findByRole("cell", { name: "lab login" })).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(VALUE);
    expect(placesHoldingValue()).toEqual([]);

    // Reopening starts an empty form.
    const again = await openCreate();
    expect(within(again).getByLabelText("Name")).toHaveValue("");
    expect(within(again).getByLabelText("Entry 1 value")).toHaveValue("");
    expect(within(again).queryByLabelText("Entry 2 value")).not.toBeInTheDocument();
  });

  it("every entry the admin entered is in the JSON text the server receives, keys named like object members included", async () => {
    renderPage();
    await screen.findByText("No secrets yet");
    const dialog = await openCreate();
    fillCreate(dialog, { name: "pve-root" });
    fillEntries(dialog, OBJECT_NAMED_ENTRIES);
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
    expect(postTexts).toEqual([`{"name":"pve-root","type":"generic","data":${OBJECT_NAMED_DATA_TEXT}}`]);
  });

  it.each(["__proto__", "constructor", "prototype"])(
    "a secret whose only entry is keyed %s is sent with that entry",
    async (key) => {
      renderPage();
      await screen.findByText("No secrets yet");
      const dialog = await openCreate();
      fillCreate(dialog, { name: "pve-root", key, value: VALUE });
      fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
      expect(postTexts).toEqual([`{"name":"pve-root","type":"generic","data":{"${key}":"${VALUE}"}}`]);
    },
  );

  it("a value holding characters that markup escapes is held nowhere else either", async () => {
    const value = `a&b<c>"d'e\u00A0f`;
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "escaped", key: "k", value });
    expect(placesHoldingValue(value)).toEqual([]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
    expect((posts[0] as { data: Record<string, string> }).data).toEqual({ k: value });
    expect(placesHoldingValue(value)).toEqual([]);
  });

  it("a multi-line value goes in a textarea and is sent byte for byte", async () => {
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "deploy-key", type: "ssh_key", key: "private_key", value: PEM, multiline: true });
    const field = within(dialog).getByLabelText("Entry 1 value");
    expect(field.tagName).toBe("TEXTAREA");
    expect(field).toHaveAttribute("autocomplete", "off");
    expect(field).toHaveAttribute("spellcheck", "false");
    // With a line break in it, the field cannot go back to one line.
    expect(within(dialog).getByRole("checkbox", { name: "Entry 1 multi-line value" })).toBeDisabled();
    expect(placesHoldingValue(PEM)).toEqual([]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
    expect(posts).toEqual([{ name: "deploy-key", type: "ssh_key", data: { private_key: PEM } }]);
    expect(placesHoldingValue(PEM)).toEqual([]);
  });

  it("a paste the field would change is refused with a notice, never changed", async () => {
    renderPage();
    const dialog = await openCreate();
    const oneLine = within(dialog).getByLabelText("Entry 1 value");
    // A line break into the one-line field, which would drop it.
    expect(fireEvent.paste(oneLine, { clipboardData: { getData: () => "line1\nline2" } })).toBe(false);
    expect(within(dialog).getByRole("alert")).toHaveTextContent(LINE_BREAK_NOTICE);
    expect(oneLine).toHaveAccessibleDescription(LINE_BREAK_NOTICE);
    // Plain text goes in as the browser pastes it.
    expect(fireEvent.paste(oneLine, { clipboardData: { getData: () => "plain text" } })).toBe(true);
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Entry 1 multi-line value" }));
    const multi = within(dialog).getByLabelText("Entry 1 value");
    expect(fireEvent.paste(multi, { clipboardData: { getData: () => "a\nb\n" } })).toBe(true);
    // A carriage return into the textarea, which would turn it into a line feed.
    expect(fireEvent.paste(multi, { clipboardData: { getData: () => "a\r\nb" } })).toBe(false);
    expect(within(dialog).getByRole("alert")).toHaveTextContent(CARRIAGE_RETURN_NOTICE);
    // A drop is judged the same way.
    expect(fireEvent.drop(multi, { dataTransfer: { getData: () => "a\rb" } })).toBe(false);
  });

  it.each([
    ["the name", "Name", "secret-name-hint"],
    ["the description", "Description (optional)", "secret-description-hint"],
    ["a key", "Entry 1 key", null],
  ])("a paste or drop with a line break into %s is refused with a notice tied to the field, never changed", async (_name, label, hintId) => {
    renderPage();
    const dialog = await openCreate();
    const field = within(dialog).getByLabelText(label);
    fireEvent.change(field, { target: { value: "kept" } });
    for (const text of ["user\n", "a\r\nb", "\rx"]) {
      expect(fireEvent.paste(field, { clipboardData: { getData: () => text } })).toBe(false);
      expect(within(dialog).getByRole("alert")).toHaveTextContent(ONE_LINE_FIELD_NOTICE);
      const describedBy = (field.getAttribute("aria-describedby") ?? "").split(" ");
      expect(describedBy).toEqual(hintId ? [hintId, describedBy[1]] : [describedBy[0]]);
      expect(document.getElementById(describedBy[describedBy.length - 1])).toHaveTextContent(ONE_LINE_FIELD_NOTICE);
      expect(field).toHaveValue("kept");
    }
    expect(fireEvent.drop(field, { dataTransfer: { getData: () => "a\nb" } })).toBe(false);
    // Text without a line break goes in as the browser pastes it, and the notice goes.
    expect(fireEvent.paste(field, { clipboardData: { getData: () => " a\tb " } })).toBe(true);
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    expect(field.getAttribute("aria-describedby") ?? null).toBe(hintId);
  });

  it("every field opts out of password managers and of text the browser would rewrite", async () => {
    renderPage();
    const dialog = await openCreate();
    const optOut = { autocomplete: "off", "data-1p-ignore": "true", "data-lpignore": "true", "data-bwignore": "true", "data-form-type": "other" };
    const noAssist = { autocorrect: "off", autocapitalize: "off", spellcheck: "false" };
    const expectAttributes = (field: HTMLElement, attributes: Record<string, string>) => {
      for (const [name, value] of Object.entries(attributes)) expect(field).toHaveAttribute(name, value);
    };
    expectAttributes(within(dialog).getByLabelText("Name"), { ...optOut, ...noAssist });
    expectAttributes(within(dialog).getByLabelText("Description (optional)"), optOut);
    expectAttributes(within(dialog).getByLabelText("Entry 1 key"), { ...optOut, ...noAssist });
    const value = within(dialog).getByLabelText("Entry 1 value");
    expectAttributes(value, { ...optOut, type: "password", placeholder: "password" });
    expect(value).not.toHaveAttribute("autocomplete", "new-password");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Entry 1 multi-line value" }));
    expectAttributes(within(dialog).getByLabelText("Entry 1 value"), {
      ...optOut,
      ...noAssist,
      "data-gramm": "false",
      "data-enable-grammarly": "false",
    });
  });

  it("a form the service would refuse is refused before any request, with a message that holds no typed text", async () => {
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "webhook-signing-key-mine", key: "k", value: VALUE });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(toastError).toHaveBeenCalledWith("Name starts with a prefix reserved for secrets a service manages");
    fillCreate(dialog, { name: "ok", description: "a\u0000b" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(toastError).toHaveBeenLastCalledWith("Description must not contain a NUL character");
    expect(posts).toEqual([]);
    expect(placesHoldingValue()).toEqual([]);
  });

  it("Create with no entry filled is refused before any request; an entry left blank beside a filled one is not sent", async () => {
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "pve-root" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add entry" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(toastError.mock.calls).toEqual([[NO_FILLED_ENTRY_TEXT]]);
    expect(postTexts).toEqual([]);
    // Fill the second entry only: the first, left blank, is not sent as an entry keyed "".
    fireEvent.change(within(dialog).getByLabelText("Entry 2 key"), { target: { value: "password" } });
    fireEvent.change(within(dialog).getByLabelText("Entry 2 value"), { target: { value: VALUE } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add entry" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
    expect(postTexts).toEqual([`{"name":"pve-root","type":"generic","data":{"password":"${VALUE}"}}`]);
  });

  it("an entry with only a key or only a value is filled, and is sent, an empty key included", async () => {
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "pve-root" });
    fillEntries(dialog, [
      ["user", ""],
      ["", VALUE],
    ]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(postTexts).toHaveLength(1));
    expect(postTexts).toEqual([`{"name":"pve-root","type":"generic","data":{"user":"","":"${VALUE}"}}`]);
  });

  it.each([
    ["a taken name (409)", 409, { detail: "A secret with this name already exists" }, "A secret with this name already exists"],
    [
      "a body past the limit (413)",
      413,
      { detail: [{ type: "body_too_large", loc: ["body"], msg: "Request body is larger than 262144 bytes" }] },
      "body: Request body is larger than 262144 bytes",
    ],
    [
      "key material unavailable (503)",
      503,
      { detail: "Secret key material is unavailable to this service" },
      "Secret key material is unavailable to this service",
    ],
  ])("a refusal, %s, shows the server's text and keeps the form as typed", async (_case, status, body, text) => {
    createAnswer = () => HttpResponse.json(body, { status });
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "pve-root", key: "password", value: VALUE });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    expect(screen.getByRole("dialog", { name: "Create secret" })).toBe(dialog);
    expect(within(dialog).getByLabelText("Entry 1 value")).toHaveValue(VALUE);
    expect(within(dialog).getByRole("button", { name: "Create" })).toBeEnabled();
    expect(placesHoldingValue()).toEqual([]);
    // Cancel drops it.
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Create secret" })).not.toBeInTheDocument());
    expect(placesHoldingValue()).toEqual([]);
  });

  // The service stores the secret, then the page gets no usable answer.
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
  ];

  it.each(LOST)(
    "after %s the page says it may have been created, keeps the form, and the refetched list shows the row",
    async (_case, answer) => {
      const store = createAnswer;
      createAnswer = async () => {
        await store();
        return answer();
      };
      renderPage();
      await screen.findByText("No secrets yet");
      const dialog = await openCreate();
      fillCreate(dialog, { name: "lost-one", description: "lost row", key: "password", value: VALUE });
      fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
      await waitFor(() => expect(errorToasts()).toEqual([{ text: CREATE_LOST_TEXT, options: UNTIL_DISMISSED }]));
      expectDismissible(toastError.mock.calls[0][0]);
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(await screen.findByRole("cell", { name: "lost row" })).toBeInTheDocument();
      expect(screen.getByRole("dialog", { name: "Create secret" })).toBe(dialog);
      expect(placesHoldingValue()).toEqual([]);
    },
  );

  it("does not close while the request is out, asks before leaving, and sends one request", async () => {
    const held = hold(createAnswer);
    createAnswer = held.answer;
    renderPage();
    const dialog = (await openCreate()) as HTMLDialogElement;
    fillCreate(dialog, { name: "slow", key: "password", value: VALUE });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    const creating = await within(dialog).findByRole("button", { name: "Creating..." });
    expect(creating).toBeDisabled();
    fireEvent.click(creating);
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(within(dialog).getByLabelText("Entry 1 value")).toBeDisabled();

    fireEvent.keyDown(dialog, { key: "Escape" });
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    dialog.close();
    await waitFor(() => expect(dialog.open).toBe(true));
    expect(screen.getByRole("dialog", { name: "Create secret" })).toBe(dialog);

    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    const question = await screen.findByRole("dialog", QUESTION);
    expect(question).toHaveAccessibleDescription(SAVING_TEXT);
    fireEvent.click(within(question).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument());
    expect(placesHoldingValue()).toEqual([]);

    await held.release();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret created"));
    expect(posts).toHaveLength(1);
    await waitFor(() => expect(dialog.open).toBe(false));
    // Nothing is at stake any more.
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("does not ask before leaving with a filled form, since nothing is sent yet", async () => {
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "typed", key: "k", value: VALUE });
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
    expect(placesHoldingValue()).toEqual([]);
  });

  it("an answer that lands after the page was left is reported as created but unconfirmed, never as a success", async () => {
    const held = hold(createAnswer);
    createAnswer = held.answer;
    renderPage();
    const dialog = await openCreate();
    fillCreate(dialog, { name: "\u202Eslow-one", key: "password", value: VALUE });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await within(dialog).findByRole("button", { name: "Creating..." });

    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    fireEvent.click(within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();

    await held.release();
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: 'Secret "\u2068\u202Eslow-one\u2069" was created after the page was left, so this page never confirmed it. Check the list.',
          options: BROKEN_UNTIL_DISMISSED,
        },
      ]),
    );
    expectDismissible(toastError.mock.calls[0][0]);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(client.getQueryState(["secrets"])?.isInvalidated).toBe(true);
    expect(placesHoldingValue()).toEqual([]);
  });
});

// Each edit field changed alone, and the raw JSON text the server must receive: that field only.
const SINGLE_FIELD_CHANGES = [
  ["the type", (dialog: HTMLElement) => fireEvent.change(within(dialog).getByLabelText("Type"), { target: { value: "api_key" } }), '{"type":"api_key"}'],
  [
    "the description",
    (dialog: HTMLElement) =>
      fireEvent.change(within(dialog).getByLabelText("Description (optional)"), { target: { value: "new text" } }),
    '{"description":"new text"}',
  ],
  [
    "the description, emptied",
    (dialog: HTMLElement) => fireEvent.change(within(dialog).getByLabelText("Description (optional)"), { target: { value: "" } }),
    '{"description":""}',
  ],
  [
    "the value",
    (dialog: HTMLElement) => {
      fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
      fillEntries(dialog, [["password", VALUE]]);
    },
    `{"data":{"password":"${VALUE}"}}`,
  ],
] as const;

describe("SecretsPage edit (OPS-SECRET-26, OPS-SECRET-27)", () => {
  async function openEdit(name: string) {
    fireEvent.click(await screen.findByRole("button", { name: `Edit secret ${name}` }));
    return screen.findByRole("dialog", { name: `Edit secret "${name}"` });
  }

  it("without Replace it sends only what changed and never a value; the stored value is never shown", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "password", description: null })];
    renderPage();
    const dialog = await openEdit("pve-root");
    expect(within(dialog).getByLabelText("Type")).toHaveValue("password");
    expect(within(dialog).getByLabelText("Description (optional)")).toHaveValue("");
    expect(within(dialog).queryByLabelText("Entry 1 value")).not.toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("Description (optional)"), { target: { value: "lab login" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret updated"));
    expect(puts).toEqual([{ id: "s-1", body: { description: "lab login" } }]);
    expect(await screen.findByRole("cell", { name: "lab login" })).toBeInTheDocument();
  });

  it("Replace sends the new value as typed, and holds it nowhere but its field, before or after close", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "password", description: "x" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fireEvent.change(within(dialog).getByLabelText("Entry 1 key"), { target: { value: "password" } });
    fireEvent.change(within(dialog).getByLabelText("Entry 1 value"), { target: { value: VALUE } });
    expect(within(dialog).getByLabelText("Entry 1 value")).toHaveAttribute("type", "password");
    expect(placesHoldingValue()).toEqual([]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret value replaced"));
    expect(puts).toEqual([{ id: "s-1", body: { data: { password: VALUE } } }]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: 'Edit secret "pve-root"' })).not.toBeInTheDocument());
    expect(document.body.innerHTML).not.toContain(VALUE);
    expect(placesHoldingValue()).toEqual([]);
  });

  it("Replace sends every entry the admin entered in the JSON text the server receives, keys named like object members included", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fillEntries(dialog, OBJECT_NAMED_ENTRIES);
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret value replaced"));
    expect(putTexts).toEqual([`{"data":${OBJECT_NAMED_DATA_TEXT}}`]);
  });

  it("Replace with nothing typed is refused before any request, so the stored value is kept", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(toastError.mock.calls).toEqual([[NO_FILLED_ENTRY_TEXT]]);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(puts).toEqual([]);
    expect(screen.getByRole("dialog", { name: 'Edit secret "pve-root"' })).toBe(dialog);
  });

  it("Replace sends only the entries filled: one added and left blank is not stored", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fillEntries(dialog, [["password", VALUE]]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Add entry" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret value replaced"));
    expect(putTexts).toEqual([`{"data":{"password":"${VALUE}"}}`]);
  });

  it("turning Replace off drops what was typed, and the save sends no value", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    const replace = within(dialog).getByRole("checkbox", { name: "Replace the stored value" });
    fireEvent.click(replace);
    fireEvent.change(within(dialog).getByLabelText("Entry 1 value"), { target: { value: VALUE } });
    fireEvent.click(replace);
    fireEvent.click(replace);
    expect(within(dialog).getByLabelText("Entry 1 value")).toHaveValue("");
    fireEvent.click(replace);
    // Nothing else changed, so there is nothing to send.
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("No changes to save"));
    expect(puts).toEqual([]);
    expect(placesHoldingValue()).toEqual([]);
  });

  it("a stored description holding a line break is read-only, kept, and never sent", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "token", description: "line one\nline two" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    const field = within(dialog).getByLabelText("Description (optional)");
    expect(field).toHaveAttribute("readonly");
    expect(field).toHaveAccessibleDescription(LOCKED_DESCRIPTION_HINT);
    expect(within(dialog).getByRole("button", { name: "Replace description" })).toHaveAccessibleDescription(
      LOCKED_DESCRIPTION_HINT,
    );
    fireEvent.change(within(dialog).getByLabelText("Type"), { target: { value: "api_key" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(putTexts).toHaveLength(1));
    expect(putTexts).toEqual(['{"type":"api_key"}']);
  });

  it("Replace description empties the field, and what is typed then is sent as the new description", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "token", description: "line one\nline two" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("button", { name: "Replace description" }));
    const field = within(dialog).getByLabelText("Description (optional)");
    expect(field).not.toHaveAttribute("readonly");
    expect(field).toHaveValue("");
    expect(field).toHaveAccessibleDescription(REPLACED_DESCRIPTION_HINT);
    expect(within(dialog).queryByRole("button", { name: "Replace description" })).not.toBeInTheDocument();
    fireEvent.change(field, { target: { value: "one line now" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret updated"));
    expect(putTexts).toEqual(['{"description":"one line now"}']);
    expect(await screen.findByRole("cell", { name: "one line now" })).toBeInTheDocument();
  });

  it("Replace description with the field left empty clears it, sending an empty description", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "token", description: "line one\nline two" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("button", { name: "Replace description" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret updated"));
    // The route keeps the stored description when given null, so an empty one is what clears it.
    expect(putTexts).toEqual(['{"description":""}']);
    await waitFor(() => expect(secrets[0].description).toBe(""));
  });

  it("Replace description is reached and pressed from the keyboard, and moves focus to the emptied field", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "token", description: "line one\nline two" })];
    const user = userEvent.setup();
    renderPage();
    const dialog = await openEdit("pve-root");
    const field = within(dialog).getByLabelText("Description (optional)");
    const replace = within(dialog).getByRole("button", { name: "Replace description" });
    field.focus();
    await user.tab();
    expect(replace).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(field).toHaveFocus();
    expect(field).toHaveValue("");
    await user.keyboard("typed by keyboard");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(putTexts).toHaveLength(1));
    expect(putTexts).toEqual(['{"description":"typed by keyboard"}']);
  });

  it("a stored description without a line break offers no Replace description control", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", description: "one line" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    expect(within(dialog).getByLabelText("Description (optional)")).not.toHaveAttribute("readonly");
    expect(within(dialog).queryByRole("button", { name: "Replace description" })).not.toBeInTheDocument();
  });

  it("the edit description refuses a pasted line break with a notice, and its fields opt out of password managers", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", description: "kept" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    const field = within(dialog).getByLabelText("Description (optional)");
    expect(fireEvent.paste(field, { clipboardData: { getData: () => "a\nb" } })).toBe(false);
    expect(within(dialog).getByRole("alert")).toHaveTextContent(ONE_LINE_FIELD_NOTICE);
    expect(field).toHaveAccessibleDescription(expect.stringContaining(ONE_LINE_FIELD_NOTICE));
    expect(field).toHaveValue("kept");
    expect(field).toHaveAttribute("data-1p-ignore", "true");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    const key = within(dialog).getByLabelText("Entry 1 key");
    expect(fireEvent.paste(key, { clipboardData: { getData: () => "user\n" } })).toBe(false);
    expect(key).toHaveAccessibleDescription(ONE_LINE_FIELD_NOTICE);
    expect(key).toHaveAttribute("data-lpignore", "true");
  });

  it("Save with no field changed sends no request and closes the dialog", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "token", description: "lab login" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    expect(within(dialog).getByLabelText("Type")).toHaveValue("token");
    expect(within(dialog).getByLabelText("Description (optional)")).toHaveValue("lab login");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: 'Edit secret "pve-root"' })).not.toBeInTheDocument());
    expect(toastSuccess.mock.calls).toEqual([["No changes to save"]]);
    expect(puts).toEqual([]);
    expect(putTexts).toEqual([]);
  });

  it.each(SINGLE_FIELD_CHANGES)("changing only %s sends only that field", async (_name, change, sent) => {
    secrets = [secret({ id: "s-1", name: "pve-root", type: "token", description: "lab login" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    change(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(putTexts).toHaveLength(1));
    expect(putTexts).toEqual([sent]);
  });

  it("a stored type holding a stray U+2069 is offered contained in its isolate, and kept as answered", async () => {
    // The option's text drops the stray U+2069 (issue #1841); its value is the type as answered.
    secrets = [secret({ id: "s-c", name: "legacy", type: "old\u2069\u202Etype", description: null })];
    renderPage();
    const dialog = await openEdit("legacy");
    const select = within(dialog).getByLabelText("Type");
    expect(select).toHaveValue("old\u2069\u202Etype");
    expect(within(select).getAllByRole("option")[0].textContent).toBe("\u2068old\u202Etype\u2069");
    fireEvent.change(within(dialog).getByLabelText("Description (optional)"), { target: { value: "kept type" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret updated"));
    expect(putTexts).toEqual(['{"description":"kept type"}']);
  });

  it("a secret of a type the page does not know keeps it unless the admin picks another", async () => {
    secrets = [secret({ id: "s-c", name: "legacy", type: "some_old_type", description: null })];
    renderPage();
    const dialog = await openEdit("legacy");
    const select = within(dialog).getByLabelText("Type");
    expect(select).toHaveValue("some_old_type");
    // Offered first, as the server answered it and isolated, then the five types.
    expect(within(select).getAllByRole("option").map((o) => [o.getAttribute("value"), o.textContent])).toEqual([
      ["some_old_type", "\u2068some_old_type\u2069"],
      ["api_key", "API key"],
      ["ssh_key", "SSH key"],
      ["password", "Password"],
      ["token", "Token"],
      ["generic", "Generic"],
    ]);
    fireEvent.change(within(dialog).getByLabelText("Description (optional)"), { target: { value: "kept type" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret updated"));
    expect(putTexts).toEqual(['{"description":"kept type"}']);

    // Picking another type and back again sends nothing about the type either.
    const again = await openEdit("legacy");
    fireEvent.change(within(again).getByLabelText("Type"), { target: { value: "generic" } });
    fireEvent.change(within(again).getByLabelText("Type"), { target: { value: "some_old_type" } });
    fireEvent.click(within(again).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("No changes to save"));
    expect(putTexts).toHaveLength(1);
  });

  it("a 404 (another admin deleted it) shows the server's text, and the refetched list drops the row", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    renderPage();
    const dialog = await openEdit("pve-root");
    secrets = [];
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fireEvent.change(within(dialog).getByLabelText("Entry 1 value"), { target: { value: VALUE } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Secret not found"));
    expect(await screen.findByText("No secrets yet")).toBeInTheDocument();
    expect(placesHoldingValue()).toEqual([]);
  });

  it.each([
    ["a network error", () => HttpResponse.error()],
    ["a 500", () => new HttpResponse("oops", { status: 500 })],
  ])("after %s the page says the change may have been saved", async (_case, answer) => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    updateAnswer = () => answer();
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fireEvent.change(within(dialog).getByLabelText("Entry 1 value"), { target: { value: VALUE } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(errorToasts()).toEqual([{ text: EDIT_LOST_TEXT, options: UNTIL_DISMISSED }]));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(placesHoldingValue()).toEqual([]);
  });

  it("an answer that lands after the page was left is reported as saved but unconfirmed", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    const store = updateAnswer;
    const held = hold(() => store("s-1", { data: {} }));
    updateAnswer = () => held.answer();
    renderPage();
    const dialog = await openEdit("pve-root");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Replace the stored value" }));
    fireEvent.change(within(dialog).getByLabelText("Entry 1 value"), { target: { value: VALUE } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await within(dialog).findByRole("button", { name: "Saving..." });
    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    fireEvent.click(within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
    await held.release();
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: 'The change to secret "\u2068pve-root\u2069" was saved after the page was left, so this page never confirmed it. Check the list.',
          options: BROKEN_UNTIL_DISMISSED,
        },
      ]),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(placesHoldingValue()).toEqual([]);
  });
});

describe("SecretsPage delete (OPS-SECRET-28)", () => {
  it("Delete asks first, and Cancel sends nothing", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete secret" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(deletes).toEqual([]);
    expect(screen.getByRole("cell", { name: "pve-root" })).toBeInTheDocument();
  });

  it("Delete deletes that secret, toasts, and the row is gone; a double click sends one request", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" }), secret({ id: "s-2", name: "other" })];
    const store = deleteAnswer;
    const held = hold(() => store("s-1"));
    deleteAnswer = () => held.answer();
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete secret" });
    const yes = within(confirm).getByRole("button", { name: "Delete" });
    fireEvent.click(yes);
    fireEvent.click(yes);
    await waitFor(() => expect(deletes).toEqual(["s-1"]));
    expect(yes).toBeDisabled();
    // The row's own actions wait too; the other row's do not.
    expect(within(rowOf("pve-root")).getByRole("button", { name: "Delete secret pve-root" })).toBeDisabled();
    expect(within(rowOf("pve-root")).getByRole("button", { name: "Edit secret pve-root" })).toBeDisabled();
    expect(within(rowOf("other")).getByRole("button", { name: "Delete secret other" })).toBeEnabled();
    await held.release();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret deleted"));
    await waitFor(() => expect(screen.queryByRole("cell", { name: "pve-root" })).not.toBeInTheDocument());
    expect(deletes).toEqual(["s-1"]);
  });

  it("a delete refused because hypervisors use the secret names them, isolated, and keeps the row", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    deleteAnswer = () =>
      HttpResponse.json(
        {
          detail: {
            error: "secret_in_use",
            hypervisor_ids: ["h1", "h2", "h3", "h4"],
            // A stray U+2069 is dropped, an open U+2067 is closed, a U+2029 is a space (issue #1841).
            hypervisor_names: ["pve-01", "\u202Elab-02", "lab\u2069\u202E-03", "\u05D0\u2067x\u2029\u202E-04"],
          },
        },
        { status: 409 },
      );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "Delete secret" })).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: 'Secret "\u2068pve-root\u2069" was not deleted: the hypervisors "\u2068pve-01\u2069", "\u2068\u202Elab-02\u2069", "\u2068lab\u202E-03\u2069", "\u2068\u05D0\u2067x \u202E-04\u2069\u2069" use it. Point each at another secret, or delete it, then try again.',
          options: BROKEN_UNTIL_DISMISSED,
        },
      ]),
    );
    expectDismissible(toastError.mock.calls[0][0]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Delete secret" })).not.toBeInTheDocument());
    expect(screen.getByRole("cell", { name: "pve-root" })).toBeInTheDocument();
  });

  it("one hypervisor is named in the singular", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    deleteAnswer = () =>
      HttpResponse.json(
        { detail: { error: "secret_in_use", hypervisor_ids: ["h1"], hypervisor_names: ["pve-01"] } },
        { status: 409 },
      );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "Delete secret" })).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(errorToasts()[0].text).toBe(
      'Secret "\u2068pve-root\u2069" was not deleted: the hypervisor "\u2068pve-01\u2069" uses it. Point it at another secret, or delete it, then try again.',
    );
  });

  it("a 503 (the reference check could not run) shows the server's text and keeps the row", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    deleteAnswer = () =>
      HttpResponse.json(
        { detail: "inventory service unreachable while checking secret references" },
        { status: 503 },
      );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "Delete secret" })).getByRole("button", { name: "Delete" }));
    const reads = client.getQueryState(["secrets"])?.dataUpdateCount ?? 0;
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("inventory service unreachable while checking secret references"),
    );
    // Refetched whatever the outcome; the row is still there.
    await waitFor(() => expect(client.getQueryState(["secrets"])?.dataUpdateCount).toBe(reads + 1));
    expect(screen.getByRole("cell", { name: "pve-root" })).toBeInTheDocument();
  });

  it.each([
    ["a 500", () => new HttpResponse("oops", { status: 500 })],
    ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["a network error", () => HttpResponse.error()],
  ])("a delete with no usable answer (%s) says it may have happened, until dismissed, and refetches the list", async (_case, answer) => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    deleteAnswer = () => {
      // The delete happened after all: the refetched list shows it.
      secrets = [];
      return answer();
    };
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "Delete secret" })).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: "No usable answer came back, so the secret may have been deleted. Check the list before trying again.",
          options: UNTIL_DISMISSED,
        },
      ]),
    );
    expectDismissible(toastError.mock.calls[0][0]);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(await screen.findByText("No secrets yet")).toBeInTheDocument();
  });

  it("a 404 (another admin deleted it) shows the server's text and refetches, so the stale row goes", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    deleteAnswer = () => {
      secrets = [];
      return HttpResponse.json({ detail: "Secret not found" }, { status: 404 });
    };
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete secret pve-root" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "Delete secret" })).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Secret not found"));
    expect(await screen.findByText("No secrets yet")).toBeInTheDocument();
  });
});

describe("SecretsPage key rotation (OPS-SECRET-29)", () => {
  it("asks first; Cancel sends nothing; Rotate sends one request and the list shows the new version", async () => {
    secrets = [secret({ id: "s-1", name: "pve-root", key_version: 1 })];
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Rotate Encryption Key" }));
    let confirm = await screen.findByRole("dialog", { name: "Rotate encryption key" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(rotations).toBe(0);

    fireEvent.click(screen.getByRole("button", { name: "Rotate Encryption Key" }));
    confirm = await screen.findByRole("dialog", { name: "Rotate encryption key" });
    expect(confirm).toHaveAccessibleDescription(ROTATE_CONFIRMATION_TEXT);
    const rotate = within(confirm).getByRole("button", { name: "Rotate" });
    fireEvent.click(rotate);
    fireEvent.click(rotate);
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Encryption key rotated to version 2; 1 secret re-encrypted"),
    );
    expect(rotations).toBe(1);
    await waitFor(() => expect(within(rowOf("pve-root")).getAllByRole("cell")[3]).toHaveTextContent("2"));
  });

  it.each([
    [
      "a conflict (409)",
      () =>
        HttpResponse.json(
          { detail: "Another key rotation committed first; nothing was changed. Retry." },
          { status: 409 },
        ),
      "Another key rotation committed first; nothing was changed. Retry.",
    ],
    [
      "key material unavailable (503)",
      () => HttpResponse.json({ detail: "Secret key material is unavailable to this service" }, { status: 503 }),
      "Secret key material is unavailable to this service",
    ],
  ])("after %s it shows the service's text and refetches the list", async (_case, answer, text) => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    rotateAnswer = answer;
    renderPage();
    await screen.findByRole("cell", { name: "pve-root" });
    fireEvent.click(screen.getByRole("button", { name: "Rotate Encryption Key" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Rotate encryption key" })).getByRole("button", { name: "Rotate" }),
    );
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    expect(toastSuccess).not.toHaveBeenCalled();
    await waitFor(() => expect(client.getQueryState(["secrets"])?.dataUpdateCount).toBe(2));
  });

  it.each([
    ["a 500", () => new HttpResponse("oops", { status: 500 })],
    ["a 504 from the gateway", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["a network error", () => HttpResponse.error()],
  ])("after %s it says the rotation may have happened or be in progress, until dismissed, and refetches", async (_case, answer) => {
    secrets = [secret({ id: "s-1", name: "pve-root" })];
    rotateAnswer = answer;
    renderPage();
    await screen.findByRole("cell", { name: "pve-root" });
    fireEvent.click(screen.getByRole("button", { name: "Rotate Encryption Key" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Rotate encryption key" })).getByRole("button", { name: "Rotate" }),
    );
    await waitFor(() => expect(errorToasts()).toEqual([{ text: ROTATE_LOST_TEXT, options: UNTIL_DISMISSED }]));
    expectDismissible(toastError.mock.calls[0][0]);
    expect(toastSuccess).not.toHaveBeenCalled();
    await waitFor(() => expect(client.getQueryState(["secrets"])?.dataUpdateCount).toBe(2));
  });
});
