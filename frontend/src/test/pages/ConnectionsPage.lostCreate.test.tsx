import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastSuccess = vi.hoisted(() => vi.fn());
const toastError = vi.hoisted(() => vi.fn());
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError, dismiss: vi.fn() } }));

import { CABLES_READ_AGAIN_LIMIT_MS } from "@/api/connections";
import { createQueryClient } from "@/lib/createQueryClient";
import { ConnectionsPage } from "@/pages/admin/ConnectionsPage";
import type { ConnectionCreate } from "@/types/connection.types";
import { SOURCE_DEVICE, SOURCE_PORTS, TARGET_DEVICE, TARGET_PORTS } from "../fixtures/wiringFixtures";
import { server } from "../mocks/server";
import { toastText } from "../toastText";

/*
 * A create that may have been stored is never called failed, and its end changes only the
 * dialog that sent it (issue #2574), on the real page against a cabling that keeps what it
 * is sent. Both forms: the batch and the single one.
 */

const NAMES: Record<string, string> = { [SOURCE_DEVICE]: "spine-1", [TARGET_DEVICE]: "leaf-2" };
const PORTS: Record<string, { name: string }[]> = { [SOURCE_DEVICE]: SOURCE_PORTS, [TARGET_DEVICE]: TARGET_PORTS };

/** What cabling holds, and how it answers; each test changes them. */
let cables: (ConnectionCreate & { id: string })[];
let requests: ConnectionCreate[][];
let answer: (stored: () => void, items: ConnectionCreate[]) => Response | Promise<Response>;
let readFails: boolean;
let holdReads: Promise<void> | null;

const store = (items: ConnectionCreate[]) =>
  items.forEach((item) => cables.push({ ...item, id: `c${cables.length + 1}` }));
const created = (items: ConnectionCreate[]) =>
  HttpResponse.json({
    created: items.length,
    rejected: 0,
    rows: items.map((_, index) => ({ index, status: "created", connection_id: `c${index}`, error: null })),
  });

const FORMS = {
  batch: {
    title: "Create multiple connections",
    failed: "Failed to create connections",
    reading: "No usable answer came back, so the 2 connections may have been created. Reading the connections again...",
    unread: "No usable answer came back, so the 2 connections may have been created. Nothing can be sent until they are read.",
    lost: "No usable answer came back, so the 2 connections may have been created. Check the list before trying again.",
    count: 2,
    success: "Created 2 connections",
    ok: created,
    button: () => screen.getByRole("button", { name: /^(Create \d connections?|Creating\.\.\.)$/ }),
    open: async () => {
      fireEvent.click(screen.getByRole("button", { name: "Multi" }));
      fireEvent.click(screen.getByRole("button", { name: "Create Connection" }));
      for (const [label, id] of [["Search Device A", SOURCE_DEVICE], ["Search Device B", TARGET_DEVICE]]) {
        fireEvent.change(await screen.findByLabelText(label), { target: { value: "de" } });
        fireEvent.click(await screen.findByRole("button", { name: NAMES[id] }));
      }
      await waitFor(() => expect(screen.getAllByTestId(/^port-row-/)).toHaveLength(SOURCE_PORTS.length + TARGET_PORTS.length));
    },
    fill: async () => {
      for (const [from, to] of [["eth1", "0/0/1"], ["eth3", "0/0/2"]]) {
        for (const name of [from, to]) {
          const row = screen.getAllByTestId(/^port-row-/).find((el) => within(el).queryByText(name))!;
          fireEvent.mouseDown(row);
          fireEvent.mouseUp(row);
        }
      }
      await screen.findByRole("button", { name: "Create 2 connections" });
    },
  },
  single: {
    title: "Create Connection",
    failed: "Failed to create connection",
    reading: "No usable answer came back, so the connection may have been created. Reading the connections again...",
    unread: "No usable answer came back, so the connection may have been created. Nothing can be sent until they are read.",
    lost: "No usable answer came back, so the connection may have been created. Check the list before trying again.",
    count: 1,
    success: "Connection created",
    ok: (items: ConnectionCreate[]) => HttpResponse.json({ ...items[0], id: "c1" }, { status: 201 }),
    button: () => within(screen.getByRole("dialog")).getByRole("button", { name: /^(Create|Creating\.\.\.)$/ }),
    open: async () => {
      fireEvent.click(screen.getByRole("button", { name: "Single" }));
      fireEvent.click(screen.getByRole("button", { name: "Create Connection" }));
      await screen.findByRole("dialog", { name: "Create Connection" });
    },
    fill: async () => {
      for (const [port, id, name] of [["Port A", SOURCE_DEVICE, "eth1"], ["Port B", TARGET_DEVICE, "0/0/1"]]) {
        fireEvent.change(screen.getAllByPlaceholderText("Search devices...")[0], { target: { value: "de" } });
        fireEvent.click(await screen.findByRole("button", { name: NAMES[id] }));
        await waitFor(() => expect(screen.getByLabelText(port).querySelectorAll("option").length).toBeGreaterThan(1));
        fireEvent.change(screen.getByLabelText(port), { target: { value: name } });
      }
    },
  },
} as const;
type FormName = keyof typeof FORMS;
const FORM_NAMES = Object.keys(FORMS) as FormName[];

