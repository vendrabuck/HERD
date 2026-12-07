import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { useState, type ReactNode } from "react";
import { http, HttpResponse } from "msw";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

import { server } from "../mocks/server";

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (m: unknown) => toastSuccess(m),
    error: (...args: unknown[]) => toastError(...args),
  },
}));

import { ApplyJobsPanel } from "@/components/device-config/ApplyJobsPanel";
import { PageCapNotice } from "@/components/ui/PageCapNotice";
import type { ApplyJob } from "@/api/deviceConfigJobs";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";
import { toastText } from "../toastText";
import { useAuthStore } from "@/stores/authStore";
import { AIApplyConfirmModal } from "@/components/reservations/AIApplyConfirmModal";
import { ALREADY_CANCELLED_DETAIL } from "@/api/deviceConfigJobs";

/** The signed-in user every test starts as: the creator `makeJob` names, without an admin role. */
const CREATOR = "abcdef0123456789";

function signIn(id: string, role: string) {
  useAuthStore.setState({
    user: { id, role, username: "someone", email: "someone@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

beforeEach(() => {
  signIn(CREATOR, "user");
});

const DEVICE_ID = "device-1";
const JOBS_URL = `/api/inventory/devices/${DEVICE_ID}/apply-jobs`;

function makeJob(overrides: Partial<ApplyJob> = {}): ApplyJob {
  return {
    id: "job-1",
    device_id: DEVICE_ID,
    version_id: "ver-1",
    scheduled_for: "2030-01-02T03:04:00Z",
    reservation_id: null,
    dry_run: false,
    status: "pending",
    run_id: null,
    error: null,
    created_by: "abcdef0123456789",
    author_name: "alice",
    created_at: "2026-10-01T00:00:00Z",
    fired_at: null,
    ...overrides,
  };
}

function page(items: ApplyJob[]) {
  return { items, total: items.length, skip: 0, limit: 50 };
}

function renderPanel(ui: ReactNode = <ApplyJobsPanel deviceId={DEVICE_ID} />) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

function rowFor(text: string): HTMLElement {
  return screen.getByText(text).closest("tr") as HTMLElement;
}

describe("ApplyJobsPanel (CFG-UI-5)", () => {
  beforeEach(() => {
    toastSuccess.mockClear();
    toastError.mockClear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders nothing when the device has no scheduled applies", async () => {
    let fetched = false;
    server.use(
      http.get(JOBS_URL, () => {
        fetched = true;
        return HttpResponse.json(page([]));
      }),
    );
    const { container } = renderPanel();
    await waitFor(() => expect(fetched).toBe(true));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByText("Scheduled applies")).not.toBeInTheDocument();
  });

  it("shows each job's status, error, author, and run, with Cancel only on pending", async () => {
    server.use(
      http.get(JOBS_URL, () =>
        HttpResponse.json(
          page([
            makeJob({ id: "job-p", status: "pending", author_name: "alice" }),
            makeJob({
              id: "job-f",
              status: "failed",
              author_name: "bob",
              run_id: "run-87654321-ffff",
              error: "execution answered HTTP 409",
            }),
            makeJob({ id: "job-s", status: "success", author_name: "", created_by: "zz99yy88xx" }),
          ]),
        ),
      ),
    );
    renderPanel();

    // The heading shows while the first read is in flight; wait for the rows.
    await screen.findByText("alice");
    expect(screen.getByText("Scheduled applies")).toBeInTheDocument();
    const pending = rowFor("alice");
    expect(within(pending).getByText("pending")).toBeInTheDocument();
    expect(within(pending).getByRole("button", { name: "Cancel" })).toBeInTheDocument();

    const failed = rowFor("bob");
    expect(within(failed).getByText("(execution answered HTTP 409)")).toBeInTheDocument();
    expect(within(failed).getByText("run-8765")).toBeInTheDocument();
    expect(within(failed).queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();

    // No author name falls back to the first 8 characters of the creator id.
    const done = rowFor("zz99yy88");
    expect(within(done).getByText("success")).toBeInTheDocument();
    expect(within(done).queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
  });

  it("cancels a pending job through the API and confirms with a toast", async () => {
    let deleted: string | null = null;
    server.use(
      http.get(JOBS_URL, () => HttpResponse.json(page([makeJob({ id: "job-p" })]))),
      http.delete("/api/inventory/apply-jobs/:id", ({ params }) => {
        deleted = params.id as string;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    expect(deleted).toBe("job-p");
  });

  it("shows the server's sentence when a cancel loses the race (409)", async () => {
    server.use(
      http.get(JOBS_URL, () => HttpResponse.json(page([makeJob()]))),
      http.delete("/api/inventory/apply-jobs/:id", () =>
        HttpResponse.json({ detail: "Job is 'running', not cancellable" }, { status: 409 }),
      ),
    );
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Job is 'running', not cancellable"),
    );
  });

  it("never toasts an object detail; a non-string refusal falls back", async () => {
    // A list entry without a string msg has no readable text (issue #1314).
    server.use(
      http.get(JOBS_URL, () => HttpResponse.json(page([makeJob()]))),
      http.delete("/api/inventory/apply-jobs/:id", () =>
        HttpResponse.json({ detail: [{ type: "uuid_parsing" }] }, { status: 422 }),
      ),
    );
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Cancel failed"));
  });

  it("refreshes the job list every 10 seconds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let gets = 0;
    server.use(
      http.get(JOBS_URL, () => {
        gets += 1;
        return HttpResponse.json(page([makeJob()]));
      }),
    );
    renderPanel();
    await screen.findByText("alice");
    expect(gets).toBe(1);
    await vi.advanceTimersByTimeAsync(10_000);
    await waitFor(() => expect(gets).toBe(2));
  });
});

const NGINX_503 = "This part of HERD is not answering right now. Try again in a moment.";
const SPA_PAGE =
  '<!doctype html><html><head><title>HERD</title></head><body><div id="root"></div></body></html>';
const CAP_LINE = /^Showing \d+ of \d+ scheduled applies, latest scheduled first\.$/;

type Answer = "server" | "nginx" | "html" | "empty" | "jobs";

/** One answer of the jobs route: a failure of one of three kinds, no jobs, or one pending job. */
function answer(kind: Answer) {
  switch (kind) {
    case "server":
      return HttpResponse.json({ detail: "inventory is restarting" }, { status: 500 });
    case "nginx":
      return HttpResponse.json({ detail: NGINX_503 }, { status: 503 });
    case "html":
      return new HttpResponse(SPA_PAGE, { status: 200, headers: { "Content-Type": "text/html" } });
    case "empty":
      return HttpResponse.json(page([]));
    default:
      return HttpResponse.json(page([makeJob({ author_name: "alice" })]));
  }
}

describe("ApplyJobsPanel load states (CFG-UI-5, issue #1590)", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ["server" as const, "inventory is restarting"],
    ["nginx" as const, NGINX_503],
    ["html" as const, "The server's answer could not be read."],
  ])("a %s failure shows the load error under the heading, and Retry loads the rows", async (kind, reason) => {
    let next: Answer = kind;
    server.use(http.get(JOBS_URL, () => answer(next)));
    const user = userEvent.setup();
    renderPanel();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(`Could not load scheduled applies. ${reason}`);
    expect(screen.getByText("Scheduled applies")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();

    next = "jobs";
    await user.click(screen.getByRole("button", { name: "Retry loading scheduled applies" }));
    expect(await screen.findByText("alice")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });

  it("a failed poll keeps the rows under a refresh notice, and the next good poll clears it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let next: Answer = "jobs";
    server.use(http.get(JOBS_URL, () => answer(next)));
    renderPanel();
    await screen.findByText("alice");

    next = "server";
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Could not refresh scheduled applies. inventory is restarting",
    );
    expect(screen.getByText("alice")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    next = "jobs";
    await vi.advanceTimersByTimeAsync(10_000);
    await waitFor(() => expect(screen.queryByRole("status")).not.toBeInTheDocument());
    expect(screen.getByText("alice")).toBeInTheDocument();
  });

  it("no jobs, then a failed poll, shows the heading and the refresh notice; a good empty poll hides the panel", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let next: Answer = "empty";
    let gets = 0;
    server.use(
      http.get(JOBS_URL, () => {
        gets += 1;
        return answer(next);
      }),
    );
    const { container } = renderPanel();
    await waitFor(() => expect(gets).toBe(1));
    await waitFor(() => expect(container).toBeEmptyDOMElement());

    next = "server";
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Could not refresh scheduled applies. inventory is restarting",
    );
    expect(screen.getByText("Scheduled applies")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    next = "empty";
    await vi.advanceTimersByTimeAsync(10_000);
    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });
});

describe("ApplyJobsPanel reads one page and says more exist (CFG-UI-5, issue #1590)", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  const FIFTY = Array.from({ length: 50 }, (_, i) =>
    makeJob({ id: `job-${i}`, author_name: `author-${i}` }),
  );

  it("50 jobs of 73 show the cap line, one page per poll and no page walk", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const asked: URLSearchParams[] = [];
    server.use(
      http.get(JOBS_URL, ({ request }) => {
        asked.push(new URL(request.url).searchParams);
        return HttpResponse.json({ items: FIFTY, total: 73, skip: 0, limit: 50 });
      }),
    );
    renderPanel();

    expect(
      await screen.findByText("Showing 50 of 73 scheduled applies, latest scheduled first."),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(50);
    expect(asked).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(10_000);
    await waitFor(() => expect(asked).toHaveLength(2));
    await vi.advanceTimersByTimeAsync(1_000);
    expect(asked).toHaveLength(2);
    for (const params of asked) {
      expect(params.get("skip")).toBe("0");
      expect(params.get("limit")).toBe("50");
    }
  });

  it.each([
    ["a total of 50", 50],
    ["no total", undefined],
  ])("%s shows no cap line", async (_label, total) => {
    server.use(
      http.get(JOBS_URL, () => HttpResponse.json({ items: FIFTY, total, skip: 0, limit: 50 })),
    );
    renderPanel();
    expect(await screen.findByText("author-49")).toBeInTheDocument();
    expect(screen.queryByText(CAP_LINE)).not.toBeInTheDocument();
  });
});

describe("PageCapNotice (issue #1590)", () => {
  it("names the page, the total, and the order", () => {
    render(<PageCapNotice shown={50} total={73} noun="scheduled applies" order="latest scheduled first" />);
    expect(
      screen.getByText("Showing 50 of 73 scheduled applies, latest scheduled first."),
    ).toBeInTheDocument();
  });

  it.each([
    ["every row shown", 50, 50],
    ["a total that lags", 50, 49],
    ["no total", 50, undefined],
    ["a total that is not a number", 50, "73"],
    ["an infinite total", 50, Infinity],
  ])("renders nothing for %s", (_label, shown, total) => {
    const { container } = render(
      <PageCapNotice shown={shown} total={total} noun="scheduled applies" order="latest scheduled first" />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});

// Issue #1772: a job whose status the color table does not list takes the
// neutral color, including a status named like an inherited object member.
describe("ApplyJobsPanel status color for a status named like an inherited member", () => {
  it("every such status takes the unlisted status's classes", async () => {
    const jobs = [...INHERITED_MEMBER_NAMES, "unlisted_status"].map((name, i) =>
      makeJob({ id: `job-${i}`, status: name as ApplyJob["status"] }),
    );
    server.use(http.get(JOBS_URL, () => HttpResponse.json(page(jobs))));
    renderPanel();
    const cell = async (text: string) => (await screen.findByText(text, { exact: true })).className;
    const expected = await cell("unlisted_status");
    expect(expected).toContain("text-gray-700");
    for (const name of INHERITED_MEMBER_NAMES) expect(await cell(name), name).toBe(expected);
  });
});

// Issue #1812: the panel's Cancel by the state table below, and every outcome
// of the cancel route (CFG-JOB-10, CFG-STATE-4) through the real panel.
//
// | shown status | cancel of this job out | read after it out | Cancel        |
// |--------------|------------------------|-------------------|---------------|
// | pending      | no                     | either            | usable        |
// | pending      | yes                    | either            | held          |
// | any other    | either                 | either            | not shown     |
//
// A cancel of another job never holds this one. A 204 shows the job
// `cancelled` before the mutation settles, so "pending after this page's own
// 204" is not a reachable row, whether the read after it is out, has failed,
// or was out before the cancel committed. After a failure the row acts at
// once and the list is read again at once.
describe("ApplyJobsPanel cancel (CFG-UI-5, issue #1812)", () => {
  const STATUSES = ["pending", "running", "success", "failed", "skipped", "cancelled"] as const;
  const LOST =
    "No usable answer came back, so the scheduled apply may have been cancelled. Check the list before trying again.";
  const UNTIL_DISMISSED = { duration: Infinity };

  let deletes: string[] = [];
  let gets = 0;
  /** The jobs every read answers; a read takes them when it arrives. */
  let stored: ApplyJob[] = [];
  /** Reads after this count are held until `releaseReads`, each answering what it took. */
  let holdReadsAfter = Infinity;
  let readAnswer: "jobs" | "server" = "jobs";
  let releaseReads: () => void = () => {};
  let readsHeld: Promise<void> = Promise.resolve();
  let deleteAnswer: () => Response | Promise<Response> = () => new HttpResponse(null, { status: 204 });

  function holdReads() {
    holdReadsAfter = gets;
    readsHeld = new Promise<void>((resolve) => {
      releaseReads = resolve;
    });
  }

  /** A DELETE answer that waits for `answer()` to be called. */
  function gatedDelete(response: () => Response) {
    let answer: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      answer = resolve;
    });
    deleteAnswer = async () => {
      await gate;
      return response();
    };
    return () => answer();
  }

  function useHandlers() {
    server.use(
      http.get(JOBS_URL, async () => {
        gets += 1;
        const taken = stored.map((j) => ({ ...j }));
        const answer = readAnswer;
        if (gets > holdReadsAfter) await readsHeld;
        if (answer === "server") return HttpResponse.json({ detail: "inventory is restarting" }, { status: 500 });
        return HttpResponse.json(page(taken));
      }),
      http.delete("/api/inventory/apply-jobs/:id", ({ params }) => {
        deletes.push(params.id as string);
        return deleteAnswer();
      }),
    );
  }

  function newClient() {
    return createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  }

  /** The panel under a client the test keeps, with a toggle that leaves it and opens it again. */
  function Toggle({ client }: { client: QueryClient }) {
    const [open, setOpen] = useState(true);
    return (
      <QueryClientProvider client={client}>
        <button type="button" onClick={() => setOpen((o) => !o)}>
          toggle panel
        </button>
        {open && <ApplyJobsPanel deviceId={DEVICE_ID} />}
      </QueryClientProvider>
    );
  }

  function cancelIn(author: string): HTMLElement | null {
    const cell = screen.queryByText(author);
    return cell ? within(cell.closest("tr") as HTMLElement).queryByRole("button", { name: "Cancel" }) : null;
  }

  function statusIn(author: string): string {
    return (screen.getByText(author).closest("tr") as HTMLElement).querySelectorAll("td")[1].textContent ?? "";
  }

  beforeEach(() => {
    toastSuccess.mockClear();
    toastError.mockClear();
    deletes = [];
    gets = 0;
    stored = [makeJob({ id: "job-a", author_name: "alice" })];
    holdReadsAfter = Infinity;
    readAnswer = "jobs";
    deleteAnswer = () => new HttpResponse(null, { status: 204 });
    useHandlers();
  });

  afterEach(() => {
    releaseReads();
    vi.useRealTimers();
  });

  it.each(STATUSES)("a job shown %s offers Cancel only when pending, usable while no cancel of it is out", async (status) => {
    stored = [makeJob({ id: "job-a", author_name: "alice", status })];
    renderPanel();
    await screen.findByText("alice");
    const cancel = cancelIn("alice");
    if (status === "pending") {
      expect(cancel).not.toBeNull();
      expect(cancel).not.toHaveAttribute("aria-disabled");
      expect(cancel).not.toBeDisabled();
    } else {
      expect(cancel).toBeNull();
    }
  });

  it("a second click while the first cancel is out sends nothing, and the 204 shows no failure", async () => {
    const answer = gatedDelete(() => new HttpResponse(null, { status: 204 }));
    renderPanel();
    await screen.findByText("alice");
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(deletes).toEqual(["job-a"]));
    const held = cancelIn("alice")!;
    await waitFor(() => expect(held).toHaveAttribute("aria-disabled", "true"));
    expect(held).not.toBeDisabled();
    fireEvent.click(held);
    fireEvent.click(held);
    stored = [makeJob({ id: "job-a", author_name: "alice", status: "cancelled" })];
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    await waitFor(() => expect(cancelIn("alice")).toBeNull());
    expect(statusIn("alice")).toBe("cancelled");
    expect(deletes).toEqual(["job-a"]);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a double click, its second click before the panel has drawn the first as out, sends one cancel", async () => {
    renderPanel();
    await screen.findByText("alice");
    const cancel = cancelIn("alice")!;
    stored = [makeJob({ id: "job-a", author_name: "alice", status: "cancelled" })];
    // Both clicks in one task: the query cache tells its subscribers of the
    // pending cancel in a later task, so the second click meets the control
    // as it was drawn before the first; the click itself must see the cancel.
    fireEvent.click(cancel);
    fireEvent.click(cancel);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    await waitFor(() => expect(cancelIn("alice")).toBeNull());
    expect(deletes).toEqual(["job-a"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a cancel out for one job holds only that job's Cancel", async () => {
    stored = [makeJob({ id: "job-a", author_name: "alice" }), makeJob({ id: "job-b", author_name: "bob" })];
    const answer = gatedDelete(() => new HttpResponse(null, { status: 204 }));
    renderPanel();
    await screen.findByText("alice");
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(cancelIn("alice")).toHaveAttribute("aria-disabled", "true"));
    const other = cancelIn("bob")!;
    expect(other).not.toHaveAttribute("aria-disabled");
    fireEvent.click(other);
    await waitFor(() => expect(deletes).toEqual(["job-a", "job-b"]));
    expect(cancelIn("alice")).toHaveAttribute("aria-disabled", "true");
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledTimes(2));
    expect(toastError).not.toHaveBeenCalled();
  });

  it.each([
    ["is still out", "jobs" as const, false],
    ["fails", "server" as const, true],
  ])(
    "after a 204, while the read after it %s, the row shows cancelled and offers no Cancel, so no repeat can be sent",
    async (_label, answer, settle) => {
      // The job cancelled is the second of two, so a write that reaches only the first row fails here.
      stored = [makeJob({ id: "job-a", author_name: "alice" }), makeJob({ id: "job-b", author_name: "bob" })];
      renderPanel();
      await screen.findByText("bob");
      holdReads();
      readAnswer = answer;
      fireEvent.click(cancelIn("bob")!);
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
      await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
      if (settle) {
        releaseReads();
        await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Could not refresh scheduled applies."));
      }
      expect(statusIn("bob")).toBe("cancelled");
      expect(cancelIn("bob")).toBeNull();
      expect(statusIn("alice")).toBe("pending");
      expect(cancelIn("alice")).not.toBeNull();
      expect(deletes).toEqual(["job-b"]);
      expect(toastError).not.toHaveBeenCalled();
    },
  );

  it("a 204 records the page as read, so the refresh notice clears before any poll answers and shows again when the read after it fails", async () => {
    const client = newClient();
    render(<Toggle client={client} />);
    await screen.findByText("alice");
    readAnswer = "server";
    await act(() => client.refetchQueries({ queryKey: ["devices", DEVICE_ID, "apply-jobs"] }));
    expect(await screen.findByRole("status")).toHaveTextContent("Could not refresh scheduled applies.");
    holdReads();
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    // The read the cancel started is out and no poll has answered: the notice is gone.
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(statusIn("alice")).toBe("cancelled");
    releaseReads();
    expect(await screen.findByRole("status")).toHaveTextContent("Could not refresh scheduled applies.");
    expect(statusIn("alice")).toBe("cancelled");
  });

  it("a cancel that committed behind a lost answer, clicked again before the read lands, reads as done", async () => {
    // The route as it behaves: the first DELETE commits and its answer is lost,
    // the second finds the job cancelled.
    deleteAnswer = () => {
      if (deletes.length > 1) return HttpResponse.json({ detail: ALREADY_CANCELLED_DETAIL }, { status: 409 });
      stored = [makeJob({ id: "job-a", author_name: "alice", status: "cancelled" })];
      return HttpResponse.error();
    };
    renderPanel();
    await screen.findByText("alice");
    holdReads();
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastText(toastError.mock.calls[0][0])).toBe(LOST);
    // The read the lost answer started is still out: the row still reads pending and acts.
    await waitFor(() => expect(cancelIn("alice")).not.toHaveAttribute("aria-disabled"));
    expect(statusIn("alice")).toBe("pending");
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    expect(deletes).toEqual(["job-a", "job-a"]);
    expect(statusIn("alice")).toBe("cancelled");
    expect(cancelIn("alice")).toBeNull();
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it("a first cancel answered 409 because the job is already cancelled (another tab) reads as done", async () => {
    deleteAnswer = () => HttpResponse.json({ detail: ALREADY_CANCELLED_DETAIL }, { status: 409 });
    stored = [makeJob({ id: "job-a", author_name: "alice" }), makeJob({ id: "job-b", author_name: "bob" })];
    renderPanel();
    await screen.findByText("bob");
    holdReads();
    fireEvent.click(cancelIn("bob")!);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    expect(statusIn("bob")).toBe("cancelled");
    expect(cancelIn("bob")).toBeNull();
    expect(statusIn("alice")).toBe("pending");
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a 204 shows the job cancelled in every cached copy that holds it: its own read and every device list page, and no other", async () => {
    const client = newClient();
    const other = makeJob({ id: "job-z", author_name: "zed" });
    client.setQueryData(["apply-jobs", "job-b"], makeJob({ id: "job-b", author_name: "bob" }));
    client.setQueryData(["apply-jobs", "job-z"], other);
    client.setQueryData([...["devices", DEVICE_ID, "apply-jobs"], 50, 50], page([other, makeJob({ id: "job-b", author_name: "bob" })]));
    client.setQueryData(["devices", "device-2", "apply-jobs", 0, 50], page([other]));
    client.setQueryData(["devices", DEVICE_ID], { id: DEVICE_ID, items: [makeJob({ id: "job-b" })] });
    stored = [makeJob({ id: "job-a", author_name: "alice" }), makeJob({ id: "job-b", author_name: "bob" })];
    render(<Toggle client={client} />);
    await screen.findByText("bob");
    holdReads();
    fireEvent.click(cancelIn("bob")!);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    const statuses = (key: unknown[]) =>
      (client.getQueryData(key) as { items: ApplyJob[] }).items.map((j) => `${j.id}:${j.status}`);
    expect((client.getQueryData(["apply-jobs", "job-b"]) as ApplyJob).status).toBe("cancelled");
    expect(client.getQueryData(["apply-jobs", "job-z"])).toBe(other);
    expect(statuses(["devices", DEVICE_ID, "apply-jobs", 0, 50])).toEqual(["job-a:pending", "job-b:cancelled"]);
    expect(statuses(["devices", DEVICE_ID, "apply-jobs", 50, 50])).toEqual(["job-z:pending", "job-b:cancelled"]);
    expect(statuses(["devices", "device-2", "apply-jobs", 0, 50])).toEqual(["job-z:pending"]);
    // A device read that is not a job list is not written.
    expect((client.getQueryData(["devices", DEVICE_ID]) as { items: ApplyJob[] }).items[0].status).toBe("pending");
  });

  it("a cancel sent from the dry-run review holds the panel's Cancel for that job, and only that job", async () => {
    stored = [makeJob({ id: "job-a", author_name: "alice" }), makeJob({ id: "job-b", author_name: "bob", dry_run: true })];
    server.use(http.get("/api/inventory/apply-jobs/job-b", () => HttpResponse.json(makeJob({ id: "job-b", dry_run: true }))));
    const answer = gatedDelete(() => new HttpResponse(null, { status: 204 }));
    const client = newClient();
    render(
      <QueryClientProvider client={client}>
        <ApplyJobsPanel deviceId={DEVICE_ID} />
        <AIApplyConfirmModal
          pendingApply={{ job_id: "job-b", version_id: "ver-1", device_id: DEVICE_ID, dry_run: true, scheduled_for: "2030-01-02T03:04:00Z" }}
          planText="plan"
          onClose={() => {}}
        />
      </QueryClientProvider>,
    );
    await screen.findByText("bob");
    const review = screen.getByRole("button", { name: "Cancel dry-run", hidden: true });
    await waitFor(() => expect(review).toBeEnabled());
    fireEvent.click(review);
    await waitFor(() => expect(deletes).toEqual(["job-b"]));
    await waitFor(() => expect(cancelIn("bob")).toHaveAttribute("aria-disabled", "true"));
    expect(cancelIn("alice")).not.toHaveAttribute("aria-disabled");
    fireEvent.click(cancelIn("bob")!);
    stored = [makeJob({ id: "job-a", author_name: "alice" }), makeJob({ id: "job-b", author_name: "bob", status: "cancelled" })];
    answer();
    await waitFor(() => expect(cancelIn("bob")).toBeNull());
    expect(statusIn("bob")).toBe("cancelled");
    expect(deletes).toEqual(["job-b"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  // Who may cancel, by the route's rule (CFG-JOB-10): the job's creator, or an
  // admin or superadmin, with no device grant and no visibility check.
  it.each([
    ["user", "own", true],
    ["user", "another user's", false],
    ["admin", "own", true],
    ["admin", "another user's", true],
    ["superadmin", "own", true],
    ["superadmin", "another user's", true],
    ["Admin (another case)", "another user's", false],
  ])("a %s sees Cancel on a pending job that is %s: %s", async (role, whose, shown) => {
    signIn(whose === "own" ? CREATOR : "someone-else", role === "Admin (another case)" ? "Admin" : role);
    renderPanel();
    await screen.findByText("alice");
    expect(cancelIn("alice") !== null).toBe(shown);
  });

  it("with no signed-in user, no Cancel is offered", async () => {
    useAuthStore.setState({ user: null } as never);
    renderPanel();
    await screen.findByText("alice");
    expect(cancelIn("alice")).toBeNull();
  });

  it("a read that was out when the cancel committed cannot land over the cancelled status, also when the panel was left meanwhile", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const client = newClient();
    render(<Toggle client={client} />);
    await screen.findByText("alice");
    const answer = gatedDelete(() => new HttpResponse(null, { status: 204 }));
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(deletes).toEqual(["job-a"]));
    // The 10-second poll goes out before the cancel commits and takes `pending`.
    holdReads();
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    // The panel is left while both are out, then the cancel answers 204.
    fireEvent.click(screen.getByRole("button", { name: "toggle panel" }));
    stored = [makeJob({ id: "job-a", author_name: "alice", status: "cancelled" })];
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled"));
    // The stale poll answers `pending`; the panel is opened again while its own read is out.
    releaseReads();
    await act(() => vi.advanceTimersByTimeAsync(0));
    holdReads();
    fireEvent.click(screen.getByRole("button", { name: "toggle panel" }));
    await screen.findByText("alice");
    expect(statusIn("alice")).toBe("cancelled");
    expect(cancelIn("alice")).toBeNull();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a panel left and opened again while its cancel is out still holds that job's Cancel", async () => {
    const client = newClient();
    render(<Toggle client={client} />);
    await screen.findByText("alice");
    const answer = gatedDelete(() => new HttpResponse(null, { status: 204 }));
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(deletes).toEqual(["job-a"]));
    fireEvent.click(screen.getByRole("button", { name: "toggle panel" }));
    fireEvent.click(screen.getByRole("button", { name: "toggle panel" }));
    await screen.findByText("alice");
    const held = cancelIn("alice")!;
    expect(held).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(held);
    stored = [makeJob({ id: "job-a", author_name: "alice", status: "cancelled" })];
    answer();
    await waitFor(() => expect(cancelIn("alice")).toBeNull());
    expect(deletes).toEqual(["job-a"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  // A 409 for a job already cancelled reads as done (the tests above); every
  // other refusal shows the server's text.
  const REFUSALS: [string, number, string][] = [
    ...STATUSES.filter((s) => s !== "pending" && s !== "cancelled").map(
      (s) => [`a 409 for a job that is ${s}`, 409, `Job is '${s}', not cancellable`] as [string, number, string],
    ),
    ["a 403", 403, "Not authorized to cancel this job"],
    ["a 404", 404, "Apply job not found"],
  ];

  it.each(REFUSALS)(
    "%s shows the server's detail, reads the list again at once, and the row acts again",
    async (_label, status, detail) => {
      deleteAnswer = () => HttpResponse.json({ detail }, { status });
      renderPanel();
      await screen.findByText("alice");
      holdReads();
      fireEvent.click(cancelIn("alice")!);
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(detail));
      // The read the failure started is out and unanswered: the text did not wait for it.
      await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
      expect(toastError).toHaveBeenCalledTimes(1);
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(cancelIn("alice")).not.toHaveAttribute("aria-disabled");
    },
  );

  it.each([
    ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["a gateway 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["no answer", () => HttpResponse.error()],
  ])("%s says the cancel may have happened, until dismissed, and reads the list again at once", async (_label, response) => {
    deleteAnswer = response;
    renderPanel();
    await screen.findByText("alice");
    holdReads();
    fireEvent.click(cancelIn("alice")!);
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(toastText(message)).toBe(LOST);
    expect(options).toEqual(UNTIL_DISMISSED);
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    expect(toastSuccess).not.toHaveBeenCalled();
    // The cancel is no longer out: the row acts on what the read shows.
    expect(cancelIn("alice")).not.toHaveAttribute("aria-disabled");
  });
});
