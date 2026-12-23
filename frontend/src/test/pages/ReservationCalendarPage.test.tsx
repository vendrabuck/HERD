import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { afterEach, describe, it, expect, vi } from "vitest";

// Counts the lane layouts the page asks for (issue #1903: once per row per
// answer and range, not on every render); the real function does the work.
const laneCalls = vi.hoisted(() => ({ count: 0 }));
vi.mock("@/lib/calendarLanes", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/calendarLanes")>();
  return {
    ...actual,
    assignLanes: (...args: Parameters<typeof actual.assignLanes>) => {
      laneCalls.count += 1;
      return actual.assignLanes(...args);
    },
  };
});

import { server } from "../mocks/server";
import { useAuthStore } from "@/stores/authStore";
import { CALENDAR_NAMES_WAIT_MS, ReservationCalendarPage } from "@/pages/ReservationCalendarPage";
import { getDayRange, getWeekRange } from "@/utils/dateUtils";
import type { Reservation, ReservationStatus } from "@/types/reservation.types";

function renderPage() {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrap = (node: ReactNode) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>
  );
  return { ...render(wrap(<ReservationCalendarPage />)), client };
}

function devicesOk() {
  return http.get("/api/inventory/devices", () =>
    HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
  );
}

describe("ReservationCalendarPage", () => {
  it("shows a could-not-load state on a 503, never the empty-range message (issue #1000)", async () => {
    const detail =
      "Could not verify device visibility; reservations were not returned. Retry the request.";
    server.use(
      devicesOk(),
      http.get("/api/reservations/calendar", () =>
        HttpResponse.json({ detail }, { status: 503 }),
      ),
    );
    renderPage();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(`Could not load the calendar. ${detail}`);
    expect(screen.queryByText("No reservations in this range")).not.toBeInTheDocument();

    // Issue #1320: Retry refetches, and a good empty answer is the empty state.
    server.use(http.get("/api/reservations/calendar", () => HttpResponse.json([])));
    fireEvent.click(screen.getByRole("button", { name: "Retry loading the calendar" }));
    expect(await screen.findByText("No reservations in this range")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("falls back to a generic reason when the error has no detail", async () => {
    server.use(
      devicesOk(),
      http.get("/api/reservations/calendar", () => HttpResponse.error()),
    );
    renderPage();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Could not load the calendar. The server did not answer.",
    );
  });

  it("still shows the empty-range message when the answer is an empty list", async () => {
    server.use(
      devicesOk(),
      http.get("/api/reservations/calendar", () => HttpResponse.json([])),
    );
    renderPage();
    expect(await screen.findByText("No reservations in this range")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("the day button switches the header to today's long date and asks for one day (issue #1148)", async () => {
    const ranges: Array<{ start: string | null; end: string | null }> = [];
    server.use(
      devicesOk(),
      http.get("/api/reservations/calendar", ({ request }) => {
        const params = new URL(request.url).searchParams;
        ranges.push({ start: params.get("range_start"), end: params.get("range_end") });
        return HttpResponse.json([]);
      }),
    );
    renderPage();
    await screen.findByText("No reservations in this range");

    const { start, end } = getDayRange(new Date());
    const dayLabel = start.toLocaleDateString(undefined, {
      weekday: "long",
      year: "numeric",
      month: "long",
      day: "numeric",
    });
    // The default view is the week, whose header is a range, not this label.
    expect(screen.queryByText(dayLabel)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "day" }));

    expect(await screen.findByText(dayLabel)).toBeInTheDocument();
    await waitFor(() =>
      expect(ranges).toContainEqual({ start: start.toISOString(), end: end.toISOString() }),
    );
  });

  describe("blocks that overlap in time take sub-lanes (issue #1903)", () => {
    const HOUR = 3_600_000;
    const DAY = 24 * HOUR;

    /** A reservation in the current week (the default view), `fromH` to `toH` hours after its first day. */
    function booking(
      id: string,
      fromH: number,
      toH: number,
      opts: { status?: ReservationStatus; devices?: string[]; owner?: string } = {},
    ): Reservation {
      const { start } = getWeekRange(new Date());
      const base = start.getTime() + DAY;
      return {
        id,
        user_id: `user-${id}`,
        owner_name: opts.owner ?? `owner-${id}`,
        device_ids: opts.devices ?? ["dev-1"],
        topology_id: null,
        topology_type: "PHYSICAL",
        purpose: `purpose of ${id}`,
        start_time: new Date(base + fromH * HOUR).toISOString(),
        end_time: new Date(base + toH * HOUR).toISOString(),
        status: opts.status ?? "ACTIVE",
        created_at: new Date(base).toISOString(),
      };
    }

    function serve(reservations: Reservation[]) {
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [
              { id: "dev-1", name: "alpha" },
              { id: "dev-2", name: "bravo" },
            ],
            total: 2,
            skip: 0,
            limit: 500,
          }),
        ),
        http.get("/api/reservations/calendar", () => HttpResponse.json(reservations)),
      );
    }

    async function block(owner: string): Promise<HTMLElement> {
      return screen.findByRole("button", { name: owner });
    }

    /** The time track a block is drawn in (its row's right-hand cell). */
    function track(button: HTMLElement): HTMLElement {
      return button.parentElement as HTMLElement;
    }

    it("two equal ranges: two buttons at the same horizontal place in different lanes, each opening its own reservation", async () => {
      serve([
        booking("a", 0, 1, { status: "CANCELLED", owner: "first" }),
        booking("b", 0, 1, { status: "ACTIVE", owner: "second" }),
      ]);
      renderPage();
      const a = await block("first");
      const b = screen.getByRole("button", { name: "second" });

      expect(a.style.left).toBe(b.style.left);
      expect(a.style.width).toBe(b.style.width);
      expect(a.style.top).toBe("4px");
      expect(b.style.top).toBe("44px");
      expect(a.style.height).toBe("36px");
      expect(b.style.height).toBe("36px");
      // The row grows to hold both lanes; the device label cell stretches with it.
      expect(track(a)).toBe(track(b));
      expect(track(a).style.minHeight).toBe("84px");
      expect(track(a).parentElement?.firstElementChild).toHaveTextContent("alpha");
      // In a multi-lane row the class-based vertical geometry is replaced, not stacked.
      expect(a.className).not.toContain("top-1");
      expect(a.className).not.toContain("h-[calc(100%-8px)]");

      for (const [button, id] of [
        [a, "a"],
        [b, "b"],
      ] as const) {
        fireEvent.click(button);
        const dialog = await screen.findByRole("dialog", { name: "Reservation" });
        expect(within(dialog).getByText(`purpose of ${id}`)).toBeInTheDocument();
        fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
        await waitFor(() =>
          expect(screen.queryByRole("dialog", { name: "Reservation" })).not.toBeInTheDocument(),
        );
      }
    });

    it("a partial overlap takes two lanes and keeps each block's own horizontal place", async () => {
      serve([booking("a", 0, 4, { owner: "early" }), booking("b", 2, 6, { owner: "late" })]);
      renderPage();
      const a = await block("early");
      const b = screen.getByRole("button", { name: "late" });
      expect(a.style.top).toBe("4px");
      expect(b.style.top).toBe("44px");
      expect(a.style.left).not.toBe(b.style.left);
      expect(track(a).style.minHeight).toBe("84px");
    });

    it("three blocks over one instant take three lanes and the row grows to hold them", async () => {
      serve([
        booking("a", 0, 4, { owner: "one" }),
        booking("b", 1, 3, { owner: "two" }),
        booking("c", 2, 5, { owner: "three" }),
      ]);
      renderPage();
      const tops = await Promise.all(["one", "two", "three"].map(async (o) => (await block(o)).style.top));
      expect(tops).toEqual(["4px", "44px", "84px"]);
      expect(track(screen.getByRole("button", { name: "one" })).style.minHeight).toBe("124px");
    });

    it("rows with no overlap are drawn exactly as before: 40 px track, class-based position, the same left and width", async () => {
      serve([
        booking("a", 0, 1, { owner: "solo-one" }),
        booking("b", 1, 2, { owner: "solo-two" }),
        booking("c", 0, 1, { owner: "other-row", devices: ["dev-2"] }),
      ]);
      renderPage();
      const one = await block("solo-one");
      const two = screen.getByRole("button", { name: "solo-two" });
      const other = screen.getByRole("button", { name: "other-row" });
      // The values main drew for an hour one day into a week: 1/7 and 1/168 of the track.
      expect(one.getAttribute("style")).toBe("left: 14.2857%; width: 0.595238%;");
      expect(two.getAttribute("style")).toBe("left: 14.881%; width: 0.595238%;");
      expect(other.getAttribute("style")).toBe("left: 14.2857%; width: 0.595238%;");
      for (const button of [one, two, other]) {
        expect(button.className).toContain("absolute top-1 h-[calc(100%-8px)] rounded");
        expect(track(button).getAttribute("style")).toBe("min-height: 40px;");
      }
    });

    it("a reservation on two devices takes a lane in each row by that row's overlaps alone", async () => {
      serve([
        booking("a", 0, 4, { owner: "both", devices: ["dev-1", "dev-2"] }),
        booking("b", 1, 3, { owner: "only-alpha", devices: ["dev-1"] }),
      ]);
      renderPage();
      const [inAlpha, inBravo] = await screen.findAllByRole("button", { name: "both" });
      expect(inAlpha.style.top).toBe("4px");
      expect(track(inAlpha).style.minHeight).toBe("84px");
      expect(inBravo.style.top).toBe("");
      expect(track(inBravo).style.minHeight).toBe("40px");
    });

    it("every status goes through the same lanes, cancelled and finished ones included", async () => {
      const statuses: ReservationStatus[] = [
        "ACTIVE",
        "PENDING",
        "PENDING_PROVISION",
        "COMPLETED",
        "CANCELLED",
        "FAILED",
      ];
      serve(statuses.map((status, i) => booking(`s${i}`, 0, 2, { status, owner: status })));
      renderPage();
      await block("ACTIVE");
      const tops = statuses.map((s) => screen.getByRole("button", { name: s }).style.top);
      expect(tops).toEqual(["4px", "44px", "84px", "124px", "164px", "204px"]);
      expect(track(screen.getByRole("button", { name: "FAILED" })).style.minHeight).toBe("244px");
    });

    it("the blocks of a row stay in time order in the document (tab order), whatever their lanes", async () => {
      serve([
        booking("a", 0, 4, { owner: "first" }),
        booking("b", 1, 2, { owner: "second" }),
        booking("c", 5, 6, { owner: "third" }),
      ]);
      renderPage();
      const first = await block("first");
      const row = within(track(first));
      expect(row.getAllByRole("button").map((b) => b.textContent)).toEqual(["first", "second", "third"]);
      expect(row.getAllByRole("button").map((b) => b.style.top)).toEqual(["4px", "44px", "4px"]);
    });

    it("lanes are laid out once per row for an answer, not again when the page re-renders", async () => {
      serve([
        booking("a", 0, 2, { owner: "one" }),
        booking("b", 1, 3, { owner: "two" }),
        booking("c", 0, 1, { owner: "three", devices: ["dev-2"] }),
      ]);
      laneCalls.count = 0;
      renderPage();
      const one = await block("one");
      await waitFor(() => expect(screen.getByText("bravo")).toBeInTheDocument());
      expect(laneCalls.count).toBe(2);

      // Opening and closing the detail modal re-renders the page twice.
      fireEvent.click(one);
      const dialog = await screen.findByRole("dialog", { name: "Reservation" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
      await waitFor(() =>
        expect(screen.queryByRole("dialog", { name: "Reservation" })).not.toBeInTheDocument(),
      );
      expect(laneCalls.count).toBe(2);

      // A new range is a new layout.
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
      await waitFor(() => expect(laneCalls.count).toBe(4));
    });

    it("a block's inset is on its label, so the button draws no wider than its width", async () => {
      serve([booking("a", 0, 1, { owner: "narrow" })]);
      renderPage();
      const button = await block("narrow");
      // Padding on the button would floor its drawn width at the padding (#1903).
      expect(button.className.split(/\s+/).filter((c) => /^p[xlrs]?-/.test(c))).toEqual([]);
      expect(button.className).toContain("overflow-hidden");
      const label = button.firstElementChild as HTMLElement;
      expect(label.tagName).toBe("SPAN");
      expect(label.className).toBe("block truncate px-1");
      expect(button).toHaveTextContent("narrow");
      expect(button).toHaveAttribute("title", "narrow: purpose of a");
    });

    it("a block in the last 0.25% of the week is drawn inside the track, and the lanes judge it where it is drawn (issue #1919)", async () => {
      // Minutes before the end of the current week (the default view), so the
      // test holds in a week with a daylight-saving change too.
      const { end } = getWeekRange(new Date());
      const MIN = 60_000;
      const at = (minutesBeforeEnd: number) => new Date(end.getTime() - minutesBeforeEnd * MIN).toISOString();
      const tail = { ...booking("t", 0, 1, { owner: "tail" }), start_time: at(10), end_time: at(9) };
      // Ends 40 minutes before the end: clear of the tail's start, but inside
      // the minimum width (about 50 minutes of a week) the tail is drawn at.
      const before = { ...booking("b", 0, 1, { owner: "before" }), start_time: at(160), end_time: at(40) };
      serve([before, tail]);
      renderPage();
      const t = await block("tail");
      const b = screen.getByRole("button", { name: "before" });
      expect(t.style.left).toBe("99.5%");
      expect(t.style.width).toBe("0.5%");
      // Drawn ending at the right edge, the tail covers the end of "before": two lanes.
      expect(b.style.top).toBe("4px");
      expect(t.style.top).toBe("44px");
      expect(track(t).style.minHeight).toBe("84px");
      expect(parseFloat(b.style.left) + parseFloat(b.style.width)).toBeGreaterThan(99.5);
    });
  });

  describe("the rows are drawn once, in their final order (issue #2137, RES-CAL-6)", () => {
    const HOUR = 3_600_000;
    // Ids sort the other way round from names: by id the row of "zulu" comes
    // first, by name the row of "alpha" does.
    const ZULU = "0aaa0000-0000-4000-8000-000000000001";
    const ALPHA = "0bbb0000-0000-4000-8000-000000000002";
    const HIDDEN = "0ccc0000-0000-4000-8000-000000000003";

    afterEach(() => {
      vi.useRealTimers();
    });

    function booking(id: string, deviceId: string): Reservation {
      const { start } = getWeekRange(new Date());
      const base = start.getTime() + 24 * HOUR;
      return {
        id,
        user_id: `user-${id}`,
        owner_name: `owner-${id}`,
        device_ids: [deviceId],
        topology_id: null,
        topology_type: "PHYSICAL",
        purpose: `purpose of ${id}`,
        start_time: new Date(base).toISOString(),
        end_time: new Date(base + HOUR).toISOString(),
        status: "ACTIVE",
        created_at: new Date(base).toISOString(),
      };
    }

    const BOOKINGS = [booking("z", ZULU), booking("a", ALPHA)];
    const NAMED = [
      { id: ZULU, name: "zulu" },
      { id: ALPHA, name: "alpha" },
    ];

    /** A response the test answers when it chooses: `release()` lets every waiting request through. */
    function gate() {
      let release: () => void = () => undefined;
      const opened = new Promise<void>((resolve) => {
        release = resolve;
      });
      return { opened, release: () => release() };
    }

    function devicesPage(items: Array<{ id: string; name: string }>) {
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 });
    }

    /** The device labels of the drawn rows, top to bottom ([] while no timeline is drawn). */
    function rowLabels(): string[] {
      const timeline = document.querySelector(".min-w-\\[800px\\]");
      if (!timeline) return [];
      return Array.from(timeline.children)
        .slice(1)
        .map((row) => row.firstElementChild?.textContent ?? "");
    }

    /**
     * Every distinct row order the document has shown, in order, read after
     * each DOM change, so an order that lasted a single render is caught too.
     */
    function recordRowOrders(): { orders: string[][]; stop: () => void } {
      const orders: string[][] = [];
      const note = () => {
        const labels = rowLabels();
        if (labels.length === 0) return;
        const last = orders[orders.length - 1];
        if (!last || last.join("|") !== labels.join("|")) orders.push(labels);
      };
      const observer = new MutationObserver(note);
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
      return { orders, stop: () => observer.disconnect() };
    }

    /** Resolves once the page holds the calendar's answer: it lays out one row per device. */
    async function calendarAnswered(rows: number) {
      await waitFor(() => expect(laneCalls.count).toBe(rows));
    }

    it("draws nothing but the loading line until the device list answers, then the rows once, in name order", async () => {
      const devices = gate();
      server.use(
        http.get("/api/inventory/devices", async () => {
          await devices.opened;
          return devicesPage(NAMED);
        }),
        http.get("/api/reservations/calendar", () => HttpResponse.json(BOOKINGS)),
      );
      laneCalls.count = 0;
      const record = recordRowOrders();
      try {
        renderPage();
        await calendarAnswered(2);
        expect(screen.getByText("Loading calendar...")).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: "owner-z" })).not.toBeInTheDocument();
        expect(rowLabels()).toEqual([]);

        devices.release();
        await screen.findByRole("button", { name: "owner-z" });
        expect(rowLabels()).toEqual(["alpha", "zulu"]);
        expect(screen.queryByText("Loading calendar...")).not.toBeInTheDocument();
        expect(record.orders).toEqual([["alpha", "zulu"]]);
      } finally {
        record.stop();
        devices.release();
      }
    });

    /** The batch read: answers the ids in `names`, after `held` opens when given; 503 for "fail". */
    function batchRead(
      names: Record<string, string> | "fail",
      bodies: string[][] = [],
      held?: Promise<void>,
    ) {
      return http.post("/api/inventory/devices/batch", async ({ request }) => {
        const { device_ids } = (await request.json()) as { device_ids: string[] };
        bodies.push([...device_ids].sort());
        if (held) await held;
        if (names === "fail") return HttpResponse.json({ detail: "down" }, { status: 503 });
        return HttpResponse.json({
          items: device_ids
            .filter((id) => id in names)
            .map((id) => ({ id, name: names[id], template_name: "t" })),
        });
      });
    }

    it("when the device list fails, the batch read names every row, and the rows are drawn once in name order", async () => {
      const bodies: string[][] = [];
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({ detail: "Forbidden" }, { status: 403 }),
        ),
        batchRead({ [ZULU]: "zulu", [ALPHA]: "alpha" }, bodies),
        http.get("/api/reservations/calendar", () => HttpResponse.json(BOOKINGS)),
      );
      const record = recordRowOrders();
      try {
        renderPage();
        await screen.findByRole("button", { name: "owner-z" });
        expect(rowLabels()).toEqual(["alpha", "zulu"]);
        expect(record.orders).toEqual([["alpha", "zulu"]]);
        expect(bodies).toEqual([[ZULU, ALPHA].sort()]);
      } finally {
        record.stop();
      }
    });

    it("fails open: when both reads fail, the rows are drawn with words, never an id, in id order", async () => {
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({ detail: "Forbidden" }, { status: 403 }),
        ),
        batchRead("fail"),
        http.get("/api/reservations/calendar", () => HttpResponse.json(BOOKINGS)),
      );
      renderPage();
      await screen.findByRole("button", { name: "owner-z" });
      expect(rowLabels()).toEqual(["Unknown device", "Unknown device"]);
      // Same words, so the rows keep the ids' order: zulu's row first.
      expect(within(screen.getByRole("button", { name: "owner-z" }).closest(".flex.border-b") as HTMLElement).getByText("Unknown device")).toBeInTheDocument();
      expect(document.body.textContent).not.toContain(ZULU.slice(0, 8));
      expect(document.body.textContent).not.toContain(ALPHA.slice(0, 8));
      expect(screen.queryByText("Loading calendar...")).not.toBeInTheDocument();
    });

    it("draws the rows with Loading name when the names have not settled within the bound", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const devices = gate();
      server.use(
        http.get("/api/inventory/devices", async () => {
          await devices.opened;
          return devicesPage(NAMED);
        }),
        http.get("/api/reservations/calendar", () => HttpResponse.json(BOOKINGS)),
      );
      laneCalls.count = 0;
      try {
        renderPage();
        await calendarAnswered(2);
        act(() => {
          vi.advanceTimersByTime(CALENDAR_NAMES_WAIT_MS / 2);
        });
        expect(screen.getByText("Loading calendar...")).toBeInTheDocument();
        expect(rowLabels()).toEqual([]);

        act(() => {
          vi.advanceTimersByTime(CALENDAR_NAMES_WAIT_MS / 2);
        });
        await screen.findByRole("button", { name: "owner-z" });
        expect(rowLabels()).toEqual(["Loading name", "Loading name"]);
        expect(document.body.textContent).not.toContain(ZULU.slice(0, 8));

        // A list that answers after the bound still names the rows (and so
        // sorts them by name); waiting longer would hold the bookings back.
        devices.release();
        await waitFor(() => expect(rowLabels()).toEqual(["alpha", "zulu"]));
      } finally {
        devices.release();
      }
    });

    it("never blanks a drawn timeline while either list refetches, a failed device list included", async () => {
      let devicesFail = true;
      let held: ReturnType<typeof gate> | null = null;
      server.use(
        http.get("/api/inventory/devices", async () => {
          if (held) await held.opened;
          if (devicesFail) return HttpResponse.json({ detail: "down" }, { status: 503 });
          return devicesPage(NAMED);
        }),
        batchRead("fail"),
        http.get("/api/reservations/calendar", async () => {
          if (held) await held.opened;
          return HttpResponse.json(BOOKINGS);
        }),
      );
      const { client } = renderPage();
      await screen.findByRole("button", { name: "owner-z" });
      expect(rowLabels()).toEqual(["Unknown device", "Unknown device"]);

      // Both lists refetch and are held in flight: the failed device query is
      // back to pending meanwhile (TanStack Query drops its error on a fetch
      // without data), the calendar keeps its answer.
      held = gate();
      devicesFail = false;
      const refetch = client.invalidateQueries();
      try {
        await waitFor(() => expect(client.isFetching()).toBeGreaterThanOrEqual(2));
        // The rows stay; while the names are read again they say so.
        await waitFor(() => expect(rowLabels()).toEqual(["Loading name", "Loading name"]));
        expect(screen.queryByText("Loading calendar...")).not.toBeInTheDocument();
      } finally {
        held.release();
      }
      await refetch;
      await waitFor(() => expect(rowLabels()).toEqual(["alpha", "zulu"]));
      expect(screen.queryByText("Loading calendar...")).not.toBeInTheDocument();
    });

    it("a device the listing does not hold is named through the batch read, and the rows wait for it", async () => {
      const bodies: string[][] = [];
      const batch = gate();
      server.use(
        // For a regular user the listing holds DUTs only: their own instance
        // device is not in it, though they may read it.
        http.get("/api/inventory/devices", () => devicesPage([{ id: ALPHA, name: "alpha" }])),
        batchRead({ [HIDDEN]: "aardvark-vm-1" }, bodies, batch.opened),
        http.get("/api/reservations/calendar", () =>
          HttpResponse.json([booking("a", ALPHA), booking("h", HIDDEN)]),
        ),
      );
      laneCalls.count = 0;
      const record = recordRowOrders();
      try {
        renderPage();
        await calendarAnswered(2);
        await waitFor(() => expect(bodies).toEqual([[HIDDEN]]));
        expect(screen.getByText("Loading calendar...")).toBeInTheDocument();
        expect(rowLabels()).toEqual([]);

        batch.release();
        await screen.findByRole("button", { name: "owner-h" });
        expect(rowLabels()).toEqual(["aardvark-vm-1", "alpha"]);
        expect(screen.getByText("aardvark-vm-1")).toHaveAttribute("title", "aardvark-vm-1");
        // Drawn once: never first with the device unnamed and then moved.
        expect(record.orders).toEqual([["aardvark-vm-1", "alpha"]]);
        expect(bodies).toEqual([[HIDDEN]]);
      } finally {
        record.stop();
        batch.release();
      }
    });

    it.each([
      ["user", "Hidden device"],
      ["admin", "Unknown device"],
    ])(
      "a %s's row for a device the batch read answered without reads %s, after the named rows",
      async (role, words) => {
        useAuthStore.setState({
          user: { id: "me", role, username: "u", email: "u@example.com" },
          accessToken: "t",
          isAuthenticated: true,
        } as never);
        server.use(
          http.get("/api/inventory/devices", () => devicesPage([{ id: ALPHA, name: "alpha" }])),
          batchRead({}),
          http.get("/api/reservations/calendar", () =>
            HttpResponse.json([booking("a", ALPHA), booking("h", HIDDEN)]),
          ),
        );
        renderPage();
        await screen.findByRole("button", { name: "owner-h" });
        expect(rowLabels()).toEqual(["alpha", words]);
        expect(screen.getByText(words)).toHaveAttribute("title", words);
        expect(document.body.textContent).not.toContain(HIDDEN.slice(0, 8));
      },
    );

    it("a deleted device's row is named, and sorted, by the name its latest booking kept (issue #2150)", async () => {
      const older = { ...booking("h", HIDDEN), created_at: "2026-01-01T00:00:00Z" };
      const later = { ...booking("i", HIDDEN), created_at: "2026-02-01T00:00:00Z" };
      server.use(
        http.get("/api/inventory/devices", () => devicesPage([{ id: ALPHA, name: "alpha" }])),
        batchRead({}),
        http.get("/api/reservations/calendar", () =>
          HttpResponse.json([
            { ...later, device_names: { [HIDDEN]: "aardvark-vm" } },
            { ...older, device_names: { [HIDDEN]: "zebra-vm" } },
            { ...booking("a", ALPHA), device_names: { [ALPHA]: "alpha-before-rename" } },
          ]),
        ),
      );
      renderPage();
      await screen.findByRole("button", { name: "owner-h" });
      expect(rowLabels()).toEqual(["aardvark-vm", "alpha"]);
    });

    it("a new window waits for its own rows' names, so its rows are drawn once too", async () => {
      const bodies: string[][] = [];
      const batch = gate();
      const WEEK = 7 * 24 * HOUR;
      const nextWeek: Reservation = (() => {
        const r = booking("n", HIDDEN);
        return {
          ...r,
          start_time: new Date(Date.parse(r.start_time) + WEEK).toISOString(),
          end_time: new Date(Date.parse(r.end_time) + WEEK).toISOString(),
        };
      })();
      const { start } = getWeekRange(new Date());
      server.use(
        http.get("/api/inventory/devices", () => devicesPage(NAMED)),
        batchRead({ [HIDDEN]: "aardvark-vm-1" }, bodies, batch.opened),
        http.get("/api/reservations/calendar", ({ request }) => {
          const from = new URL(request.url).searchParams.get("range_start");
          return HttpResponse.json(from === start.toISOString() ? BOOKINGS : [nextWeek, booking("a", ALPHA)]);
        }),
      );
      const record = recordRowOrders();
      try {
        renderPage();
        await screen.findByRole("button", { name: "owner-z" });
        expect(rowLabels()).toEqual(["alpha", "zulu"]);

        fireEvent.click(screen.getByRole("button", { name: "Next" }));
        await waitFor(() => expect(bodies).toEqual([[HIDDEN]]));
        expect(screen.getByText("Loading calendar...")).toBeInTheDocument();
        expect(rowLabels()).toEqual([]);

        batch.release();
        await screen.findByRole("button", { name: "owner-n" });
        expect(rowLabels()).toEqual(["aardvark-vm-1", "alpha"]);
        expect(record.orders).toEqual([["alpha", "zulu"], ["aardvark-vm-1", "alpha"]]);
      } finally {
        record.stop();
        batch.release();
      }
    });

    it("an empty range says so at once: only rows wait for the names", async () => {
      const devices = gate();
      server.use(
        http.get("/api/inventory/devices", async () => {
          await devices.opened;
          return devicesPage(NAMED);
        }),
        http.get("/api/reservations/calendar", () => HttpResponse.json([])),
      );
      try {
        renderPage();
        expect(await screen.findByText("No reservations in this range")).toBeInTheDocument();
        expect(screen.queryByText("Loading calendar...")).not.toBeInTheDocument();
      } finally {
        devices.release();
      }
    });
  });
});