const never = new Promise<never>(() => {});
const errors = () => toastError.mock.calls.map(([message, options]) => ({ text: toastText(message), stays: options?.duration === Infinity }));
const dialog = () => screen.queryByRole("dialog");
const settled = () => act(async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 0)); });

async function openPage(name: FormName) {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConnectionsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await FORMS[name].open();
  await FORMS[name].fill();
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  cables = [];
  requests = [];
  readFails = false;
  holdReads = null;
  const take = async (items: ConnectionCreate[]) => {
    requests.push(items);
    return answer(() => store(items), items);
  };
  server.use(
    http.get("/api/inventory/devices", () => {
      const items = Object.entries(NAMES).map(([id, name]) => ({ id, name, topology_type: "PHYSICAL" }));
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 20 });
    }),
    http.get("/api/inventory/devices/:id/ports", ({ params }) => HttpResponse.json(PORTS[String(params.id)])),
    http.get("/api/cabling/connections", async ({ request }) => {
      const id = new URL(request.url).searchParams.get("device_id");
      if (id && requests.length > 0) {
        await holdReads;
        if (readFails) return HttpResponse.json({ detail: "cabling is restarting" }, { status: 503 });
      }
      const items = cables.filter((c) => !id || c.device_a_id === id || c.device_b_id === id);
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 });
    }),
    http.post("/api/cabling/connections/bulk", async ({ request }) =>
      take(((await request.json()) as { items: ConnectionCreate[] }).items),
    ),
    http.post("/api/cabling/connections", async ({ request }) => take([(await request.json()) as ConnectionCreate])),
  );
});

/** [what, whether cabling stored it, the answer]: each leaves the outcome unknown. */
const LOST: [string, boolean, () => Response][] = [
  ["a cut connection after the store", true, () => HttpResponse.error()],
  ["a cut connection before the store", false, () => HttpResponse.error()],
  ["a 500 with a sentence", true, () => HttpResponse.json({ detail: "Internal Server Error" }, { status: 500 })],
  ["a gateway's 502", true, () => new HttpResponse("Bad Gateway", { status: 502 })],
  ["a gateway's 503", false, () => new HttpResponse("no available server", { status: 503 })],
  ["a 504", true, () => new HttpResponse(null, { status: 504 })],
  ["a 200 with a page", true, () => new HttpResponse("<html></html>", { headers: { "Content-Type": "text/html" } })],
  ["a 200 with an empty object", true, () => HttpResponse.json({})],
  ["a 200 with null", true, () => HttpResponse.json(null)],
];
/** Each says that nothing was stored. */
const REFUSED: [string, () => Response, string | null][] = [
  ["a 403 with a reason", () => HttpResponse.json({ detail: "Admin role required" }, { status: 403 }), "Admin role required"],
  ["a 422 with a list", () => HttpResponse.json({ detail: [{ loc: ["body", "port_a"], msg: "too long" }] }, { status: 422 }), "port_a: too long"],
  ["a 409 with a reason", () => HttpResponse.json({ detail: "taken" }, { status: 409 }), "taken"],
  ["a 429", () => HttpResponse.json({ detail: "slow down" }, { status: 429 }), "slow down"],
  ["a 400 with no reason", () => new HttpResponse(null, { status: 400 }), null],
  ["cabling's own 503", () => HttpResponse.json({ detail: "no connections were created" }, { status: 503 }), "no connections were created"],
];

