import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, afterEach, beforeAll, beforeEach } from "vitest";

beforeAll(() => {
  // jsdom does not implement these; emulate the open-state toggle so
  // ARIA queries can see content inside the dialog.
  HTMLDialogElement.prototype.showModal = function () {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close = function () {
    this.removeAttribute("open");
  };
});

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess },
}));

import { server } from "../mocks/server";
import { AIDialog } from "@/components/topology-editor/AIDialog";
import { defaultWindowInputs } from "@/lib/localDateTimeInput";
import type { AIStatusResponse } from "@/types/ai.types";

function renderDialog(onProposal = vi.fn(), onClose = vi.fn(), status?: AIStatusResponse) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  if (status) client.setQueryData(["ai", "status"], status);
  const wrap = (children: ReactNode) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    onProposal,
    onClose,
    ...render(
      wrap(<AIDialog open={true} onClose={onClose} onProposal={onProposal} />),
    ),
  };
}

const BREAK_ANYWHERE = { className: "[overflow-wrap:anywhere]" };

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
  // A status from before issue #1948 by default: no window bounds, so the dialog
  // judges only the order of the times and leaves the bounds to the service.
  server.use(http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })));
});

describe("AIDialog", () => {
  it("renders the dialog title and prompt textarea", () => {
    renderDialog();
    expect(screen.getByText("Generate topology with AI")).toBeInTheDocument();
    expect(screen.getByLabelText("Prompt")).toBeInTheDocument();
  });

  it("disables Generate when the prompt is empty", () => {
    renderDialog();
    const btn = screen.getByRole("button", { name: "Generate" });
    expect(btn).toBeDisabled();
  });

  it("toasts when the prompt is whitespace-only after clicking Generate", () => {
    renderDialog();
    // Force the button enabled via a non-empty value then strip with whitespace.
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "  " },
    });
    // Still disabled because trim is empty.
    expect(screen.getByRole("button", { name: "Generate" })).toBeDisabled();
  });

  it("calls onProposal with the response on success", async () => {
    const proposal = {
      purpose: "two firewalls",
      devices: [],
      edges: [],
      notes: null,
      model: "claude-sonnet-4-6",
      input_tokens: 10,
      output_tokens: 5,
    };
    server.use(
      http.post("/api/ai/generate", () => HttpResponse.json(proposal)),
    );
    const { onProposal, onClose } = renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "two firewalls please" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(onProposal).toHaveBeenCalledTimes(1));
    expect(onProposal).toHaveBeenCalledWith(proposal);
    expect(onClose).toHaveBeenCalled();
  });

  it("surfaces the server detail on a 503 and never names ANTHROPIC_API_KEY", async () => {
    server.use(
      http.post("/api/ai/generate", () =>
        HttpResponse.json(
          { detail: "AI orchestrator is not configured" },
          { status: 503 },
        ),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const message = toastError.mock.calls[0][0] as string;
    // The server detail is provider-agnostic and must be surfaced verbatim.
    expect(message).toBe("AI orchestrator is not configured");
    // The old hardcoded message is wrong for keyless-anthropic and openai_compat.
    expect(message).not.toMatch(/ANTHROPIC_API_KEY/);
  });

  it("falls back to a provider-agnostic 503 message when the body has no detail", async () => {
    server.use(
      http.post("/api/ai/generate", () =>
        new HttpResponse(null, { status: 503 }),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const message = toastError.mock.calls[0][0] as string;
    expect(message).toMatch(/not configured/i);
    expect(message).toMatch(/administrator/i);
    expect(message).not.toMatch(/ANTHROPIC_API_KEY/);
  });

  it("names each unwireable connection on the structured 422", async () => {
    server.use(
      http.post("/api/ai/generate", () =>
        HttpResponse.json(
          {
            detail: {
              error: "topology_unconnectable",
              pairs: [
                {
                  source_role: "fw-a",
                  target_role: "client",
                  source_template: "EX3400",
                  target_template: "Ubuntu Client",
                },
              ],
              message: "The lab has no cabled path for 1 proposed connection.",
            },
          },
          { status: 422 },
        ),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const message = toastError.mock.calls[0][0] as string;
    expect(message).toContain("The lab has no cabled path for 1 proposed connection.");
    expect(message).toContain("\u2068fw-a\u2069 to \u2068client\u2069");
    expect(toastError.mock.calls[0][1]).toEqual({ style: { whiteSpace: "pre-line" }, className: "[overflow-wrap:anywhere]" });
    // Not the generic fallback: the proposal failed for a specific reason.
    expect(message).not.toBe("Failed to generate topology");
  });

  it("checks picked files client-side before sending (#1040)", () => {
    renderDialog();
    const input = screen.getByLabelText("Reference files (optional)");
    const big = new File(["x"], "big.txt", { type: "text/plain" });
    Object.defineProperty(big, "size", { value: 5 * 1024 * 1024 + 1 });
    const okA = new File(["aaa"], "a.txt", { type: "text/plain" });
    const okADuplicate = new File(["aaa"], "a.txt", { type: "text/plain" });
    fireEvent.change(input, {
      target: {
        files: [new File(["x"], "tool.exe"), big, okA, okADuplicate],
      },
    });
    // An unaccepted extension and an oversize file are dropped with a toast;
    // the second a.txt (same name and size) is skipped silently.
    // The file's name sits between U+2068 and U+2069 (issue #1854).
    expect(toastError).toHaveBeenCalledWith("Unsupported file type: \u2068tool.exe\u2069", BREAK_ANYWHERE);
    expect(toastError).toHaveBeenCalledWith("\u2068big.txt\u2069 exceeds 5 MB limit", BREAK_ANYWHERE);
    expect(toastError).toHaveBeenCalledTimes(2);
    expect(screen.getAllByRole("button", { name: "Remove" })).toHaveLength(1);

    toastError.mockClear();
    fireEvent.change(input, {
      target: {
        files: ["b", "c", "d", "e", "f"].map((n) => new File([n], `${n}.md`)),
      },
    });
    // Picking stops at five files in all, with one toast.
    expect(toastError).toHaveBeenCalledWith("Limit is 5 files per request");
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(screen.getAllByRole("button", { name: "Remove" })).toHaveLength(5);
  });

  it("prefixes a 400 with Upload rejected (#1040)", async () => {
    server.use(
      http.post("/api/ai/generate", () =>
        HttpResponse.json({ detail: "Too many files: limit is 5, got 6" }, { status: 400 }),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe("Upload rejected: Too many files: limit is 5, got 6");
  });

  it("names the templates per type on the mixed-types 422 (#1038)", async () => {
    server.use(
      http.post("/api/ai/generate", () =>
        HttpResponse.json(
          {
            detail: {
              error: "topology_mixed_types",
              groups: [
                { topology_type: "CLOUD", roles: ["vm"], templates: ["CloudVM"] },
                { topology_type: "PHYSICAL", roles: ["fw"], templates: ["EX3400"] },
              ],
              message: "The proposal mixes CLOUD and PHYSICAL devices.",
            },
          },
          { status: 422 },
        ),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const message = toastError.mock.calls[0][0] as string;
    expect(message).toBe(
      "The proposal mixes CLOUD and PHYSICAL devices.\nCLOUD: \u2068CloudVM\u2069\nPHYSICAL: \u2068EX3400\u2069",
    );
    // The template names are isolated, so the toast breaks a long one anywhere (AI-UI-19).
    expect(toastError.mock.calls[0][1]).toEqual({ style: { whiteSpace: "pre-line" }, className: "[overflow-wrap:anywhere]" });
  });

  it.each([
    ["a stray U+2069", "a\u2069\u202E.exe", "a\u202E.exe"],
    ["an open U+2067", "\u05D0\u2067x.exe", "\u05D0\u2067x.exe\u2069"],
    ["a U+000A", "a\n\u202E.exe", "a \u202E.exe"],
  ])("a refused file whose name holds %s is named inside its isolate, the sentence around it exact (issue #1854)", (_case, name, shown) => {
    // The stray U+2069 is dropped, a separator is a space, an open isolate is closed.
    renderDialog();
    const big = new File(["x"], name.replace(".exe", ".txt"), { type: "text/plain" });
    Object.defineProperty(big, "size", { value: 5 * 1024 * 1024 + 1 });
    fireEvent.change(screen.getByLabelText("Reference files (optional)"), {
      target: { files: [new File(["x"], name), big] },
    });
    expect(toastError.mock.calls).toEqual([
      [`Unsupported file type: \u2068${shown}\u2069`, BREAK_ANYWHERE],
      [`\u2068${shown.replace(".exe", ".txt")}\u2069 exceeds 5 MB limit`, BREAK_ANYWHERE],
    ]);
  });

  it("a picked file whose name holds a stray U+2069, an open isolate, and a separator is listed with the name contained in its <bdi> (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+000A is a space, the open U+2067 is closed.
    renderDialog();
    fireEvent.change(screen.getByLabelText("Reference files (optional)"), {
      target: { files: [new File(["x".repeat(2048)], "a\u2069\u202E\n\u2067x.txt")] },
    });
    const item = screen.getByRole("button", { name: "Remove" }).closest("li")?.querySelector("span") as HTMLElement;
    const bdis = item.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe("a\u202E \u2067x.txt\u2069");
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(item.textContent).toBe("a\u202E \u2067x.txt\u2069 (2 KB)");
  });

  // Issue #2338: whatever the status, a reason a person can read is shown.
  const RESET_AT = "2030-01-08T00:00:00+00:00";
  const QUOTA = { limit: 100, used: 120, remaining: 0, reset_at: RESET_AT };
  const FALLBACK = "Failed to generate topology";
  const refusedWindow =
    "Reservations refused the requested window; no topology was generated. Change the start or end time.";

  /** Generate against `answer` and return the arguments of the one error toast. */
  async function toastFor(answer: () => Response) {
    server.use(http.post("/api/ai/generate", answer));
    const { onProposal, onClose } = renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(onProposal).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    return toastError.mock.calls[0];
  }

  it("says when the daily AI limit resets, in the person's own time zone, on a 429 (issue #2338)", async () => {
    const [text] = await toastFor(() => HttpResponse.json({ detail: QUOTA }, { status: 429 }));
    expect(text).toBe(`Daily AI limit reached; it resets at ${new Date(RESET_AT).toLocaleString()}`);
  });

  it.each([
    ["an empty body", () => new HttpResponse(null, { status: 429 })],
    ["an HTML body", () => new HttpResponse("<html>429</html>", { status: 429 })],
    [
      "a reset time that names no instant",
      () => HttpResponse.json({ detail: { ...QUOTA, reset_at: "soon" } }, { status: 429 }),
    ],
    [
      "no reset time",
      () => HttpResponse.json({ detail: { limit: 100, used: 120 } }, { status: 429 }),
    ],
  ])("says the daily AI limit is reached, with no time, on a 429 with %s (issue #2338)", async (_case, answer) => {
    expect((await toastFor(answer))[0]).toBe("Daily AI limit reached");
  });

  it.each([
    ["a 422 string", 422, refusedWindow, refusedWindow],
    [
      "a 422 validation list",
      422,
      [{ type: "string_too_long", loc: ["body", "prompt"], msg: "String is too long", input: "x" }],
      "prompt: String is too long",
    ],
    ["a 500 string", 500, "The file reader failed", "The file reader failed"],
  ])("shows the server's reason on %s (issue #2338)", async (_case, status, detail, text) => {
    expect(await toastFor(() => HttpResponse.json({ detail }, { status }))).toEqual([
      text,
      BREAK_ANYWHERE,
    ]);
  });

  it.each([
    ["a 422 whose detail is an unknown object", () => HttpResponse.json({ detail: { error: "x" } }, { status: 422 })],
    ["a 500 with no detail", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["no answer at all", () => HttpResponse.error()],
  ])("keeps the fixed sentence for %s (issue #2338)", async (_case, answer) => {
    expect((await toastFor(answer))[0]).toBe(FALLBACK);
  });

  it("toasts the 502 upstream detail", async () => {
    server.use(
      http.post("/api/ai/generate", () =>
        HttpResponse.json(
          { detail: "model timeout" },
          { status: 502 },
        ),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toMatch(/model timeout/);
  });

  it("toasts the service's 502 sentence when the answer was cut off (issue #2634)", async () => {
    const detail =
      "The AI's answer was too long and was cut off, so no topology was generated. " +
      "Ask for a smaller topology.";
    server.use(http.post("/api/ai/generate", () => HttpResponse.json({ detail }, { status: 502 })));
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe(`AI proposal rejected: ${detail}`);
  });

  it("toasts the service's 504 sentence when the model did not answer in time (issue #2034)", async () => {
    const sentence =
      "The AI model did not answer in time; no topology was generated. Retry the request.";
    server.use(
      http.post("/api/ai/generate", () =>
        HttpResponse.json({ detail: sentence }, { status: 504 }),
      ),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe(sentence);
  });

  it("names the timeout when a 504 carries no detail, as a gateway's does (issue #2034)", async () => {
    server.use(
      http.post("/api/ai/generate", () => new HttpResponse("Gateway Timeout", { status: 504 })),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), {
      target: { value: "go" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe(
      "The AI model did not answer in time. Retry the request.",
    );
  });

  it("fills the times with the commit dialog's defaults (issue #1948)", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(new Date(2030, 4, 1, 9, 17, 42));
      renderDialog();
      expect((screen.getByLabelText("Start time") as HTMLInputElement).value).toBe(
        "2030-05-01T10:17",
      );
      expect((screen.getByLabelText("End time") as HTMLInputElement).value).toBe(
        "2030-05-01T14:17",
      );
      expect(defaultWindowInputs(new Date())).toEqual({
        start: "2030-05-01T10:17",
        end: "2030-05-01T14:17",
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("sends both times with the prompt as instants (issue #1948)", async () => {
    let sent: FormData | null = null;
    server.use(
      http.post("/api/ai/generate", async ({ request }) => {
        sent = await request.formData();
        return HttpResponse.json({
          purpose: "p",
          devices: [],
          edges: [],
          elements: [],
          notes: "",
          file_summaries: [],
          window: null,
        });
      }),
    );
    const { onProposal } = renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "two switches" } });
    fireEvent.change(screen.getByLabelText("Start time"), {
      target: { value: "2030-05-01T10:00" },
    });
    fireEvent.change(screen.getByLabelText("End time"), {
      target: { value: "2030-05-01T14:30" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(onProposal).toHaveBeenCalledTimes(1));
    const body = sent as unknown as FormData;
    expect(body.get("prompt")).toBe("two switches");
    expect(body.get("start_time")).toBe(new Date("2030-05-01T10:00").toISOString());
    expect(body.get("end_time")).toBe(new Date("2030-05-01T14:30").toISOString());
  });

  it.each([
    ["an end equal to the start", "2030-05-01T10:00"],
    ["an end before the start", "2030-05-01T09:59"],
  ])("refuses %s in the dialog and sends nothing (issue #1948)", async (_name, endValue) => {
    let calls = 0;
    server.use(
      http.post("/api/ai/generate", () => {
        calls += 1;
        return HttpResponse.json({}, { status: 500 });
      }),
    );
    const { onProposal } = renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
    fireEvent.change(screen.getByLabelText("Start time"), {
      target: { value: "2030-05-01T10:00" },
    });
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: endValue } });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("End time must be after start time"),
    );
    expect(calls).toBe(0);
    expect(onProposal).not.toHaveBeenCalled();
  });

  it("refuses an empty time in the dialog and sends nothing (issue #1948)", async () => {
    let calls = 0;
    server.use(
      http.post("/api/ai/generate", () => {
        calls += 1;
        return HttpResponse.json({}, { status: 500 });
      }),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Enter a start time and an end time"),
    );
    expect(calls).toBe(0);
  });

  it("refreshes untouched default times on each opening and keeps typed ones (issue #1948)", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(new Date(2030, 4, 1, 9, 0, 0));
      const client = createQueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const ui = (open: boolean) => (
        <QueryClientProvider client={client}>
          <AIDialog open={open} onClose={vi.fn()} onProposal={vi.fn()} />
        </QueryClientProvider>
      );
      const { rerender } = render(ui(false));
      vi.setSystemTime(new Date(2030, 4, 3, 12, 0, 0));
      rerender(ui(true));
      const start = () => (screen.getByLabelText("Start time") as HTMLInputElement).value;
      expect(start()).toBe("2030-05-03T13:00");
      fireEvent.change(screen.getByLabelText("Start time"), {
        target: { value: "2030-06-01T08:00" },
      });
      rerender(ui(false));
      vi.setSystemTime(new Date(2030, 4, 4, 12, 0, 0));
      rerender(ui(true));
      expect(start()).toBe("2030-06-01T08:00");
    } finally {
      vi.useRealTimers();
    }
  });

  it("starts fresh default times after a successful generate, even from typed ones (issue #1948)", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(new Date(2030, 4, 1, 9, 0, 0));
      server.use(
        http.post("/api/ai/generate", () =>
          HttpResponse.json({
            purpose: "p",
            devices: [],
            edges: [],
            elements: [],
            notes: "",
            file_summaries: [],
            window: null,
          }),
        ),
      );
      const client = createQueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const onProposal = vi.fn();
      const ui = (open: boolean) => (
        <QueryClientProvider client={client}>
          <AIDialog open={open} onClose={vi.fn()} onProposal={onProposal} />
        </QueryClientProvider>
      );
      const { rerender } = render(ui(true));
      fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
      fireEvent.change(screen.getByLabelText("Start time"), {
        target: { value: "2030-06-01T08:00" },
      });
      fireEvent.change(screen.getByLabelText("End time"), {
        target: { value: "2030-06-01T12:00" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Generate" }));
      await waitFor(() => expect(onProposal).toHaveBeenCalledTimes(1));
      rerender(ui(false));
      vi.setSystemTime(new Date(2030, 4, 2, 15, 0, 0));
      rerender(ui(true));
      expect((screen.getByLabelText("Start time") as HTMLInputElement).value).toBe(
        "2030-05-02T16:00",
      );
      expect((screen.getByLabelText("End time") as HTMLInputElement).value).toBe(
        "2030-05-02T20:00",
      );
    } finally {
      vi.useRealTimers();
    }
  });

  describe("the bounds the service judges a window by (issue #1948)", () => {
    const BOUNDS: AIStatusResponse = {
      enabled: true,
      generation_window: {
        start_grace_seconds: 300,
        max_start_ahead_seconds: 86400,
        max_duration_seconds: 7200,
      },
    };
    // Local wall times at minute precision, as the inputs hold them; now is fixed.
    const NOW = new Date(2030, 4, 1, 9, 0, 0);

    async function generateWith(startValue: string, endValue: string, status = BOUNDS) {
      const sent: FormData[] = [];
      server.use(
        http.post("/api/ai/generate", async ({ request }) => {
          sent.push(await request.formData());
          return HttpResponse.json({
            purpose: "p",
            devices: [],
            edges: [],
            elements: [],
            notes: "",
            file_summaries: [],
            window: null,
          });
        }),
      );
      const { onProposal } = renderDialog(vi.fn(), vi.fn(), status);
      fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
      fireEvent.change(screen.getByLabelText("Start time"), { target: { value: startValue } });
      fireEvent.change(screen.getByLabelText("End time"), { target: { value: endValue } });
      fireEvent.click(screen.getByRole("button", { name: "Generate" }));
      return { sent, onProposal };
    }

    beforeEach(() => {
      vi.useFakeTimers({ toFake: ["Date"] });
      vi.setSystemTime(NOW);
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it.each([
      [
        "a start more than the grace before now",
        "2030-05-01T08:54",
        "2030-05-01T10:00",
        "start_time is too far in the past (more than 300s before now)",
      ],
      [
        "a start later than now plus the ahead bound",
        "2030-05-02T09:01",
        "2030-05-02T10:00",
        "start_time is too far in the future (more than 1 day after now)",
      ],
      [
        "a window longer than the cap",
        "2030-05-01T10:00",
        "2030-05-01T12:01",
        "reservation duration exceeds the maximum of 7200s",
      ],
    ])("refuses %s with the service's sentence and sends nothing", async (_name, s, e, text) => {
      const { sent, onProposal } = await generateWith(s, e);
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
      expect(sent).toHaveLength(0);
      expect(onProposal).not.toHaveBeenCalled();
    });

    it.each([
      ["a start exactly the grace before now", "2030-05-01T08:55", "2030-05-01T10:00"],
      ["a start exactly the ahead bound after now", "2030-05-02T09:00", "2030-05-02T11:00"],
      ["a window exactly the cap long", "2030-05-01T10:00", "2030-05-01T12:00"],
    ])("sends %s", async (_name, s, e) => {
      const { sent, onProposal } = await generateWith(s, e);
      await waitFor(() => expect(onProposal).toHaveBeenCalledTimes(1));
      expect(sent).toHaveLength(1);
      expect(toastError).not.toHaveBeenCalled();
    });

    it("leaves the ahead bound and the cap to a status that disables them", async () => {
      const { sent } = await generateWith("2031-05-01T10:00", "2031-09-01T10:00", {
        enabled: true,
        generation_window: {
          start_grace_seconds: 300,
          max_start_ahead_seconds: 0,
          max_duration_seconds: 0,
        },
      });
      await waitFor(() => expect(sent).toHaveLength(1));
    });

    it("names an ahead bound that is not whole days in seconds", async () => {
      await generateWith("2030-05-02T10:01", "2030-05-02T11:00", {
        enabled: true,
        generation_window: {
          start_grace_seconds: 300,
          max_start_ahead_seconds: 90000,
          max_duration_seconds: 0,
        },
      });
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith(
          "start_time is too far in the future (more than 90000s after now)",
        ),
      );
    });
  });

  it("shows the service's 409 sentence as text instead of a generic failure (issue #1948)", async () => {
    const detail =
      "No device templates with available devices that you can see. Try another window, " +
      "or an administrator can add devices or give you access to a device group. <b>x</b>";
    server.use(
      http.post("/api/ai/generate", () => HttpResponse.json({ detail }, { status: 409 })),
    );
    renderDialog();
    fireEvent.change(screen.getByLabelText("Prompt"), { target: { value: "go" } });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe(detail);
    expect(toastError.mock.calls[0][1]).toEqual(BREAK_ANYWHERE);
  });

  it("renders no time fields while closed, so the page holds one Start time (issue #1948)", () => {
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <AIDialog open={false} onClose={vi.fn()} onProposal={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(screen.queryByLabelText("Start time")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("End time")).not.toBeInTheDocument();
  });
});
