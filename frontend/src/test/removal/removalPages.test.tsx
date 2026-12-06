import { http, HttpResponse } from "msw";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
// page's fallback, a gateway 503 is a refusal or a lost answer by the row's
// rule, a 500, a gateway 504, and a network error say the removal may have
// happened in a toast that stays until dismissed, and in each case the
// message is shown while the read the removal starts is still held, which
// proves the message does not wait for that read; a removal the server takes
// shows no error and reads the list again too.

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
    name: "a gateway 503",
    answer: () => new HttpResponse("Service Unavailable", { status: 503 }),
    expect: (row, driver) => (row.rule === "4xx-or-503" ? refusal(driver, false) : lost(row, driver)),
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
      return HttpResponse.json(driver.read.answer() as never);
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

const MOVED = REMOVAL_ROUTES.filter((row) => row.status === "moved" && row.caller !== "hooks/useForkVersionPreview.ts");

// Rows not driven here, each pinned elsewhere: the reservation detail modal
// shows its cancel and release outcome through the same hooks the
// Reservations page rows drive below (the hook's onError shows it, the modal
// adds nothing), and the fork version restore is driven through its one
// caller in useForkVersionPreview.test.tsx.
const NOT_DRIVEN_HERE = new Set([
  "components/reservations/ReservationDetailModal.tsx#useCancelReservation",
  "components/reservations/ReservationDetailModal.tsx#useReleaseReservation",
]);

describe("the removal route table drives the page tests (issue #1782)", () => {
  it("every moved row with a page has a page driver, and every driver has a row", () => {
    const rowKeys = MOVED.map(routeKey).filter((key) => !NOT_DRIVEN_HERE.has(key));
    expect(Object.keys(PAGE_DRIVERS).sort()).toEqual([...rowKeys].sort());
  });
});

describe.each(MOVED.filter((row) => PAGE_DRIVERS[routeKey(row)]).map((row) => [routeKey(row), row] as const))(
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
      if (driver.bulk) await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith(driver.bulk!.done));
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
