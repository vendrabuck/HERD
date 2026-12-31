import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: vi.fn() },
}));

import { server } from "../mocks/server";
import { fakeJwt } from "../fixtures/jwt";
import { useAuthStore } from "@/stores/authStore";
import { AIAssistantTab } from "@/components/reservations/AIAssistantTab";

// Two access tokens of one account: a refresh keeps the account (IAM-UI-2).
const OLD_ACCESS = fakeJwt("user-1", "old");
const NEW_ACCESS = fakeJwt("user-1", "new");

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

// The multi-turn chat is the only assistant UI (issue #1338). Every turn goes
// through the streaming route; the buffered route has no caller in the browser.

function ChatHarness({
  onPendingApply,
  onAnswer,
}: { onPendingApply?: (p: unknown) => void; onAnswer?: (a: string) => void } = {}) {
  return (
    <AIAssistantTab reservationId="res-1" setPendingApply={onPendingApply} setAnswer={onAnswer} />
  );
}

/** Type a question into the chat and press Send. */
function ask(question: string) {
  fireEvent.change(screen.getByTestId("assistant-input"), { target: { value: question } });
  fireEvent.click(screen.getByTestId("assistant-send"));
}

const STREAM_URL = "/api/ai/reservations/res-1/assistant/stream";

/** Build a text/event-stream Response body from a list of (event, data) frames. */
function sseStream(frames: Array<{ event: string; data: unknown }>): Response {
  const body = frames
    .map((f) => `event: ${f.event}\ndata: ${JSON.stringify(f.data)}\n\n`)
    .join("");
  return new HttpResponse(body, {
    headers: { "Content-Type": "text/event-stream" },
  });
}

/** A done frame's AssistantResponse payload with sensible defaults. */
function doneFrame(overrides: Record<string, unknown> = {}) {
  return {
    event: "done",
    data: {
      answer: "answer",
      model: "m",
      input_tokens: 1,
      output_tokens: 1,
      stop_reason: "end_turn",
      tool_calls: [],
      tool_iterations: 1,
      conversation_id: "conv-1",
      pending_apply: null,
      ...overrides,
    },
  };
}