describe.each(FORM_NAMES)("the %s form", (name) => {
  const form = FORMS[name];
  const each = <T extends readonly unknown[]>(rows: T[]) => rows;

  it.each(each(LOST))("%s: says that it may have been created, reads again, and shows what is stored before a second press", async (_what, stored, reply) => {
    answer = (keep) => {
      if (stored) keep();
      return reply();
    };
    await openPage(name);
    let release!: () => void;
    holdReads = new Promise((resolve) => (release = resolve));
    fireEvent.click(form.button());

    await waitFor(() => expect(errors()).toEqual([{ text: form.lost, stays: true }]));
    expect(toastSuccess).not.toHaveBeenCalled();
    // While the cables are being read nothing can be sent again.
    expect(await screen.findByText(form.reading)).toBeInTheDocument();
    expect(form.button()).toBeDisabled();
    fireEvent.click(form.button());
    release();

    await waitFor(() => expect(form.button()).toBeEnabled());
    expect(requests).toHaveLength(1);
    if (name === "batch") {
      const says = stored
        ? "2 of 2 staged connections are stored. Remove a stored line, or confirming creates it a second time."
        : "none of this batch's connections was there yet.";
      expect(screen.getByTestId("submit-summary")).toHaveTextContent(`The connections were read again: ${says}`);
      expect(screen.queryAllByText("stored now")).toHaveLength(stored ? 2 : 0);
    } else {
      expect(screen.queryAllByText(/a connection between these two ports is stored/)).toHaveLength(stored ? 1 : 0);
      expect(screen.queryAllByText(/no connection between these two ports was there yet/)).toHaveLength(stored ? 0 : 1);
    }
  });

  it.each(each(REFUSED))("%s: shows why, keeps the form, and may be sent again at once", async (_what, reply, why) => {
    answer = reply;
    await openPage(name);
    fireEvent.click(form.button());
    const text = why ?? form.failed;
    if (name === "batch") expect(await screen.findByRole("alert")).toHaveTextContent(text);
    else await waitFor(() => expect(errors()).toEqual([{ text, stays: false }]));
    await waitFor(() => expect(form.button()).toBeEnabled());
    expect(screen.queryByText(/read again/)).not.toBeInTheDocument();
  });

  it("a read after a lost answer that fails holds the button, says so, and Retry reads again", async () => {
    answer = (keep) => {
      keep();
      return HttpResponse.error();
    };
    await openPage(name);
    readFails = true;
    fireEvent.click(form.button());
    const notice = await screen.findByText(form.unread);
    expect(form.button()).toBeDisabled();
    readFails = false;
    const alert = notice.closest<HTMLElement>("[role=alert]")!;
    expect(alert).toHaveTextContent("Could not load the stored connections. cabling is restarting");
    const retry = within(alert).getByRole("button", { name: "Retry loading the stored connections" });
    retry.focus();
    let release!: () => void;
    holdReads = new Promise((resolve) => (release = resolve));
    fireEvent.click(retry);
    await waitFor(() => expect(retry).toHaveTextContent("Retrying..."));
    expect(retry).toHaveFocus();
    expect(form.button()).toBeDisabled();
    release();
    await waitFor(() => expect(form.button()).toBeEnabled());
    expect(screen.getAllByText(name === "batch" ? "stored now" : /a connection between these two ports is stored/)).toHaveLength(form.count);
  });

  it.each([
    ["is never answered", () => never],
    ["answers something else", () => HttpResponse.json({ items: [{ id: "c1" }], total: 1, skip: 0, limit: 500 })],
    ["answers connections with no id", () => HttpResponse.json({ items: cables.map((cable) => ({ ...cable, id: undefined })), total: cables.length, skip: 0, limit: 500 })],
  ])("a read after a lost answer that %s is not taken as none: the button stays held", async (_what, reply) => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    try {
      answer = (keep) => {
        keep();
        return HttpResponse.error();
      };
      await openPage(name);
      server.use(
        http.get("/api/cabling/connections", ({ request }) =>
          new URL(request.url).searchParams.has("device_id") ? reply() : undefined,
        ),
      );
      fireEvent.click(form.button());
      await waitFor(() => expect(errors()).toEqual([{ text: form.lost, stays: true }]));
      await act(() => vi.advanceTimersByTimeAsync(CABLES_READ_AGAIN_LIMIT_MS));
      await screen.findByText(form.unread);
      expect(form.button()).toBeDisabled();
      expect(screen.queryByText(/The connections were read again/)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("Retry reads again also after an answer of another shape", async () => {
    answer = (keep) => {
      keep();
      return HttpResponse.error();
    };
    await openPage(name);
    let unusable = true;
    server.use(
      http.get("/api/cabling/connections", ({ request }) =>
        unusable && new URL(request.url).searchParams.get("device_id") === SOURCE_DEVICE
          ? HttpResponse.json({ items: [{ id: "c1" }], total: 1, skip: 0, limit: 500 })
          : undefined,
      ),
    );
    fireEvent.click(form.button());
    await screen.findByText(form.unread);
    unusable = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry loading the stored connections" }));
    await waitFor(() => expect(form.button()).toBeEnabled());
    expect(screen.getAllByText(name === "batch" ? "stored now" : /a connection between these two ports is stored/)).toHaveLength(form.count);
  });

  it("Retry reads again also while the read before it is still not answered", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    try {
      answer = (keep) => {
        keep();
        return HttpResponse.error();
      };
      await openPage(name);
      let answers = false;
      server.use(
        http.get("/api/cabling/connections", ({ request }) =>
          !answers && new URL(request.url).searchParams.has("device_id") ? never : undefined,
        ),
      );
      fireEvent.click(form.button());
      await waitFor(() => expect(errors()).toEqual([{ text: form.lost, stays: true }]));
      await act(() => vi.advanceTimersByTimeAsync(CABLES_READ_AGAIN_LIMIT_MS));
      await screen.findByText(form.unread);
      answers = true;
      fireEvent.click(screen.getByRole("button", { name: "Retry loading the stored connections" }));
      await waitFor(() => expect(form.button()).toBeEnabled());
      expect(screen.getAllByText(name === "batch" ? "stored now" : /a connection between these two ports is stored/)).toHaveLength(form.count);
    } finally {
      vi.useRealTimers();
    }
  });

  it("a double click before the page has drawn the first sends once", async () => {
    answer = (keep, items) => {
      keep();
      return form.ok(items);
    };
    await openPage(name);
    const button = form.button();
    act(() => {
      button.click();
      button.click();
    });
    await waitFor(() => expect(toastSuccess.mock.calls).toEqual([[form.success]]));
    expect(requests).toHaveLength(1);
    expect(dialog()).toBeNull();
  });

  /** The answer comes when `release` is called; `reopen` opens and fills the form again first. */
  async function late(reply: (items: ConnectionCreate[]) => Response, reopen: boolean) {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    answer = async (keep, items) => {
      await held;
      keep();
      return reply(items);
    };
    await openPage(name);
    fireEvent.click(form.button());
    await waitFor(() => expect(requests).toHaveLength(1));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(dialog()).toBeNull();
    if (reopen) {
      await form.open();
      await form.fill();
    }
    release();
    await waitFor(() => expect(toastSuccess.mock.calls.length + toastError.mock.calls.length).toBe(1));
    await settled();
    if (reopen) {
      // The new form is as it was filled.
      expect(screen.getByRole("dialog", { name: form.title })).toBeInTheDocument();
      expect(form.button()).toBeEnabled();
      expect(form.button()).toHaveTextContent(name === "batch" ? "Create 2 connections" : "Create");
      expect(screen.queryByTestId("submit-summary")).not.toBeInTheDocument();
      expect(screen.queryByText(/read again|Reading the connections/)).not.toBeInTheDocument();
    } else expect(dialog()).toBeNull();
  }

  it.each([["closed", false], ["closed and opened again", true]] as const)("a late success, its dialog %s, is told in a toast and changes no dialog", async (_what, reopen) => {
    await late(form.ok, reopen);
    expect(toastSuccess.mock.calls).toEqual([[form.success]]);
  });

  it.each([["closed", false], ["closed and opened again", true]] as const)("a late refusal, its dialog %s, is told in a toast", async (_what, reopen) => {
    await late(() => HttpResponse.json({ detail: "Admin role required" }, { status: 403 }), reopen);
    expect(errors()).toEqual([{ text: "Admin role required", stays: false }]);
  });

  it.each([["closed", false], ["closed and opened again", true]] as const)("a late lost answer, its dialog %s, says in a toast what may have been created", async (_what, reopen) => {
    await late(() => HttpResponse.error(), reopen);
    expect(errors()).toEqual([{ text: form.lost, stays: true }]);
  });
});

it("the single form says nothing of an earlier read while a second lost create is read", async () => {
  const form = FORMS.single;
  answer = (keep) => {
    keep();
    return HttpResponse.error();
  };
  await openPage("single");
  fireEvent.click(form.button());
  await screen.findByText(/a connection between these two ports is stored/);
  holdReads = new Promise(() => {});
  fireEvent.click(form.button());
  await screen.findByText(form.reading);
  expect(screen.queryByText(/The connections were read again/)).not.toBeInTheDocument();
  expect(requests).toHaveLength(2);
});

it("the single form says nothing of a pair whose device was not read", async () => {
  answer = () => HttpResponse.error();
  await openPage("single");
  fireEvent.click(FORMS.single.button());
  const said = /no connection between these two ports was there yet/;
  await screen.findByText(said);
  // The other end of Device A's pair is chosen: its connections were never read.
  fireEvent.click(screen.getAllByRole("button", { name: "Change" })[0]);
  expect(screen.queryByText(said)).not.toBeInTheDocument();
  fireEvent.change(screen.getByPlaceholderText("Search devices..."), { target: { value: "de" } });
  fireEvent.click(await screen.findByRole("button", { name: NAMES[TARGET_DEVICE] }));
  await waitFor(() => expect(screen.getByLabelText("Port A").querySelectorAll("option").length).toBeGreaterThan(1));
  fireEvent.change(screen.getByLabelText("Port A"), { target: { value: "0/0/2" } });
  expect(screen.queryByText(/The connections were read again/)).not.toBeInTheDocument();
});

it("the single form speaks of a lost create only while the two ports it sent are chosen", async () => {
  answer = (keep) => {
    keep();
    return HttpResponse.error();
  };
  await openPage("single");
  fireEvent.click(FORMS.single.button());
  const stored = /a connection between these two ports is stored/;
  await screen.findByText(stored);
  // A pair that was never sent: no create of it can still be running.
  fireEvent.change(screen.getByLabelText("Port A"), { target: { value: "eth3" } });
  expect(screen.queryByText(/The connections were read again/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Port A"), { target: { value: "eth1" } });
  expect(screen.getByText(stored)).toBeInTheDocument();
  // A refused second press stored nothing, so what was read still holds.
  answer = () => HttpResponse.json({ detail: "slow down" }, { status: 429 });
  fireEvent.click(FORMS.single.button());
  await waitFor(() => expect(errors()).toHaveLength(2));
  await settled();
  expect(screen.getByText(stored)).toBeInTheDocument();
});

describe("the single form after a lost create", () => {
  afterEach(() => {
    delete PORTS["device-third"];
    delete NAMES["device-third"];
  });

  const form = FORMS.single;
  const SAYS = "The connections were read again: a connection between these two ports is stored. Create adds a second one.";
  const NONE =
    "The connections were read again: no connection between these two ports was there yet. The create may still be running, so wait a moment before you create it again.";
  const said = () => screen.queryByText(/The connections were read again/)?.textContent ?? null;
  const choose = (port: string, name: string) => fireEvent.change(screen.getByLabelText(port), { target: { value: name } });
  async function chooseDevice(side: "Device A" | "Device B", id: string, name: string) {
    fireEvent.click(within(screen.getByText(side).parentElement!).getByRole("button", { name: "Change" }));
    fireEvent.change(screen.getByPlaceholderText("Search devices..."), { target: { value: "de" } });
    fireEvent.click(await screen.findByRole("button", { name: NAMES[id] }));
    const port = side.replace("Device", "Port");
    await waitFor(() => expect(screen.getByLabelText(port).querySelectorAll("option").length).toBeGreaterThan(1));
    choose(port, name);
  }
  async function loseOne(stored: boolean) {
    answer = (keep) => {
      if (stored) keep();
      return HttpResponse.error();
    };
    const sent = requests.length;
    fireEvent.click(form.button());
    await waitFor(() => expect(requests).toHaveLength(sent + 1));
    await screen.findByText(/The connections were read again/);
  }

  it("a stored pair is still known after another create was lost", async () => {
    await openPage("single");
    await loseOne(true);
    choose("Port A", "eth3");
    choose("Port B", "0/0/2");
    expect(said()).toBeNull();
    await loseOne(false);
    choose("Port A", "eth1");
    choose("Port B", "0/0/1");
    expect(said()).toBe(SAYS);
  });

  it("a stored pair is still known after a create from another device was lost", async () => {
    PORTS["device-third"] = TARGET_PORTS;
    NAMES["device-third"] = "core-3";
    await openPage("single");
    await loseOne(true);
    await chooseDevice("Device A", "device-third", "0/0/1");
    await chooseDevice("Device B", "device-third", "0/0/2");
    await loseOne(false);
    expect(said()).toBe(NONE);
    await chooseDevice("Device A", SOURCE_DEVICE, "eth1");
    await chooseDevice("Device B", TARGET_DEVICE, "0/0/1");
    expect(said()).toBe(SAYS);
  });

  it.each([[true, SAYS], [false, NONE]])("the same two ports chosen the other way round are the same pair (stored: %s)", async (stored, says) => {
    await openPage("single");
    await loseOne(stored);
    await chooseDevice("Device A", TARGET_DEVICE, "0/0/1");
    await chooseDevice("Device B", SOURCE_DEVICE, "eth1");
    expect(said()).toBe(says);
  });

  it("a pair that was not sent, but that the read showed joined, is said to be stored", async () => {
    store([{ device_a_id: TARGET_DEVICE, port_a: "0/0/2", device_b_id: SOURCE_DEVICE, port_b: "eth3", connection_type: "ethernet" }]);
    await openPage("single");
    await loseOne(false);
    choose("Port A", "eth3");
    expect(said()).toBeNull();
    choose("Port B", "0/0/2");
    expect(said()).toBe(SAYS);
  });

  it("the newest read of a device counts", async () => {
    await openPage("single");
    await loseOne(true);
    cables = [];
    await loseOne(false);
    expect(said()).toBe(NONE);
  });
});

describe("the batch form alone", () => {
  const form = FORMS.batch;

  it("a line whose earlier duplicate was deleted meanwhile is said to be stored", async () => {
    const cable = { device_a_id: SOURCE_DEVICE, port_a: "eth1", device_b_id: TARGET_DEVICE, port_b: "0/0/1", connection_type: "ethernet" };
    cables = [{ ...cable, id: "earlier" }];
    answer = (keep) => {
      cables = [];
      keep();
      return HttpResponse.error();
    };
    await openPage("batch");
    fireEvent.click(form.button());
    await waitFor(() => expect(screen.getByTestId("submit-summary")).toHaveTextContent("2 of 2 staged connections are stored."));
    expect(screen.getAllByText("stored now")).toHaveLength(2);
  });

  it("a line refused by an earlier send and stored by the lost one is not shown as refused", async () => {
    answer = (_keep, items) =>
      HttpResponse.json({
        created: 0,
        rejected: 2,
        rows: items.map((_, index) => ({ index, status: "rejected", connection_id: null, error: "not in one group" })),
      });
    await openPage("batch");
    fireEvent.click(form.button());
    expect(await screen.findAllByText("not in one group")).toHaveLength(2);
    answer = (keep) => {
      keep();
      return HttpResponse.error();
    };
    await waitFor(() => expect(form.button()).toBeEnabled());
    readFails = true;
    fireEvent.click(form.button());
    await screen.findByText(form.unread);
    expect(screen.queryByText("not in one group")).not.toBeInTheDocument();
    expect(screen.queryByText("REJECTED")).not.toBeInTheDocument();
    readFails = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry loading the stored connections" }));
    await waitFor(() => expect(screen.getAllByText("stored now")).toHaveLength(2));
    expect(screen.queryByText("REJECTED")).not.toBeInTheDocument();
  });

  it("a line found stored and refused since keeps its mark and loses its reason when the next answer is lost", async () => {
    answer = (keep) => {
      keep();
      return HttpResponse.error();
    };
    await openPage("batch");
    fireEvent.click(form.button());
    await waitFor(() => expect(screen.getAllByText("stored now")).toHaveLength(2));
    answer = (_keep, items) =>
      HttpResponse.json({
        created: 0,
        rejected: 2,
        rows: items.map((_, index) => ({ index, status: "rejected", connection_id: null, error: "not in one group" })),
      });
    fireEvent.click(form.button());
    expect(await screen.findAllByText("not in one group")).toHaveLength(2);
    await waitFor(() => expect(form.button()).toBeEnabled());
    answer = () => HttpResponse.error();
    readFails = true;
    fireEvent.click(form.button());
    await screen.findByText(form.unread);
    expect(screen.queryByText("not in one group")).not.toBeInTheDocument();
    expect(screen.getAllByText("stored now")).toHaveLength(2);
  });

  it("a late answer that refuses a row names the row and why, and stays", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    answer = async () => {
      await held;
      return HttpResponse.json({
        created: 1,
        rejected: 1,
        rows: [
          { index: 0, status: "created", connection_id: "c1", error: null },
          { index: 1, status: "rejected", connection_id: null, error: "not in one group" },
        ],
      });
    };
    await openPage("batch");
    fireEvent.click(form.button());
    await waitFor(() => expect(requests).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    release();
    await waitFor(() =>
      expect(errors()).toEqual([
        { text: "Created 1 of 2 connections. Rejected: \u2068eth3\u2069 to \u20680/0/2\u2069 (\u2068not in one group\u2069).", stays: true },
      ]),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it.each([
    ["a row missing", (items: ConnectionCreate[]) => ({ created: items.length, rejected: 0, rows: [{ index: 0, status: "created", error: null }] })],
    ["the same row twice", () => ({ created: 2, rejected: 0, rows: [0, 0].map((index) => ({ index, status: "created", error: null })) })],
    ["a row too many", () => ({ created: 3, rejected: 0, rows: [0, 1, 2].map((index) => ({ index, status: "created", error: null })) })],
    ["a row with another status", () => ({ created: 2, rejected: 0, rows: [0, 1].map((index) => ({ index, status: "done", error: null })) })],
  ])("a 200 with %s does not say what was created", async (_what, body) => {
    answer = (keep, items) => {
      keep();
      return HttpResponse.json(body(items));
    };
    await openPage("batch");
    fireEvent.click(form.button());
    await waitFor(() => expect(errors()).toEqual([{ text: form.lost, stays: true }]));
    await waitFor(() => expect(screen.getAllByText("stored now")).toHaveLength(2));
  });

  it("another tab's send of the same batch, between the lost send and the read, shows as stored", async () => {
    answer = (_keep, items) => {
      store(items.slice(0, 1));
      return HttpResponse.error();
    };
    await openPage("batch");
    fireEvent.click(form.button());
    await waitFor(() => expect(screen.getByTestId("submit-summary")).toHaveTextContent("1 of 2 staged connections are stored."));
    expect(screen.getAllByText("stored now")).toHaveLength(1);
  });

  it.each([["answered", false], ["refused", true]])("another device chosen while the cables are read ends the wait, and the read %s later says nothing", async (_what, fails) => {
    answer = () => HttpResponse.error();
    await openPage("batch");
    let release!: () => void;
    holdReads = new Promise((resolve) => (release = resolve));
    fireEvent.click(form.button());
    await screen.findByText(form.reading);
    fireEvent.click(screen.getAllByRole("button", { name: "Change" })[0]);
    expect(screen.queryByText(form.reading)).not.toBeInTheDocument();
    readFails = fails;
    release();
    await settled();
    expect(screen.queryByTestId("submit-summary")).not.toBeInTheDocument();
    expect(screen.queryByText(form.unread)).not.toBeInTheDocument();
  });

  it("a line that was a duplicate before the batch is said to be stored only when there is one cable more", async () => {
    store([{ device_a_id: TARGET_DEVICE, port_a: "0/0/1", device_b_id: SOURCE_DEVICE, port_b: "eth1", connection_type: "ethernet" }]);
    answer = () => HttpResponse.error();
    await openPage("batch");
    fireEvent.click(form.button());
    await waitFor(() => expect(screen.getByTestId("submit-summary")).toHaveTextContent("none of this batch's connections was there yet."));
    expect(screen.queryByText("stored now")).not.toBeInTheDocument();
    expect(screen.getByTestId("duplicate-notice")).toHaveTextContent("1 staged pair duplicates an existing connection");
  });
});
