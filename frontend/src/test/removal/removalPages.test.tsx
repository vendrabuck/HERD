import { http, HttpResponse } from "msw";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The toast surface, spied so a test reads every text a toast was given.
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: Object.assign((...args: unknown[]) => toastSuccess(...args), {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: vi.fn(),
  }),
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { toastText } from "../toastText";
import { REMOVAL_ROUTES, type RemovalRoute } from "./removalRoutes";
import { PAGE_DRIVERS, type PageDriver } from "./pageDrivers";

// Every removal the route table says a page shows through the removal outcome
// helpers, driven through the real page with its real hooks and the real API
// client; only the network answers are scripted (issue #1782). For each row:
// a refusal with text shows that text, a refusal without text shows the
// page's fallback, a 503 the service wrote is a refusal or a lost answer by the
// row's rule, a gateway 503, a 500, a gateway 504, and a network error say the removal may have
// happened in a toast that stays until dismissed, and in each case the
// message is shown while the read the removal starts is still held, which
// proves the message does not wait for that read; a removal the server takes
// shows no error and reads the list again too. And the row's repeat guard
// holds after a success (issue #1799): with the read the removal starts still
// held, the same clicks again send nothing, and once that read lands the page
// shows what is stored.

export function routeKey(row: Pick<RemovalRoute, "caller" | "hook">): string {
  return `${row.caller}#${row.hook}`;
}

const REFUSAL = "Refused by the test";
const UNTIL_DISMISSED = { duration: Infinity };

type Expect = { text: string; untilDismissed: boolean };

interface FailureCase {
  name: string;
  answer: () => Response;
  expect: (row: RemovalRoute, driver: PageDriver) => Expect;
}

function refusal(driver: PageDriver, withText: boolean): Expect {
  if (driver.bulk) {
    return {
      text: withText ? driver.bulk.refusedWithText(REFUSAL) : driver.bulk.refusedWithoutText,
      untilDismissed: false,
    };
  }
  return { text: withText ? REFUSAL : driver.fallback, untilDismissed: false };
}

const lost = (_row: RemovalRoute, driver: PageDriver): Expect => ({ text: driver.lost, untilDismissed: true });

const FAILURES: FailureCase[] = [
  {
    name: "a refusal with text (409)",
    answer: () => HttpResponse.json({ detail: REFUSAL }, { status: 409 }),
    expect: (_row, driver) => refusal(driver, true),
  },
  {
    name: "a refusal with no text (403)",
    answer: () => new HttpResponse(null, { status: 403 }),
    expect: (_row, driver) => refusal(driver, false),
  },
  {
    name: "a 503 with the service's text",
    answer: () => HttpResponse.json({ detail: REFUSAL }, { status: 503 }),
    expect: (row, driver) => (row.rule === "4xx-or-503" ? refusal(driver, true) : lost(row, driver)),
  },
  {
    name: "a gateway 503",
    answer: () => new HttpResponse("Service Unavailable", { status: 503 }),
    expect: lost,
  },
  { name: "a 500", answer: () => new HttpResponse("Internal Server Error", { status: 500 }), expect: lost },
  { name: "a gateway 504", answer: () => new HttpResponse("Gateway Timeout", { status: 504 }), expect: lost },
  { name: "a network error", answer: () => HttpResponse.error(), expect: lost },
];

const FAILURE_CASES = FAILURES.map((c) => [c.name, c] as const);

let reads = 0;
let removals = 0;
let holding = false;
let releaseHeld: () => void = () => {};
let held: Promise<void> = Promise.resolve();
let removalAnswer: () => Response | Promise<Response>;
// Once set, a read after the first removal answers what is stored after it.
let storedAfter = false;

function hold() {
  holding = true;
  held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
}

