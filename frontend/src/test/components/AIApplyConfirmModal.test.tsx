import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { useState } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess },
}));

import { server } from "../mocks/server";
import { AIApplyConfirmModal } from "@/components/reservations/AIApplyConfirmModal";
import type { ApplyJob } from "@/api/deviceConfigJobs";
import { toastText } from "../toastText";
import { ALREADY_CANCELLED_DETAIL } from "@/api/deviceConfigJobs";

const PENDING = {
  job_id: "job-1",
  version_id: "ver-1",
  device_id: "dev-1",
  dry_run: true,
  scheduled_for: "2026-05-26T12:00:00Z",
};

function renderModal(planText = "I drafted vlan 200 and scheduled a dry-run.") {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onClose = vi.fn();
  const utils = render(
    <QueryClientProvider client={client}>
      <AIApplyConfirmModal pendingApply={PENDING} planText={planText} onClose={onClose} />
    </QueryClientProvider>,
  );
  return { ...utils, onClose };
}

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
});

describe("AIApplyConfirmModal", () => {
  it("renders the plan text", () => {
    renderModal("test plan body");
    expect(screen.getByText("test plan body")).toBeInTheDocument();
  });

  it("shows the transcript with simulated badges once the dry-run succeeds", async () => {
    server.use(
      http.get("/api/inventory/apply-jobs/job-1", () =>
        HttpResponse.json({
          id: "job-1",
          device_id: "dev-1",
          version_id: "ver-1",
          scheduled_for: PENDING.scheduled_for,
          reservation_id: null,
          dry_run: true,
          status: "success",
          run_id: "run-1",
          error: null,
          created_by: "u",
          author_name: "ai",
          created_at: "2026-05-26T12:00:00Z",
          fired_at: "2026-05-26T12:00:05Z",
        }),
      ),
      http.get("/api/execution/runs/run-1/commands", () =>
        HttpResponse.json([
          {
            id: "c1",
            run_id: "run-1",
            seq: 1,
            command: "vlan 200",
            response: "(simulated)",
            duration_ms: 3,
            exit_status: "simulated",
            created_at: "2026-05-26T12:00:05Z",
          },
        ]),
      ),
    );

    renderModal();
    await waitFor(() => expect(screen.getByText("Dry-run succeeded.")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByText("vlan 200")).toBeInTheDocument());
    expect(screen.getByText("simulated")).toBeInTheDocument();
  });

  it("disables Confirm until the dry-run succeeds", async () => {
    server.use(
      http.get("/api/inventory/apply-jobs/job-1", () =>
        HttpResponse.json({
          id: "job-1",
          device_id: "dev-1",
          version_id: "ver-1",
          scheduled_for: PENDING.scheduled_for,
          reservation_id: null,
          dry_run: true,
          status: "pending",
          run_id: null,
          error: null,
          created_by: "u",
          author_name: "ai",
          created_at: "2026-05-26T12:00:00Z",
          fired_at: null,
        }),
      ),
    );

    renderModal();
    await waitFor(() => expect(screen.getByText(/Waiting for dry-run/i)).toBeInTheDocument());
    expect(screen.getByRole("button", { name: /Confirm and apply/i })).toBeDisabled();
  });

  it("Confirm POSTs to the confirm endpoint and closes", async () => {
    server.use(
      http.get("/api/inventory/apply-jobs/job-1", () =>
        HttpResponse.json({
          id: "job-1",
          device_id: "dev-1",
          version_id: "ver-1",
          scheduled_for: PENDING.scheduled_for,
          reservation_id: null,
          dry_run: true,
          status: "success",
          run_id: "run-1",
          error: null,
          created_by: "u",
          author_name: "ai",
          created_at: "2026-05-26T12:00:00Z",
          fired_at: "2026-05-26T12:00:05Z",
        }),
      ),
      http.get("/api/execution/runs/run-1/commands", () => HttpResponse.json([])),
      http.post("/api/inventory/apply-jobs/job-1/confirm", () =>
        HttpResponse.json(
          {
            id: "job-2",
            device_id: "dev-1",
            version_id: "ver-1",
            scheduled_for: PENDING.scheduled_for,
            reservation_id: null,
            dry_run: false,
            status: "pending",
            run_id: null,
            error: null,
            created_by: "confirmer",
            author_name: "confirmer",
            created_at: "2026-05-26T12:00:10Z",
            fired_at: null,
          },
          { status: 201 },
        ),
      ),
    );

    const { onClose } = renderModal();
    await waitFor(() => expect(screen.getByText("Dry-run succeeded.")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole("button", { name: /Confirm and apply/i })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: /Confirm and apply/i }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalled());
    expect(onClose).toHaveBeenCalled();
  });

  it("Cancel button cancels the dry-run job and closes", async () => {
    server.use(
      http.get("/api/inventory/apply-jobs/job-1", () =>
        HttpResponse.json({
          id: "job-1",
          device_id: "dev-1",
          version_id: "ver-1",
          scheduled_for: PENDING.scheduled_for,
          reservation_id: null,
          dry_run: true,
          status: "pending",
          run_id: null,
          error: null,
          created_by: "u",
          author_name: "ai",
          created_at: "2026-05-26T12:00:00Z",
          fired_at: null,
        }),
      ),
      http.delete("/api/inventory/apply-jobs/job-1", () => new HttpResponse(null, { status: 204 })),
    );

    const { onClose } = renderModal();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Cancel dry-run/i })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: /Cancel dry-run/i }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalled());
    expect(onClose).toHaveBeenCalled();
  });

  it("Confirm endpoint 409 (failed dry-run) surfaces detail as toast", async () => {
    server.use(
      http.get("/api/inventory/apply-jobs/job-1", () =>
        HttpResponse.json({
          id: "job-1",
          device_id: "dev-1",
          version_id: "ver-1",
          scheduled_for: PENDING.scheduled_for,
          reservation_id: null,
          dry_run: true,
          status: "success",
          run_id: "run-1",
          error: null,
          created_by: "u",
          author_name: "ai",
          created_at: "2026-05-26T12:00:00Z",
          fired_at: "2026-05-26T12:00:05Z",
        }),
      ),
      http.get("/api/execution/runs/run-1/commands", () => HttpResponse.json([])),
      http.post("/api/inventory/apply-jobs/job-1/confirm", () =>
        HttpResponse.json({ detail: "Source job is not a dry-run" }, { status: 409 }),
      ),
    );

    renderModal();
    await waitFor(() => expect(screen.getByText("Dry-run succeeded.")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole("button", { name: /Confirm and apply/i })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: /Confirm and apply/i }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toMatch(/not a dry-run/i);
  });
});