describe("AIAssistantTab (streaming chat)", () => {
  beforeEach(() => {
    try {
      sessionStorage.clear();
    } catch {
      // ignore
    }
    toastError.mockClear();
  });

  it("names the chat question box (issue #1405)", () => {
    renderWithProviders(<ChatHarness />);
    expect(screen.getByRole("textbox", { name: "Question" })).toHaveAttribute(
      "data-testid",
      "assistant-input",
    );
  });

  it("streams tokens then appends the final assistant message on send", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([
          { event: "status", data: { message: "analyzing", tools: [], interim: false } },
          { event: "token", data: { text: "first " } },
          { event: "token", data: { text: "turn answer" } },
          doneFrame({ answer: "first turn answer" }),
        ]),
      ),
    );

    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "what do I have?" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() => expect(screen.getByText("first turn answer")).toBeInTheDocument());
    expect(screen.getByText("what do I have?")).toBeInTheDocument();
    expect(screen.getByTestId("bubble-user")).toBeInTheDocument();
    expect(screen.getByTestId("bubble-assistant")).toBeInTheDocument();
  });

  it("captures conversation_id and resends it on the second turn", async () => {
    let secondRequestBody: { question?: string; conversation_id?: string } = {};
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        const body = (await request.json()) as {
          question?: string;
          conversation_id?: string;
        };
        const isFirst = !body.conversation_id;
        if (!isFirst) secondRequestBody = body;
        return sseStream([
          { event: "token", data: { text: isFirst ? "first answer" : "second answer" } },
          doneFrame({
            answer: isFirst ? "first answer" : "second answer",
            conversation_id: "conv-42",
          }),
        ]);
      }),
    );

    renderWithProviders(<ChatHarness />);
    const input = screen.getByTestId("assistant-input");

    fireEvent.change(input, { target: { value: "turn one" } });
    fireEvent.click(screen.getByTestId("assistant-send"));
    await waitFor(() => expect(screen.getByText("first answer")).toBeInTheDocument());

    fireEvent.change(input, { target: { value: "turn two" } });
    fireEvent.click(screen.getByTestId("assistant-send"));
    await waitFor(() => expect(screen.getByText("second answer")).toBeInTheDocument());

    expect(secondRequestBody.conversation_id).toBe("conv-42");
    expect(secondRequestBody.question).toBe("turn two");
  });

  it("Start new conversation resets the thread and the conversation id", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([doneFrame({ conversation_id: "conv-99" })]),
      ),
    );

    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "first" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));
    await waitFor(() => expect(screen.getByText("answer")).toBeInTheDocument());
    expect(screen.getByText(/Conversation:/)).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("assistant-reset"));

    expect(screen.queryByText("answer")).not.toBeInTheDocument();
    expect(screen.queryByText(/Conversation:/)).not.toBeInTheDocument();
  });

  it("surfaces pending_apply up to the parent", async () => {
    const onPendingApply = vi.fn();
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([
          doneFrame({
            answer: "scheduled the dry-run",
            pending_apply: {
              job_id: "job-abc",
              version_id: "v-1",
              device_id: "d-1",
              dry_run: true,
              scheduled_for: "2026-05-29T03:00:00Z",
            },
          }),
        ]),
      ),
    );

    renderWithProviders(<ChatHarness onPendingApply={onPendingApply} />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "apply something" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() => expect(onPendingApply).toHaveBeenCalled());
    const lastCall = onPendingApply.mock.calls[onPendingApply.mock.calls.length - 1][0];
    expect(lastCall).not.toBeNull();
    expect((lastCall as { job_id: string }).job_id).toBe("job-abc");
  });

  it("still opens the confirmation modal from pending_apply on an incomplete turn (issue #871)", async () => {
    // A `done` event can carry `incomplete` (e.g. "timeout") when a write
    // tool already ran before a later failure cut the turn short; the
    // response is still a normal 200/done, so the confirmation-modal wiring
    // must not special-case it.
    const onPendingApply = vi.fn();
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([
          doneFrame({
            answer:
              "The steps above ran, but the assistant could not finish this reply. " +
              "Review the results before continuing.",
            incomplete: "timeout",
            pending_apply: {
              job_id: "job-xyz",
              version_id: "v-2",
              device_id: "d-2",
              dry_run: true,
              scheduled_for: "2026-05-29T03:00:00Z",
            },
          }),
        ]),
      ),
    );

    renderWithProviders(<ChatHarness onPendingApply={onPendingApply} />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "apply something" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() => expect(onPendingApply).toHaveBeenCalled());
    const lastCall = onPendingApply.mock.calls[onPendingApply.mock.calls.length - 1][0];
    expect(lastCall).not.toBeNull();
    expect((lastCall as { job_id: string }).job_id).toBe("job-xyz");
    expect(screen.getByText(/could not finish this reply/)).toBeInTheDocument();
  });

  it("shows a tool status while tools run and discards interim tokens", async () => {
    // Issue #1142: the frames before `done` are served from a stream that
    // pauses, so the LIVE streaming bubble can be read while the turn is still
    // open. Read only after `done`, the bubble is gone and the final text is
    // the server's answer, which says nothing about the interim reset.
    const encoder = new TextEncoder();
    const frame = (f: { event: string; data: unknown }) =>
      encoder.encode(`event: ${f.event}\ndata: ${JSON.stringify(f.data)}\n\n`);
    let releaseDone!: () => void;
    const doneReleased = new Promise<void>((resolve) => {
      releaseDone = resolve;
    });
    server.use(
      http.post(STREAM_URL, () => {
        const body = new ReadableStream<Uint8Array>({
          async start(controller) {
            // Pre-tool narration that must be discarded when the tool status fires.
            controller.enqueue(frame({ event: "token", data: { text: "let me check" } }));
            controller.enqueue(
              frame({
                event: "status",
                data: { message: "running tools", tools: ["get_device"], interim: true },
              }),
            );
            controller.enqueue(frame({ event: "token", data: { text: "with tools" } }));
            await doneReleased;
            controller.enqueue(
              frame(
                doneFrame({
                  answer: "with tools",
                  tool_calls: [
                    {
                      name: "get_device",
                      arguments_summary: "device_id=abc",
                      duration_ms: 23,
                      error: null,
                    },
                  ],
                  tool_iterations: 2,
                }),
              ),
            );
            controller.close();
          },
        });
        return new HttpResponse(body, { headers: { "Content-Type": "text/event-stream" } });
      }),
    );

    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "use a tool" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    // Mid-stream: the tool status shows, and the streaming text holds only the
    // post-tool token; the interim narration was dropped, not prepended.
    await waitFor(() =>
      expect(screen.getByTestId("assistant-status")).toHaveTextContent("Running get_device..."),
    );
    const streaming = screen.getByTestId("assistant-streaming");
    await waitFor(() => expect(within(streaming).getByText("with tools")).toBeInTheDocument());
    expect(within(streaming).queryByText(/let me check/)).not.toBeInTheDocument();

    releaseDone();

    await waitFor(() => expect(screen.queryByTestId("assistant-streaming")).not.toBeInTheDocument());
    expect(screen.getByText("with tools")).toBeInTheDocument();
    // The interim narration must not survive into the final bubble.
    expect(screen.queryByText("let me check")).not.toBeInTheDocument();
    expect(screen.getByText(/Tool calls \(1\)/)).toBeInTheDocument();
    expect(screen.getByText("get_device")).toBeInTheDocument();
    expect(screen.getByText(/2 iterations/)).toBeInTheDocument();
  });

  it("shows each write of a turn that could not be saved on a line of its own", async () => {
    // Issue #2559 (AI-TURN-13): nothing stored tells of these writes, so the bubble does.
    const message = [
      "Assistant call failed",
      "",
      "Actions that landed before the failure:",
      "- propose_config_change",
      "",
      "Actions whose outcome is not known:",
      "- schedule_config_apply: look under Scheduled applies on the device's page before asking for it again",
    ].join("\n");
    server.use(
      http.post(STREAM_URL, () => sseStream([{ event: "error", data: { message } }])),
    );
    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "rename it" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    const bubble = await screen.findByText(/^Assistant call failed/);
    expect(bubble.textContent).toBe(message);
    expect(bubble.closest(".whitespace-pre-wrap")).not.toBeNull();
  });

  it("shows an error bubble and toasts on an error event mid-stream", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([{ event: "error", data: { message: "boom" } }]),
      ),
    );
    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "anything" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(screen.getByText(/boom/)).toBeInTheDocument();
  });

  it("shows the fixed text for an error frame whose message is not a string (#1314)", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([{ event: "error", data: { message: { detail: "object" } } }]),
      ),
    );
    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "anything" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Assistant failed"));
    expect(screen.getByText("Assistant failed")).toBeInTheDocument();
  });

  it("names only string tools in a status frame and survives a malformed one (#1314)", async () => {
    const encoder = new TextEncoder();
    const frame = (f: { event: string; data: unknown }) =>
      encoder.encode(`event: ${f.event}\ndata: ${JSON.stringify(f.data)}\n\n`);
    let releaseDone: () => void = () => {};
    const doneReleased = new Promise<void>((resolve) => {
      releaseDone = resolve;
    });
    server.use(
      http.post(STREAM_URL, () => {
        const body = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(
              frame({ event: "status", data: { message: { x: 1 }, tools: "get_device" } }),
            );
            controller.enqueue(
              frame({ event: "status", data: { tools: [{ x: 1 }, "get_device"] } }),
            );
            await doneReleased;
            controller.enqueue(frame(doneFrame({ answer: "fine" })));
            controller.close();
          },
        });
        return new HttpResponse(body, { headers: { "Content-Type": "text/event-stream" } });
      }),
    );
    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "use a tool" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() =>
      expect(screen.getByTestId("assistant-status")).toHaveTextContent("Running get_device..."),
    );
    releaseDone();
    expect(await screen.findByText("fine")).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("toasts a mapped message on a pre-stream 503", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        HttpResponse.json({ detail: "AI orchestrator is not configured" }, { status: 503 }),
      ),
    );
    renderWithProviders(<ChatHarness />);
    fireEvent.change(screen.getByTestId("assistant-input"), {
      target: { value: "anything" },
    });
    fireEvent.click(screen.getByTestId("assistant-send"));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("AI orchestrator is not configured"));
  });

  it("shows the empty-thread prompt before the first question", () => {
    renderWithProviders(<ChatHarness />);
    expect(
      screen.getByText(/Ask anything about this reservation\. The assistant will use only/),
    ).toBeInTheDocument();
    expect(screen.getByText("New conversation will start on send.")).toBeInTheDocument();
    expect(screen.getByTestId("assistant-reset")).toBeDisabled();
  });

  it("keeps Send disabled for an empty or whitespace-only question", () => {
    renderWithProviders(<ChatHarness />);
    const send = screen.getByTestId("assistant-send");
    expect(send).toBeDisabled();
    fireEvent.change(screen.getByTestId("assistant-input"), { target: { value: "   \n " } });
    expect(send).toBeDisabled();
    fireEvent.change(screen.getByTestId("assistant-input"), { target: { value: "x" } });
    expect(send).toBeEnabled();
  });

  it("enforces the 4000-character question cap", () => {
    renderWithProviders(<ChatHarness />);
    const textarea = screen.getByTestId("assistant-input") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "a".repeat(5000) } });
    expect(textarea.value.length).toBe(4000);
    expect(screen.getByText("4000 / 4000")).toBeInTheDocument();
  });

  it("sends with Enter and leaves Shift+Enter to the text box", async () => {
    const questions: string[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        questions.push(((await request.json()) as { question: string }).question);
        return sseStream([doneFrame({ answer: "sent by enter" })]);
      }),
    );
    renderWithProviders(<ChatHarness />);
    const input = screen.getByTestId("assistant-input");
    fireEvent.change(input, { target: { value: "by keyboard" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(screen.queryByTestId("bubble-user")).not.toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(await screen.findByText("sent by enter")).toBeInTheDocument();
    expect(questions).toEqual(["by keyboard"]);
  });

  it("renders the tool-calls panel with name, args, duration, error, and iterations badge", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([
          doneFrame({
            answer: "You have two switches.",
            tool_calls: [
              {
                name: "get_reservation_inventory",
                arguments_summary: "reservation_id=res-1",
                duration_ms: 124,
                error: null,
              },
              {
                name: "get_device_connections",
                arguments_summary: "device_id=missing",
                duration_ms: 12,
                error: "device not found",
              },
            ],
            tool_iterations: 1,
          }),
        ]),
      ),
    );
    renderWithProviders(<ChatHarness />);
    ask("what's in my reservation?");

    expect(await screen.findByText("You have two switches.")).toBeInTheDocument();
    expect(screen.getByText("Tool calls (2)")).toBeInTheDocument();
    expect(screen.getByText("1 iteration")).toBeInTheDocument();
    expect(screen.getByText("get_reservation_inventory")).toBeInTheDocument();
    expect(screen.getByText("reservation_id=res-1")).toBeInTheDocument();
    expect(screen.getByText("124ms")).toBeInTheDocument();
    expect(screen.getByText("get_device_connections")).toBeInTheDocument();
    expect(screen.getByText("device not found")).toBeInTheDocument();
  });

  it("shows no tool-calls panel when the answer called no tools", async () => {
    server.use(
      http.post(STREAM_URL, () =>
        sseStream([doneFrame({ answer: "Direct answer, no tools needed.", tool_calls: [] })]),
      ),
    );
    renderWithProviders(<ChatHarness />);
    ask("x");
    expect(await screen.findByText("Direct answer, no tools needed.")).toBeInTheDocument();
    expect(screen.queryByText(/Tool calls/)).not.toBeInTheDocument();
  });

  it("hands each answer and its pending_apply to the parent, null when the answer has none", async () => {
    // The parent shows the answer as the plan text of the apply confirmation
    // modal, so both must move together on every turn.
    const onPendingApply = vi.fn();
    const onAnswer = vi.fn();
    const pending = {
      job_id: "job-1",
      version_id: "ver-1",
      device_id: "dev-1",
      dry_run: true,
      scheduled_for: "2026-05-26T12:00:00Z",
    };
    let turn = 0;
    server.use(
      http.post(STREAM_URL, () => {
        turn += 1;
        return sseStream([
          turn === 1
            ? doneFrame({ answer: "I drafted the change.", pending_apply: pending })
            : doneFrame({ answer: "Nothing to schedule." }),
        ]);
      }),
    );
    renderWithProviders(<ChatHarness onPendingApply={onPendingApply} onAnswer={onAnswer} />);

    ask("set vlan 200");
    expect(await screen.findByText("I drafted the change.")).toBeInTheDocument();
    expect(onAnswer).toHaveBeenLastCalledWith("I drafted the change.");
    expect(onPendingApply).toHaveBeenLastCalledWith(pending);

    ask("just a question");
    expect(await screen.findByText("Nothing to schedule.")).toBeInTheDocument();
    expect(onAnswer).toHaveBeenLastCalledWith("Nothing to schedule.");
    expect(onPendingApply).toHaveBeenLastCalledWith(null);
  });

  it("maps each pre-stream refusal to its sentence in the error bubble and the toast", async () => {
    // Every branch of the status map, plus statuses it does not name: a 413 (the
    // gateway's body cap; the 4000-character input never reaches it) and a 500.
    const resetAt = "2030-01-08T00:00:00+00:00";
    // A string body is sent as it is, not as JSON: a gateway's empty or HTML answer.
    const cases: Array<{ status: number; body: Record<string, unknown> | string; text: string }> = [
      { status: 503, body: { detail: "AI orchestrator is not configured" }, text: "AI orchestrator is not configured" },
      {
        status: 503,
        body: { detail: "Could not read the reservation or its devices; retry the request." },
        text: "Could not read the reservation or its devices; retry the request.",
      },
      {
        // The gateway's own answer while no ai-orchestrator serves the path.
        status: 503,
        body: { detail: "This part of HERD is not answering right now. Try again in a moment." },
        text: "This part of HERD is not answering right now. Try again in a moment.",
      },
      {
        status: 429,
        body: { detail: { limit: 100, used: 120, remaining: 0, reset_at: resetAt } },
        text: `Daily AI limit reached; it resets at ${new Date(resetAt).toLocaleString()}`,
      },
      { status: 404, body: { detail: "Reservation not found" }, text: "Reservation not found" },
      { status: 429, body: { detail: "Daily AI token quota reached" }, text: "Daily AI token quota reached" },
      {
        status: 429,
        body: { detail: { error: "conversation_busy", message: "Wait until it has finished, then ask again." } },
        text: "Wait until it has finished, then ask again.",
      },
      { status: 429, body: {}, text: "Daily AI limit reached" },
      { status: 429, body: "", text: "Daily AI limit reached" },
      { status: 429, body: "<html><h1>429 Too Many Requests</h1></html>", text: "Daily AI limit reached" },
      { status: 422, body: { detail: "question is too long" }, text: "question is too long" },
      { status: 422, body: {}, text: "Question was rejected" },
      { status: 504, body: { detail: "upstream" }, text: "Assistant timed out; try again" },
      { status: 502, body: { detail: "Assistant answer failed" }, text: "Assistant answer failed" },
      { status: 502, body: {}, text: "Assistant failed" },
      { status: 413, body: { detail: "Request body too large" }, text: "Failed to ask the assistant" },
      { status: 500, body: { detail: "boom" }, text: "Failed to ask the assistant" },
    ];
    for (const { status, body, text } of cases) {
      toastError.mockClear();
      server.use(
        http.post(STREAM_URL, () =>
          typeof body === "string"
            ? new HttpResponse(body, { status, headers: { "Content-Type": "text/html" } })
            : HttpResponse.json(body, { status }),
        ),
      );
      const view = renderWithProviders(<ChatHarness />);
      ask("anything");
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
      expect(toastError, `status ${status}`).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("bubble-assistant"), `status ${status}`).toHaveTextContent(text);
      // A refusal starts no conversation.
      expect(screen.getByText("New conversation will start on send.")).toBeInTheDocument();
      view.unmount();
    }
  });

  it.each([
    ["an empty body", () => new HttpResponse(null, { status: 503 })],
    [
      "an HTML body",
      () =>
        new HttpResponse("<html><body><h1>503 Service Unavailable</h1></body></html>", {
          status: 503,
          headers: { "Content-Type": "text/html" },
        }),
    ],
    ["a JSON body with no detail", () => HttpResponse.json({}, { status: 503 })],
    ["a null JSON body", () => HttpResponse.json(null, { status: 503 })],
    ["a blank detail", () => HttpResponse.json({ detail: "  " }, { status: 503 })],
    ["an object detail", () => HttpResponse.json({ detail: { reason: "x" } }, { status: 503 })],
  ])("says the assistant could not be reached for a 503 with %s (issue #2337)", async (_case, answer) => {
    server.use(http.post(STREAM_URL, answer));
    renderWithProviders(<ChatHarness />);
    ask("anything");
    const text = "The assistant could not be reached; try again";
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith(text);
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("starts a fresh conversation after a 404 that names the conversation", async () => {
    sessionStorage.setItem("herd.assistant.conversationId.res-1", "conv-gone");
    const bodies: Record<string, unknown>[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        bodies.push(body);
        if (body.conversation_id) {
          return HttpResponse.json({ detail: "Conversation not found" }, { status: 404 });
        }
        return sseStream([doneFrame({ answer: "fresh answer", conversation_id: "conv-new" })]);
      }),
    );
    renderWithProviders(<ChatHarness />);
    expect(screen.getByText("conv-gon")).toBeInTheDocument();

    ask("still there?");
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Conversation expired; starting a new one"),
    );
    expect(screen.getByText("New conversation will start on send.")).toBeInTheDocument();
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-1")).toBeNull();

    ask("again");
    expect(await screen.findByText("fresh answer")).toBeInTheDocument();
    expect(bodies).toEqual([
      { question: "still there?", conversation_id: "conv-gone" },
      { question: "again" },
    ]);
  });

  it("keeps the conversation id per reservation across a remount and resends it", async () => {
    // Closing the reservation dialog unmounts the chat: the rendered thread goes,
    // the conversation id stays in sessionStorage and the next turn continues it.
    const bodies: Record<string, unknown>[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        bodies.push((await request.json()) as Record<string, unknown>);
        return sseStream([doneFrame({ answer: `turn ${bodies.length}`, conversation_id: "conv-7" })]);
      }),
    );
    const first = renderWithProviders(<ChatHarness />);
    ask("first");
    expect(await screen.findByText("turn 1")).toBeInTheDocument();
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-1")).toBe("conv-7");
    first.unmount();

    renderWithProviders(<ChatHarness />);
    expect(screen.queryByText("turn 1")).not.toBeInTheDocument();
    expect(screen.getByText("conv-7")).toBeInTheDocument();
    ask("second");
    expect(await screen.findByText("turn 2")).toBeInTheDocument();
    expect(bodies).toEqual([{ question: "first" }, { question: "second", conversation_id: "conv-7" }]);

    // Another reservation's chat does not see this reservation's conversation.
    renderWithProviders(<AIAssistantTab reservationId="res-2" />);
    expect(screen.getAllByText("New conversation will start on send.")).toHaveLength(1);
  });

  it("sends no conversation_id on the first turn or on the turn after Start new conversation", async () => {
    const bodies: Record<string, unknown>[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        bodies.push((await request.json()) as Record<string, unknown>);
        return sseStream([
          doneFrame({ answer: `answer ${bodies.length}`, conversation_id: `conv-${bodies.length}` }),
        ]);
      }),
    );
    renderWithProviders(<ChatHarness />);
    ask("one");
    expect(await screen.findByText("answer 1")).toBeInTheDocument();
    ask("two");
    expect(await screen.findByText("answer 2")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("assistant-reset"));
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-1")).toBeNull();
    ask("three");
    expect(await screen.findByText("answer 3")).toBeInTheDocument();
    expect(bodies).toEqual([
      { question: "one" },
      { question: "two", conversation_id: "conv-1" },
      { question: "three" },
    ]);
  });

  it("refreshes an expired session once and shows the answer", async () => {
    localStorage.clear();
    useAuthStore.getState().setTokens(OLD_ACCESS, "valid-refresh");
    let refreshes = 0;
    const seen: string[] = [];
    server.use(
      http.post(STREAM_URL, ({ request }) => {
        const auth = request.headers.get("Authorization") ?? "";
        seen.push(auth);
        if (auth === `Bearer ${OLD_ACCESS}`) {
          return HttpResponse.json({ detail: "Could not validate credentials" }, { status: 401 });
        }
        return sseStream([doneFrame({ answer: "answered after refresh" })]);
      }),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "new-refresh" });
      }),
    );
    renderWithProviders(<ChatHarness />);
    ask("still signed in?");
    expect(await screen.findByText("answered after refresh")).toBeInTheDocument();
    expect(refreshes).toBe(1);
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`, `Bearer ${NEW_ACCESS}`]);
    expect(toastError).not.toHaveBeenCalled();
  });

  /** Serve one turn that stays open until the returned release is called. */
  function holdTurn(bodies: Record<string, unknown>[]) {
    let release!: () => void;
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    const encoder = new TextEncoder();
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        bodies.push((await request.json()) as Record<string, unknown>);
        const turn = bodies.length;
        const body = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(encoder.encode(`event: token\ndata: {"text": "part"}\n\n`));
            await released;
            const frame = doneFrame({ answer: `turn ${turn}`, conversation_id: "conv-held" });
            controller.enqueue(
              encoder.encode(`event: done\ndata: ${JSON.stringify(frame.data)}\n\n`),
            );
            controller.close();
          },
        });
        return new HttpResponse(body, { headers: { "Content-Type": "text/event-stream" } });
      }),
    );
    return release;
  }

  it("disables the input and Start new conversation while a turn streams", async () => {
    const bodies: Record<string, unknown>[] = [];
    const release = holdTurn(bodies);
    // A kept conversation, so only the streaming turn can disable the reset.
    sessionStorage.setItem("herd.assistant.conversationId.res-1", "conv-0");
    renderWithProviders(<ChatHarness />);
    expect(screen.getByTestId("assistant-reset")).toBeEnabled();
    ask("first");
    await waitFor(() => expect(screen.getByTestId("assistant-streaming")).toBeInTheDocument());
    expect(screen.getByTestId("assistant-input")).toBeDisabled();
    expect(screen.getByTestId("assistant-reset")).toBeDisabled();
    expect(screen.getByTestId("assistant-send")).toBeDisabled();
    release();
    await waitFor(() => expect(screen.getByTestId("assistant-input")).toBeEnabled());
    expect(screen.getByTestId("assistant-reset")).toBeEnabled();
  });

  it("refuses a second turn while one streams, even from an Enter that reaches the handler", async () => {
    const bodies: Record<string, unknown>[] = [];
    const release = holdTurn(bodies);
    renderWithProviders(<ChatHarness />);
    ask("first");
    await waitFor(() => expect(screen.getByTestId("assistant-streaming")).toBeInTheDocument());
    // React still delivers change and key events to a disabled textarea when
    // they are dispatched directly; the handler itself must refuse the turn.
    const input = screen.getByTestId("assistant-input");
    fireEvent.change(input, { target: { value: "second" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(bodies).toEqual([{ question: "first" }]);
    release();
    expect(await screen.findByText("turn 1")).toBeInTheDocument();
    expect(screen.getAllByTestId("bubble-user")).toHaveLength(1);
  });

  it("continues a conversation whose id was stored after this tab mounted", async () => {
    // A turn still streaming when the dialog closed stores its id when it ends;
    // the reopened tab mounted before that and must still continue it.
    const bodies: Record<string, unknown>[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        bodies.push((await request.json()) as Record<string, unknown>);
        return sseStream([doneFrame({ answer: "continued", conversation_id: "conv-late" })]);
      }),
    );
    renderWithProviders(<ChatHarness />);
    expect(screen.getByText("New conversation will start on send.")).toBeInTheDocument();
    expect(screen.getByTestId("assistant-reset")).toBeDisabled();
    sessionStorage.setItem("herd.assistant.conversationId.res-1", "conv-late");
    // The label names the id the next turn sends from the next render on.
    fireEvent.change(screen.getByTestId("assistant-input"), { target: { value: "and now?" } });
    expect(screen.getByText("conv-lat")).toBeInTheDocument();
    expect(screen.queryByText("New conversation will start on send.")).not.toBeInTheDocument();
    expect(screen.getByTestId("assistant-reset")).toBeEnabled();
    fireEvent.click(screen.getByTestId("assistant-send"));
    expect(await screen.findByText("continued")).toBeInTheDocument();
    expect(bodies).toEqual([{ question: "and now?", conversation_id: "conv-late" }]);
    expect(screen.getByText("conv-lat")).toBeInTheDocument();
  });

  /**
   * Hold the first turn open until the returned release is called; it ends with
   * `heldConversation`. Every later turn answers at once with conv-new.
   */
  function holdFirstTurnOnly(bodies: Record<string, unknown>[], heldConversation: string) {
    let release!: () => void;
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        bodies.push((await request.json()) as Record<string, unknown>);
        if (bodies.length === 1) {
          await released;
          return sseStream([doneFrame({ answer: "orphan answer", conversation_id: heldConversation })]);
        }
        return sseStream([doneFrame({ answer: `answer ${bodies.length}`, conversation_id: "conv-new" })]);
      }),
    );
    return release;
  }

  it("keeps a reset conversation reset when an earlier mount's turn ends after Start new conversation", async () => {
    // A turn still streaming when the dialog closed ends later and must not
    // bring back the conversation the reopened tab has just reset.
    sessionStorage.setItem("herd.assistant.conversationId.res-1", "conv-old");
    const bodies: Record<string, unknown>[] = [];
    const release = holdFirstTurnOnly(bodies, "conv-old");
    const orphanAnswered = vi.fn();
    const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
    ask("asked before closing");
    await waitFor(() => expect(bodies).toHaveLength(1));
    first.unmount();

    renderWithProviders(<ChatHarness />);
    expect(screen.getByText("conv-old")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("assistant-reset"));
    expect(screen.getByText("New conversation will start on send.")).toBeInTheDocument();
    release();
    await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-1")).toBeNull();

    ask("after the reset");
    expect(await screen.findByText("answer 2")).toBeInTheDocument();
    expect(bodies).toEqual([
      { question: "asked before closing", conversation_id: "conv-old" },
      { question: "after the reset" },
    ]);
  });

  it("keeps the conversation a reopened tab started when an earlier mount's turn ends later", async () => {
    const bodies: Record<string, unknown>[] = [];
    const release = holdFirstTurnOnly(bodies, "conv-orphan");
    const orphanAnswered = vi.fn();
    const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
    ask("asked before closing");
    await waitFor(() => expect(bodies).toHaveLength(1));
    first.unmount();

    const second = renderWithProviders(<ChatHarness />);
    ask("asked after reopening");
    expect(await screen.findByText("answer 2")).toBeInTheDocument();
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-1")).toBe("conv-new");
    release();
    await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-1")).toBe("conv-new");

    // The next reopen continues the conversation the reopened tab started.
    second.unmount();
    renderWithProviders(<ChatHarness />);
    expect(screen.getByText("conv-new")).toBeInTheDocument();
    ask("third dialog");
    expect(await screen.findByText("answer 3")).toBeInTheDocument();
    expect(bodies).toEqual([
      { question: "asked before closing" },
      { question: "asked after reopening" },
      { question: "third dialog", conversation_id: "conv-new" },
    ]);
  });

  const KEY = "herd.assistant.conversationId.res-1";

  /**
   * Hold the first turn until the returned release is called; it continues the
   * conversation it was sent with, else starts conv-held, as the server does.
   * A later question that starts with "refuse" is refused before the stream
   * opens (503: an error bubble, no conversation); one that starts with
   * "expire" gets the 404 that names the conversation; any other later
   * question answers at once, continuing its conversation, else starting
   * conv-new.
   */
  function holdFirstTurnServeRest(bodies: Record<string, unknown>[]) {
    let release!: () => void;
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        bodies.push(body);
        const sent = typeof body.conversation_id === "string" ? body.conversation_id : null;
        if (bodies.length === 1) {
          await released;
          return sseStream([
            doneFrame({ answer: "orphan answer", conversation_id: sent ?? "conv-held" }),
          ]);
        }
        if (String(body.question).startsWith("refuse")) {
          return HttpResponse.json({ detail: "AI orchestrator is not configured" }, { status: 503 });
        }
        if (String(body.question).startsWith("expire")) {
          return HttpResponse.json({ detail: "Conversation not found" }, { status: 404 });
        }
        return sseStream([doneFrame({ answer: "own answer", conversation_id: sent ?? "conv-new" })]);
      }),
    );
    return release;
  }

  it("keeps Start new conversation when an earlier mount's turn sent with nothing stored ends after it", async () => {
    // Issue #1740: nothing stored before the reset and nothing stored after it
    // look the same, so the reset itself must leave a mark the turn can see.
    const bodies: Record<string, unknown>[] = [];
    const release = holdFirstTurnServeRest(bodies);
    const orphanAnswered = vi.fn();
    const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
    ask("asked before closing");
    await waitFor(() => expect(bodies).toHaveLength(1));
    first.unmount();

    renderWithProviders(<ChatHarness />);
    // A refusal starts no conversation but gives the thread a message, which
    // is what enables Start new conversation with nothing stored.
    ask("refuse this one");
    expect(await screen.findByText("AI orchestrator is not configured")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("assistant-reset")).toBeEnabled());
    fireEvent.click(screen.getByTestId("assistant-reset"));
    expect(screen.getByText("New conversation will start on send.")).toBeInTheDocument();
    release();
    await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
    expect(sessionStorage.getItem(KEY)).toBeNull();

    ask("after the reset");
    expect(await screen.findByText("own answer")).toBeInTheDocument();
    expect(bodies).toEqual([
      { question: "asked before closing" },
      { question: "refuse this one" },
      { question: "after the reset" },
    ]);
  });

  it("keeps the reset after an expired conversation when an earlier mount's turn ends after it", async () => {
    // The 404 that names the conversation resets it through the same path as
    // Start new conversation, so it marks the reset too.
    const bodies: Record<string, unknown>[] = [];
    const release = holdFirstTurnServeRest(bodies);
    const orphanAnswered = vi.fn();
    const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
    ask("asked before closing");
    await waitFor(() => expect(bodies).toHaveLength(1));
    first.unmount();

    renderWithProviders(<ChatHarness />);
    ask("asked after reopening");
    expect(await screen.findByText("own answer")).toBeInTheDocument();
    expect(sessionStorage.getItem(KEY)).toBe("conv-new");
    ask("expire this conversation");
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Conversation expired; starting a new one"),
    );
    expect(sessionStorage.getItem(KEY)).toBeNull();
    await waitFor(() => expect(screen.getByTestId("assistant-input")).toBeEnabled());
    release();
    await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
    expect(sessionStorage.getItem(KEY)).toBeNull();

    ask("after the expiry");
    await waitFor(() => expect(bodies).toHaveLength(4));
    expect(bodies).toEqual([
      { question: "asked before closing" },
      { question: "asked after reopening" },
      { question: "expire this conversation", conversation_id: "conv-new" },
      { question: "after the expiry" },
    ]);
  });

  it("hands an earlier mount's turn sent with nothing stored to a reopened tab that never reset", async () => {
    const bodies: Record<string, unknown>[] = [];
    const release = holdFirstTurnServeRest(bodies);
    const orphanAnswered = vi.fn();
    const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
    ask("asked before closing");
    await waitFor(() => expect(bodies).toHaveLength(1));
    first.unmount();

    renderWithProviders(<ChatHarness />);
    release();
    await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
    expect(sessionStorage.getItem(KEY)).toBe("conv-held");

    ask("after reopening");
    expect(await screen.findByText("own answer")).toBeInTheDocument();
    expect(bodies).toEqual([
      { question: "asked before closing" },
      { question: "after reopening", conversation_id: "conv-held" },
    ]);
  });

  type Scope = ReturnType<typeof within>;

  /** Ask in one mount and wait until that turn has ended. */
  async function askAndSettle(scope: Scope, question: string, bodies: Record<string, unknown>[]) {
    const before = bodies.length;
    fireEvent.change(scope.getByTestId("assistant-input"), { target: { value: question } });
    fireEvent.click(scope.getByTestId("assistant-send"));
    await waitFor(() => expect(bodies).toHaveLength(before + 1));
    await waitFor(() => expect(scope.getByTestId("assistant-input")).toBeEnabled());
  }

  /** Click Start new conversation in one mount, after a refusal that enables it. */
  async function startNewConversation(scope: Scope, bodies: Record<string, unknown>[]) {
    await askAndSettle(scope, "refuse to enable the reset", bodies);
    fireEvent.click(scope.getByTestId("assistant-reset"));
    expect(scope.getByText("New conversation will start on send.")).toBeInTheDocument();
  }

  describe("a turn sent before a Start new conversation never stores its id after it, whatever was stored and whichever mount is open", () => {
    // The state machine of a turn sent from one mount and ending later:
    // whether a reset had already run before it was sent, x what was stored
    // at send (an id, or nothing), x what another mount of the same
    // reservation did meanwhile, x which mount is open when it ends. The held
    // turn continues the id it was sent with, else starts conv-held; a turn of
    // the other mount continues its id, else starts conv-new. A reset before
    // the send is what tells a mark that only counts from a fresh tab, or one
    // set once, from one every reset changes.
    type Between = "nothing" | "idle" | "started" | "reset" | "reset twice" | "reset then a turn";
    type Open = "sender" | "other" | "none";
    const actions: Record<Between, (scope: Scope, bodies: Record<string, unknown>[]) => Promise<void>> = {
      nothing: async () => {},
      idle: async () => {},
      started: async (scope, bodies) => askAndSettle(scope, "the other mount asks", bodies),
      reset: async (scope, bodies) => startNewConversation(scope, bodies),
      "reset twice": async (scope, bodies) => {
        await startNewConversation(scope, bodies);
        await startNewConversation(scope, bodies);
      },
      "reset then a turn": async (scope, bodies) => {
        await startNewConversation(scope, bodies);
        await askAndSettle(scope, "the other mount asks", bodies);
      },
    };
    // Per stored-at-send and action: what storage holds once the held turn has
    // ended, and what the other mount's next turn sends while it is open.
    const cases: Array<{
      stored: string | null;
      between: Between;
      storedAfter: string | null;
      otherNext: string | null;
    }> = [
      { stored: null, between: "nothing", storedAfter: "conv-held", otherNext: null },
      { stored: null, between: "idle", storedAfter: "conv-held", otherNext: "conv-held" },
      { stored: null, between: "started", storedAfter: "conv-new", otherNext: "conv-new" },
      { stored: null, between: "reset", storedAfter: null, otherNext: null },
      { stored: null, between: "reset twice", storedAfter: null, otherNext: null },
      { stored: null, between: "reset then a turn", storedAfter: "conv-new", otherNext: "conv-new" },
      { stored: "conv-old", between: "nothing", storedAfter: "conv-old", otherNext: null },
      { stored: "conv-old", between: "idle", storedAfter: "conv-old", otherNext: "conv-old" },
      { stored: "conv-old", between: "started", storedAfter: "conv-old", otherNext: "conv-old" },
      { stored: "conv-old", between: "reset", storedAfter: null, otherNext: null },
      { stored: "conv-old", between: "reset twice", storedAfter: null, otherNext: null },
      { stored: "conv-old", between: "reset then a turn", storedAfter: "conv-new", otherNext: "conv-new" },
    ];
    const opens: Open[] = ["sender", "other", "none"];
    // "nothing" means no other mount, so it has none to keep open.
    const combos = [false, true].flatMap((priorReset) =>
      cases.flatMap((c) =>
        opens
          .filter((open) => !(c.between === "nothing" && open === "other"))
          .map((open) => ({
            ...c,
            priorReset,
            open,
            label: `${priorReset ? "reset before send" : "no reset before send"}, stored ${c.stored ?? "nothing"}, ${c.between}, ${open} open at the end`,
          })),
      ),
    );

    it("enumerates all 68 cases", () => {
      expect(combos).toHaveLength(68);
      expect(new Set(combos.map((c) => c.label)).size).toBe(68);
    });

    // A [label, case] pair, so the whole label is the test's name (a "$label"
    // name is cut at 40 characters).
    it.each(combos.map((c) => [c.label, c] as const))("%s", async (label, c) => {
      const { priorReset, stored, between, storedAfter, otherNext, open } = c;
      sessionStorage.clear();
      if (priorReset) {
        // A dialog of the same reservation reset before the held turn was
        // sent; the id stored at send, if any, a turn stored after that reset.
        const refused: Record<string, unknown>[] = [];
        server.use(
          http.post(STREAM_URL, async ({ request }) => {
            refused.push((await request.json()) as Record<string, unknown>);
            return HttpResponse.json({ detail: "AI orchestrator is not configured" }, { status: 503 });
          }),
        );
        const earlier = renderWithProviders(<ChatHarness />);
        await startNewConversation(within(earlier.container), refused);
        earlier.unmount();
      }
      if (stored) sessionStorage.setItem(KEY, stored);
      const bodies: Record<string, unknown>[] = [];
      const release = holdFirstTurnServeRest(bodies);
      const orphanAnswered = vi.fn();
      const sender = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
      const senderScope = within(sender.container);
      fireEvent.change(senderScope.getByTestId("assistant-input"), {
        target: { value: "held turn" },
      });
      fireEvent.click(senderScope.getByTestId("assistant-send"));
      await waitFor(() => expect(bodies).toHaveLength(1));
      if (open !== "sender") sender.unmount();

      const other = between === "nothing" ? null : renderWithProviders(<ChatHarness />);
      if (other) await actions[between](within(other.container), bodies);
      if (other && open !== "other") other.unmount();

      release();
      await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
      expect(sessionStorage.getItem(KEY), label).toBe(storedAfter);

      // The open mount's next turn: the sender takes its turn's id either
      // way; the other mount sends its own id, else the stored one. That turn
      // stores the id it ends with, which a dialog opened afterwards resends.
      let laterSends = storedAfter;
      if (open === "sender") {
        await waitFor(() => expect(senderScope.getByTestId("assistant-input")).toBeEnabled());
        await askAndSettle(senderScope, "next in the sender", bodies);
        expect(bodies[bodies.length - 1].conversation_id, label).toBe(stored ?? "conv-held");
        laterSends = stored ?? "conv-held";
        sender.unmount();
      } else if (open === "other" && other) {
        await askAndSettle(within(other.container), "next in the other mount", bodies);
        expect(bodies[bodies.length - 1].conversation_id, label).toBe(otherNext ?? undefined);
        laterSends = otherNext ?? "conv-new";
        other.unmount();
      }
      const later = renderWithProviders(<ChatHarness />);
      await askAndSettle(within(later.container), "next in a later dialog", bodies);
      expect(bodies[bodies.length - 1].conversation_id, label).toBe(laterSends ?? undefined);
      later.unmount();
    });
  });

  it("keeps one reservation's Start new conversation from blocking another reservation's turn", async () => {
    const bodies: Record<string, unknown>[] = [];
    const release = holdFirstTurnServeRest(bodies);
    server.use(
      http.post("/api/ai/reservations/res-2/assistant/stream", () =>
        HttpResponse.json({ detail: "AI orchestrator is not configured" }, { status: 503 }),
      ),
    );
    const orphanAnswered = vi.fn();
    const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
    ask("asked before closing");
    await waitFor(() => expect(bodies).toHaveLength(1));
    first.unmount();

    renderWithProviders(<AIAssistantTab reservationId="res-2" />);
    ask("refuse on res-2");
    expect(await screen.findByText("AI orchestrator is not configured")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("assistant-reset")).toBeEnabled());
    fireEvent.click(screen.getByTestId("assistant-reset"));
    release();
    await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
    expect(sessionStorage.getItem(KEY)).toBe("conv-held");
    expect(sessionStorage.getItem("herd.assistant.conversationId.res-2")).toBeNull();
  });

  it("keeps the chat working in memory, with no uncaught error, when sessionStorage throws on read, on write, or on both", async () => {
    // What this pins: every read and write of the id and the reset count is
    // guarded, so nothing throws, and the conversation continues from the id
    // the tab holds, with none sent after its reset. It does not exercise the
    // reset count's compare: in these modes every read gives nothing or no
    // write lands, so the count never changes what a turn stores.
    const denied = () => {
      throw new DOMException("storage is unavailable", "SecurityError");
    };
    const modes: Array<{ name: string; read: boolean; write: boolean }> = [
      { name: "read", read: true, write: false },
      { name: "write", read: false, write: true },
      { name: "both", read: true, write: true },
    ];
    // An error a handler throws reaches the window as an uncaught error.
    const uncaught: unknown[] = [];
    const onError = (event: ErrorEvent) => {
      uncaught.push(event.error);
      event.preventDefault();
    };
    for (const { name, read, write } of modes) {
      sessionStorage.clear();
      window.addEventListener("error", onError);
      const spies = [
        ...(read ? [vi.spyOn(Storage.prototype, "getItem").mockImplementation(denied)] : []),
        ...(write
          ? [
              vi.spyOn(Storage.prototype, "setItem").mockImplementation(denied),
              vi.spyOn(Storage.prototype, "removeItem").mockImplementation(denied),
            ]
          : []),
      ];
      try {
        const bodies: Record<string, unknown>[] = [];
        const release = holdFirstTurnServeRest(bodies);
        const orphanAnswered = vi.fn();
        const first = renderWithProviders(<ChatHarness onAnswer={orphanAnswered} />);
        ask("asked before closing");
        await waitFor(() => expect(bodies).toHaveLength(1));
        first.unmount();

        // The reopened tab sees no kept conversation, resets, and the earlier
        // turn's end does not reach it.
        const reopened = renderWithProviders(<ChatHarness />);
        const scope = within(reopened.container);
        expect(scope.getByText("New conversation will start on send."), name).toBeInTheDocument();
        await startNewConversation(scope, bodies);
        release();
        await waitFor(() => expect(orphanAnswered).toHaveBeenCalledWith("orphan answer"));
        await askAndSettle(scope, "after the reset", bodies);
        // The conversation then continues in memory.
        await askAndSettle(scope, "and again", bodies);
        expect(bodies.slice(2), name).toEqual([
          { question: "after the reset" },
          { question: "and again", conversation_id: "conv-new" },
        ]);
        expect(scope.getByText("conv-new"), name).toBeInTheDocument();
        expect(uncaught, name).toEqual([]);
        reopened.unmount();
      } finally {
        window.removeEventListener("error", onError);
        for (const spy of spies) spy.mockRestore();
      }
    }
  });
});