function setUp(driver: PageDriver) {
  // Anything the page reads that the driver does not script answers 404, so
  // no request leaves the test. Its own call, first: a later server.use goes
  // before it.
  server.use(http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })));
  server.use(
    ...driver.others(),
    http.get(driver.read.path, async () => {
      reads += 1;
      if (holding) await held;
      const body = storedAfter && removals > 0 ? driver.read.after() : driver.read.answer();
      return body instanceof Response ? body : HttpResponse.json(body as never);
    }),
    http[driver.removal.method](driver.removal.path, () => {
      removals += 1;
      return removalAnswer();
    }),
  );
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[driver.entry]}>
        <Routes>
          <Route path={driver.path} element={driver.element()} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function errorToasts(): Expect[] {
  return toastError.mock.calls.map(([message, options]) => ({
    text: toastText(message),
    untilDismissed: JSON.stringify(options) === JSON.stringify(UNTIL_DISMISSED),
  }));
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  reads = 0;
  removals = 0;
  holding = false;
  storedAfter = false;
  useAuthStore.setState({
    user: { id: "user-1", role: "admin", username: "admin", email: "admin@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

afterEach(() => {
  releaseHeld();
  cleanup();
});

// Rows not driven here, each pinned elsewhere: the fork version restore is
// driven through its one caller in useForkVersionPreview.test.tsx, the
// notification bell's delete in NotificationBell.test.tsx, the topology version
// restore in TopologyEditorPage.HistoryAndSave.test.tsx (it reads the topology
// again rather than a list), and the device config restore in
// DeviceConfigSection.test.tsx.
const NOT_DRIVEN_HERE = new Set([
  "hooks/useForkVersionPreview.ts#useRestoreForkVersion",
  "components/NotificationBell.tsx#useDeleteNotification",
  "pages/TopologyEditorPage.tsx#useRestoreVersion",
  "components/device-config/DeviceConfigSection.tsx#useRestoreDeviceConfigVersion",
]);

// Every row that shows its outcome through the helpers (moved by issue #1782
// or before it) and is not pinned elsewhere.
const DRIVEN = REMOVAL_ROUTES.filter((row) => row.status !== "left" && !NOT_DRIVEN_HERE.has(routeKey(row)));

describe("the removal route table drives the page tests (issue #1782)", () => {
  it("every row that is not left has a page driver or a test elsewhere, and every driver has a row", () => {
    expect(Object.keys(PAGE_DRIVERS).sort()).toEqual(DRIVEN.map(routeKey).sort());
  });
});

function shownDone(driver: PageDriver) {
  if ("toast" in driver.done) {
    expect(toastSuccess).toHaveBeenCalledWith(driver.done.toast);
  } else {
    expect(screen.queryByRole("dialog", { name: driver.done.dialogClosed })).not.toBeInTheDocument();
  }
}

describe.each(DRIVEN.map((row) => [routeKey(row), row] as const))(
  "%s",
  (_key, row) => {
    const driver = PAGE_DRIVERS[routeKey(row)];

    it("a removal the server takes shows no error and reads the list again", async () => {
      removalAnswer = driver.removal.ok;
      setUp(driver);
      await waitFor(() => expect(reads).toBeGreaterThan(0));
      const firstReads = reads;
      await driver.start();
      await waitFor(() => expect(removals).toBe(1));
      await waitFor(() => expect(reads).toBeGreaterThan(firstReads));
      await waitFor(() => shownDone(driver));
      expect(toastError).not.toHaveBeenCalled();
    });

    it("after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored", async () => {
      removalAnswer = driver.removal.ok;
      storedAfter = true;
      setUp(driver);
      await waitFor(() => expect(reads).toBeGreaterThan(0));
      const firstReads = reads;
      hold();
      await driver.start();
      await waitFor(() => expect(removals).toBe(1));
      await waitFor(() => shownDone(driver));
      // The read the success started has arrived and is still unanswered.
      await waitFor(() => expect(reads).toBeGreaterThan(firstReads));
      // The user tries again on what the page now shows: the row's guard
      // (removalRoutes.ts, repeatGuard) must leave nothing to send.
      await driver.start(true);
      releaseHeld();
      await waitFor(() => expect(driver.shown()).toBe(true));
      expect(removals).toBe(1);
      expect(toastError).not.toHaveBeenCalled();
    });

    it.each(FAILURE_CASES)(
      "%s shows its text while the read it starts is held, then the list is read again",
      async (_name, failure) => {
        removalAnswer = failure.answer;
        setUp(driver);
        // The page's own first read answers; every read after the removal is held.
        await waitFor(() => expect(reads).toBeGreaterThan(0));
        const firstReads = reads;
        hold();
        await driver.start();
        await waitFor(() => expect(errorToasts()).toEqual([failure.expect(row, driver)]));
        // The read the failure started has arrived and is still unanswered.
        await waitFor(() => expect(reads).toBeGreaterThan(firstReads));
        expect(removals).toBe(1);
        expect(toastSuccess).not.toHaveBeenCalled();
        releaseHeld();
      },
    );
  },
);

describe("a removal whose requests are out cannot be sent again (issue #1782)", () => {
  it("the Inventory page's Delete Selected is disabled while its deletes are out, and a repeat sends nothing", async () => {
    const driver = PAGE_DRIVERS["pages/InventoryPage.tsx#useBulkDeleteDevices"];
    let answer: () => void = () => {};
    removalAnswer = () =>
      new Promise<Response>((resolve) => {
        answer = () => resolve(new HttpResponse(null, { status: 204 }));
      });
    setUp(driver);
    await driver.start();
    await waitFor(() => expect(removals).toBe(1));
    const button = screen.getByRole("button", { name: "Delete Selected" });
    await waitFor(() => expect(button).toBeDisabled());
    // A click on the disabled control opens no confirmation, so no second
    // delete goes out while the first is out.
    fireEvent.click(button);
    expect(screen.queryByRole("dialog", { name: "Delete devices" })).not.toBeInTheDocument();
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Deleted 1 device(s)"));
    expect(removals).toBe(1);
    expect(toastError).not.toHaveBeenCalled();
  });
});

describe("a Reservations row whose action failed can be tried again (issue #1799)", () => {
  it.each([
    ["useReleaseReservation", "a 500"],
    ["useCancelReservation", "a 409"],
    ["useBulkReservationAction", "a 409"],
  ] as const)("%s: after %s the row is unlocked and the action can be sent again", async (hook, _failure) => {
    const driver = PAGE_DRIVERS[`pages/ReservationsPage.tsx#${hook}`];
    removalAnswer = () =>
      removals === 1
        ? hook === "useReleaseReservation"
          ? new HttpResponse("Internal Server Error", { status: 500 })
          : HttpResponse.json({ detail: REFUSAL }, { status: 409 })
        : driver.removal.ok();
    setUp(driver);
    await waitFor(() => expect(reads).toBeGreaterThan(0));
    await driver.start();
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    // The list read the failure started has landed: the row is as it was.
    const box = screen.getByRole("checkbox", { name: "Select reservation res-0001" });
    await waitFor(() => expect(box).toBeEnabled());
    if (hook === "useBulkReservationAction") {
      // A refused row stays selected, so the bulk action is offered again.
      expect(box).toBeChecked();
      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
      const dialog = await screen.findByRole("dialog", { name: "Cancel Reservations" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel 1 reservation" }));
    } else {
      await driver.start();
    }
    await waitFor(() => expect(removals).toBe(2));
  });
});