// Issue #1812: Cancel dry-run by the state table below, and every outcome of
// the cancel route (CFG-JOB-10, CFG-STATE-4) through the real review.
//
// | job status                        | cancel of the job out | Cancel dry-run          |
// |-----------------------------------|-----------------------|-------------------------|
// | pending, or not read yet          | no                    | enabled                 |
// | pending, or not read yet          | yes                   | disabled, Cancelling... |
// | running, success, failed,         | either                | disabled                |
// | skipped, cancelled, any other     |                       |                         |
//
// A 204 shows the job `cancelled` before the mutation settles, so the review
// never shows it pending after its own 204, whether the read after it is out
// or has failed. After a failure the review stays open and reads the job again
// at once.
describe("AIApplyConfirmModal cancel (CFG-UI-6, issue #1812)", () => {
  const JOB_URL = "/api/inventory/apply-jobs/job-1";
  const LOST =
    "No usable answer came back, so the dry-run may have been cancelled. Check its status here before trying again.";

  function job(status: string): ApplyJob {
    return {
      id: "job-1",
      device_id: "dev-1",
      version_id: "ver-1",
      scheduled_for: PENDING.scheduled_for,
      reservation_id: null,
      dry_run: true,
      status,
      run_id: run,
      error: null,
      created_by: "u",
      author_name: "ai",
      created_at: "2026-05-26T12:00:00Z",
      fired_at: null,
    };
  }

  let deletes = 0;
  let gets = 0;
  let stored = "pending";
  let run: string | null = null;
  let readAnswer: "job" | "server" = "job";
  let holdReadsAfter = Infinity;
  let releaseReads: () => void = () => {};
  let readsHeld: Promise<void> = Promise.resolve();
  let deleteAnswer: () => Response | Promise<Response> = () => new HttpResponse(null, { status: 204 });

  function holdReads() {
    holdReadsAfter = gets;
    readsHeld = new Promise<void>((resolve) => {
      releaseReads = resolve;
    });
  }

  beforeEach(() => {
    deletes = 0;
    gets = 0;
    stored = "pending";
    run = null;
    readAnswer = "job";
    holdReadsAfter = Infinity;
    deleteAnswer = () => new HttpResponse(null, { status: 204 });
    server.use(
      http.get(JOB_URL, async () => {
        gets += 1;
        const taken = stored;
        const answer = readAnswer;
        if (gets > holdReadsAfter) await readsHeld;
        if (answer === "server") return HttpResponse.json({ detail: "inventory is restarting" }, { status: 500 });
        return HttpResponse.json(job(taken));
      }),
      http.delete(JOB_URL, () => {
        deletes += 1;
        return deleteAnswer();
      }),
    );
  });

  afterEach(() => {
    releaseReads();
  });

  const cancelButton = () => screen.getByRole("button", { name: /^(Cancel dry-run|Cancelling\.\.\.)$/ });

  it.each([
    ["pending", true],
    ["running", false],
    ["success", false],
    ["failed", false],
    ["skipped", false],
    ["cancelled", false],
    ["a status this review does not know", false],
  ])("a job that reads %s: Cancel dry-run enabled is %s", async (status, enabled) => {
    stored = status;
    renderModal();
    await waitFor(() => expect(gets).toBe(1));
    await waitFor(() => expect(screen.queryByText("Loading...")).not.toBeInTheDocument());
    if (enabled) expect(cancelButton()).toBeEnabled();
    else expect(cancelButton()).toBeDisabled();
    expect(cancelButton()).not.toHaveAttribute("aria-disabled");
  });

  it.each([
    ["is out", "Loading..."],
    ["failed", "Its status is not known."],
  ])("while no read of the job has answered with it (the first %s), Cancel dry-run is enabled and Confirm is not", async (label, shown) => {
    holdReads();
    if (label === "failed") readAnswer = "server";
    renderModal();
    await waitFor(() => expect(gets).toBe(1));
    if (label === "failed") releaseReads();
    expect(await screen.findByText(shown)).toBeInTheDocument();
    expect(cancelButton()).toBeEnabled();
    expect(screen.getByRole("button", { name: "Confirm and apply" })).toBeDisabled();
    expect(screen.queryByText(/Waiting for dry-run|No run yet/)).not.toBeInTheDocument();
  });

  it("a job that cannot be read says so through every poll, without a blink, until a poll reads it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      readAnswer = "server";
      renderModal();
      const strip = await screen.findByRole("alert");
      expect(strip).toHaveTextContent("Could not load the dry-run job. inventory is restarting");
      const said: (string | null)[] = [];
      const watch = new MutationObserver(() => said.push(document.querySelector("[role=alert]")?.textContent ?? null));
      watch.observe(document.body, { childList: true, subtree: true, characterData: true });
      const before = gets;
      await act(async () => void (await vi.advanceTimersByTimeAsync(7_000)));
      expect(gets).toBeGreaterThanOrEqual(before + 3);
      watch.disconnect();
      expect(said).toEqual([]);
      expect(screen.getByRole("alert")).toBe(strip);

      readAnswer = "job";
      await act(async () => void (await vi.advanceTimersByTimeAsync(2_100)));
      expect(await screen.findByText("Waiting for dry-run to complete...")).toBeInTheDocument();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a job that could not be read has no known status while the next poll is out, never Loading...", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      readAnswer = "server";
      renderModal();
      await screen.findByText("Its status is not known.");
      holdReads();
      const before = gets;
      await act(async () => void (await vi.advanceTimersByTimeAsync(2_100)));
      await waitFor(() => expect(gets).toBe(before + 1));
      expect(screen.getByText("Its status is not known.")).toBeInTheDocument();
      expect(screen.queryByText("Loading...")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a poll that fails after a good one keeps the status read and says it is not new", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderModal();
      await screen.findByText("Waiting for dry-run to complete...");
      readAnswer = "server";
      await act(async () => void (await vi.advanceTimersByTimeAsync(2_100)));
      expect(await screen.findByRole("status")).toHaveTextContent(
        "Could not refresh the dry-run job. inventory is restarting",
      );
      expect(screen.getByText("Waiting for dry-run to complete...")).toBeInTheDocument();
      expect(cancelButton()).toBeEnabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("another job's review starts as loading, never with the failure of the job before it", async () => {
    let answerSecond: () => void = () => {};
    server.use(
      http.get("/api/inventory/apply-jobs/job-2", () => new Promise<Response>((resolve) => {
        answerSecond = () => resolve(HttpResponse.json(job("pending")) as Response);
      })),
    );
    readAnswer = "server";
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const review = (id: string) => (
      <QueryClientProvider client={client}>
        <AIApplyConfirmModal pendingApply={{ ...PENDING, job_id: id }} planText="plan" onClose={() => {}} />
      </QueryClientProvider>
    );
    const { rerender } = render(review("job-1"));
    await screen.findByRole("alert");
    rerender(review("job-2"));
    expect(await screen.findByText("Loading...")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await act(async () => answerSecond());
    expect(await screen.findByText("Waiting for dry-run to complete...")).toBeInTheDocument();
  });

  // What the read of the run's commands came to, what the review says, and whether
  // Confirm and apply can be pressed.
  const COMMANDS_URL = "/api/execution/runs/run-1/commands";
  const COMMAND = { id: "c1", run_id: "run-1", seq: 1, command: "interface Gig0/3", response: "", exit_status: "simulated" };
  const NOT_READ = "Could not load the captured commands.";
  const UNREAD_TITLE = "Available once the captured commands have been read";
  const cases: [string, () => Response | Promise<Response>, string, boolean][] = [
    ["out", () => new Promise<Response>(() => {}), "Loading transcript...", false],
    ["lost", () => HttpResponse.error(), NOT_READ, false],
    ["failed", () => HttpResponse.json({ detail: "execution is restarting" }, { status: 503 }), NOT_READ, false],
    ["answered in the wrong shape", () => HttpResponse.json({ commands: [] }), NOT_READ, false],
    ["answered with none recorded", () => HttpResponse.json([]), "No commands recorded.", true],
    ["answered with commands", () => HttpResponse.json([COMMAND]), "interface Gig0/3", true],
  ];
  it.each(cases)("with the read of the commands %s, Confirm waits unless they were read", async (_how, commands, said, enabled) => {
    let asked = 0;
    server.use(
      http.get(JOB_URL, () => HttpResponse.json({ ...job("success"), run_id: "run-1" })),
      http.get(COMMANDS_URL, () => {
        asked += 1;
        return commands();
      }),
    );
    renderModal();
    await waitFor(() => expect(asked).toBe(1));
    await waitFor(() => expect(document.body).toHaveTextContent(said));
    for (const other of ["Loading transcript...", NOT_READ, "No commands recorded.", "interface Gig0/3"]) {
      if (other !== said) expect(document.body).not.toHaveTextContent(other);
    }
    const confirm = screen.getByRole("button", { name: "Confirm and apply" });
    if (enabled) expect(confirm).toBeEnabled();
    else expect(confirm).toBeDisabled();
    expect(confirm).toHaveAttribute("title", enabled ? "Schedule a real apply with the same config" : UNREAD_TITLE);
  });

  it("Confirm waits through a Retry of the commands, can be pressed once it answers, and stays so when a later refresh fails", async () => {
    let commands: () => Response | Promise<Response> = () => HttpResponse.json({ detail: "restarting" }, { status: 503 });
    server.use(
      http.get(JOB_URL, () => HttpResponse.json({ ...job("success"), run_id: "run-1" })),
      http.get(COMMANDS_URL, () => commands()),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AIApplyConfirmModal pendingApply={PENDING} planText="plan" onClose={() => {}} />
      </QueryClientProvider>,
    );
    const retry = await screen.findByRole("button", { name: "Retry loading the captured commands" });
    const confirm = screen.getByRole("button", { name: "Confirm and apply" });
    let answer = () => {};
    commands = () => new Promise((resolve) => (answer = () => resolve(HttpResponse.json([COMMAND]) as Response)));
    fireEvent.click(retry);
    await waitFor(() => expect(retry).toHaveTextContent("Retrying..."));
    expect(confirm).toBeDisabled();
    await act(async () => answer());
    expect(await screen.findByText("interface Gig0/3")).toBeInTheDocument();
    expect(confirm).toBeEnabled();
    // A refresh takes nothing back while it is out, nor when it fails.
    commands = () =>
      new Promise((resolve) => (answer = () => resolve(HttpResponse.json({ detail: "restarting" }, { status: 503 }) as Response)));
    answer = () => {};
    const commandsKey = ["execution", "runs", "run-1", "commands"];
    act(() => void client.refetchQueries({ queryKey: commandsKey }));
    await waitFor(() => expect(client.isFetching({ queryKey: commandsKey })).toBe(1));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(confirm).toBeEnabled();
    await act(async () => answer());
    expect(await screen.findByText(/Could not refresh the captured commands\./)).toBeInTheDocument();
    expect(screen.getByText("interface Gig0/3")).toBeInTheDocument();
    expect(confirm).toBeEnabled();
  });

  it.each([
    ["late", "in its place"],
    ["late", "after it closed"],
    ["in time", "in its place"],
  ])("the commands of the job before, answered %s, do not enable the review of another job opened %s", async (when, how) => {
    let late = () => {};
    server.use(
      http.get("/api/inventory/apply-jobs/:id", ({ params }) =>
        HttpResponse.json({ ...job("success"), id: params.id, run_id: params.id === "job-1" ? "run-1" : "run-2" }),
      ),
      http.get(COMMANDS_URL, () => new Promise<Response>((resolve) => (late = () => resolve(HttpResponse.json([COMMAND]) as Response)))),
      http.get("/api/execution/runs/run-2/commands", () => new Promise<Response>(() => {})),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const review = (jobId: string) => (
      <QueryClientProvider client={client}>
        <AIApplyConfirmModal pendingApply={{ ...PENDING, job_id: jobId }} planText="plan" onClose={() => {}} />
      </QueryClientProvider>
    );
    const isOut = (run: string) => client.isFetching({ queryKey: ["execution", "runs", run, "commands"] });
    const first = render(review("job-1"));
    await waitFor(() => expect(isOut("run-1")).toBe(1));
    if (when === "in time") {
      await act(async () => late());
      expect(await screen.findByText("interface Gig0/3")).toBeInTheDocument();
    }
    if (how === "in its place") first.rerender(review("job-2"));
    else {
      first.unmount();
      render(review("job-2"));
    }
    await waitFor(() => expect(isOut("run-2")).toBe(1));
    if (when === "late") await act(async () => late());
    await waitFor(() => expect(client.getQueryData(["execution", "runs", "run-1", "commands"])).toEqual([COMMAND]));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.getByRole("button", { name: "Confirm and apply" })).toBeDisabled();
    expect(document.body).not.toHaveTextContent("interface Gig0/3");
  });

  it("a dry-run that succeeded and names no run has no commands to read, so Confirm stays disabled", async () => {
    stored = "success";
    renderModal();
    await screen.findByText("Dry-run succeeded.");
    expect(screen.getByRole("button", { name: "Confirm and apply" })).toBeDisabled();
  });

  it("a double click, its second click before the review has drawn the first as out, sends one cancel", async () => {
    const { onClose } = renderModal();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    const button = cancelButton();
    // Both clicks in one task: the held state is drawn a task later.
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(deletes).toBe(1);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("while the cancel is out, Cancel dry-run is held (aria-disabled, never disabled, focus kept) and reads Cancelling..., also in a review closed and opened again", async () => {
    let answer: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      answer = resolve;
    });
    deleteAnswer = async () => {
      await gate;
      return new HttpResponse(null, { status: 204 });
    };
    const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    function Toggle() {
      const [open, setOpen] = useState(true);
      return (
        <QueryClientProvider client={client}>
          <button type="button" onClick={() => setOpen((o) => !o)}>
            toggle review
          </button>
          {open && <AIApplyConfirmModal pendingApply={PENDING} planText="plan" onClose={() => {}} />}
        </QueryClientProvider>
      );
    }
    render(<Toggle />);
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    const button = cancelButton();
    expect(button).not.toHaveAttribute("aria-disabled");
    button.focus();
    fireEvent.click(button);
    await waitFor(() => expect(deletes).toBe(1));
    await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "true"));
    expect(button).not.toBeDisabled();
    expect(button).toHaveTextContent("Cancelling...");
    // jsdom moves focus off a control that can no longer take it at its next
    // rendering tick (1000/60 ms); a held control keeps it past several ticks.
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(document.activeElement).toBe(button);
    fireEvent.click(button);
    fireEvent.click(screen.getByRole("button", { name: "toggle review", hidden: true }));
    fireEvent.click(screen.getByRole("button", { name: "toggle review", hidden: true }));
    await waitFor(() => expect(gets).toBeGreaterThan(0));
    expect(cancelButton()).toHaveAttribute("aria-disabled", "true");
    expect(cancelButton()).toHaveTextContent("Cancelling...");
    fireEvent.click(cancelButton());
    stored = "cancelled";
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Dry-run cancelled."));
    expect(deletes).toBe(1);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a cancel that committed behind a lost answer, clicked again before the read lands, reads as done", async () => {
    deleteAnswer = () => {
      if (deletes > 1) return HttpResponse.json({ detail: ALREADY_CANCELLED_DETAIL }, { status: 409 });
      stored = "cancelled";
      return HttpResponse.error();
    };
    const { onClose } = renderModal();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    holdReads();
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastText(toastError.mock.calls[0][0])).toBe(LOST);
    // The read the lost answer started is still out: the review still shows the job waiting.
    await waitFor(() => expect(cancelButton()).not.toHaveAttribute("aria-disabled"));
    expect(screen.getByText("Waiting for dry-run to complete...")).toBeInTheDocument();
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Dry-run cancelled."));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(deletes).toBe(2);
    expect(screen.getByText("Dry-run cancelled.")).toBeInTheDocument();
    expect(cancelButton()).toBeDisabled();
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it("a first cancel answered 409 because the job is already cancelled (another tab) reads as done", async () => {
    deleteAnswer = () => HttpResponse.json({ detail: ALREADY_CANCELLED_DETAIL }, { status: 409 });
    const { onClose } = renderModal();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    holdReads();
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Dry-run cancelled."));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Dry-run cancelled.")).toBeInTheDocument();
    expect(cancelButton()).toBeDisabled();
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    expect(toastError).not.toHaveBeenCalled();
  });

  it("while the cancel is out, Confirm stays disabled even when the job reads success", async () => {
    let answer: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      answer = resolve;
    });
    deleteAnswer = async () => {
      await gate;
      return HttpResponse.json({ detail: "Job is 'success', not cancellable" }, { status: 409 });
    };
    server.use(http.get("/api/execution/runs/run-1/commands", () => HttpResponse.json([])));
    const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AIApplyConfirmModal pendingApply={PENDING} planText="plan" onClose={() => {}} />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    fireEvent.click(cancelButton());
    await waitFor(() => expect(deletes).toBe(1));
    // The dry run fired and succeeded while the cancel was out.
    stored = "success";
    run = "run-1";
    await client.invalidateQueries({ queryKey: ["apply-jobs", "job-1"] });
    await screen.findByText("Dry-run succeeded.");
    await screen.findByText(/No commands recorded\./);
    expect(screen.getByRole("button", { name: "Confirm and apply" })).toBeDisabled();
    answer();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Job is 'success', not cancellable"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Confirm and apply" })).toBeEnabled());
  });

  it.each([
    ["is still out", "job" as const, false],
    ["fails", "server" as const, true],
  ])("after a 204, while the read after it %s, the job shows cancelled and Cancel dry-run stays disabled", async (_label, answer, settle) => {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AIApplyConfirmModal pendingApply={PENDING} planText="plan" onClose={() => {}} />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    holdReads();
    readAnswer = answer;
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Dry-run cancelled."));
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    if (settle) {
      releaseReads();
      await waitFor(() => expect(client.getQueryState(["apply-jobs", "job-1"])?.status).toBe("error"));
    }
    expect(screen.getByText("Dry-run cancelled.")).toBeInTheDocument();
    expect(cancelButton()).toBeDisabled();
    fireEvent.click(cancelButton());
    expect(deletes).toBe(1);
    expect(toastError).not.toHaveBeenCalled();
  });

  const REFUSALS: [string, number, string][] = [
    // A 409 for a job already cancelled reads as done (the tests above).
    ...["running", "success", "failed", "skipped"].map(
      (s) => [`a 409 for a job that is ${s}`, 409, `Job is '${s}', not cancellable`] as [string, number, string],
    ),
    ["a 403", 403, "Not authorized to cancel this job"],
    ["a 404", 404, "Apply job not found"],
  ];

  it.each(REFUSALS)("%s shows the server's detail, keeps the review open, and reads the job again at once", async (_label, status, detail) => {
    deleteAnswer = () => HttpResponse.json({ detail }, { status });
    const { onClose } = renderModal();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    holdReads();
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(detail));
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("a refusal with no text of its own shows the fallback", async () => {
    deleteAnswer = () => new HttpResponse(null, { status: 409 });
    renderModal();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Failed to cancel dry-run"));
  });

  it.each([
    ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["a gateway 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["no answer", () => HttpResponse.error()],
  ])("%s says the cancel may have happened, until dismissed, keeps the review open, and reads the job again at once", async (_label, response) => {
    deleteAnswer = response;
    const { onClose } = renderModal();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    holdReads();
    fireEvent.click(cancelButton());
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(toastText(message)).toBe(LOST);
    expect(options).toEqual({ duration: Infinity });
    await waitFor(() => expect(gets).toBeGreaterThan(holdReadsAfter));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    // The cancel is no longer out: the review acts on the job it shows.
    expect(cancelButton()).toBeEnabled();
    expect(cancelButton()).not.toHaveAttribute("aria-disabled");
  });
});
