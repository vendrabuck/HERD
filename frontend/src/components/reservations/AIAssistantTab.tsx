// The reservation assistant: a multi-turn chat that streams each answer over
// SSE. It is the only assistant UI (issue #1338 removed the single-shot form and
// its build flag). The tab owns the conversation state internally; the parent
// modal only receives the latest answer and any pending_apply, so the
// AIApplyConfirmModal can mount with the plan text when the model schedules a
// dry-run.
import { useCallback, useEffect, useRef, useState } from "react";
import toast from "react-hot-toast";
import {
  AssistantStreamError,
  streamReservationAssistant,
  type AssistantStreamEvent,
} from "@/api/ai";
import type { ChatMessage, PendingApply } from "@/types/ai.types";
import { DAILY_AI_LIMIT_TEXT, detailText } from "@/lib/errors";

const MAX_QUESTION_LENGTH = 4000;

interface Props {
  reservationId: string;
  // Whether the tab is the one shown. The parent keeps the chat mounted, hidden,
  // while another tab is active; showing it again scrolls to the latest message.
  active?: boolean;
  setPendingApply?: (p: PendingApply | null) => void;
  // The latest answer's text, which the parent shows as the plan in the
  // apply confirmation modal.
  setAnswer?: (a: string) => void;
}

function sessionStorageKey(reservationId: string): string {
  return `herd.assistant.conversationId.${reservationId}`;
}

function storedConversationId(reservationId: string): string | null {
  try {
    return sessionStorage.getItem(sessionStorageKey(reservationId));
  } catch {
    return null;
  }
}

// The reservation's reset count: how many times a reset (Start new
// conversation, or the expired-conversation reset) has run for it in this
// browser tab. A reset only adds to it, so a turn that read it at send time
// sees any reset since, however many, even when the stored id is the same
// (nothing) before and after.
function resetCountKey(reservationId: string): string {
  return `herd.assistant.resetCount.${reservationId}`;
}

function storedResetCount(reservationId: string): string | null {
  try {
    return sessionStorage.getItem(resetCountKey(reservationId));
  } catch {
    return null;
  }
}

function markReset(reservationId: string): void {
  try {
    const count = Number.parseInt(sessionStorage.getItem(resetCountKey(reservationId)) ?? "0", 10);
    sessionStorage.setItem(
      resetCountKey(reservationId),
      String((Number.isSafeInteger(count) && count >= 0 ? count : 0) + 1),
    );
  } catch {
    // sessionStorage may be unavailable; the reset still holds in-memory.
  }
}

function makeLocalId(): string {
  // Local-only id for React keys on chat bubbles; not the backend message id.
  return `m_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
}

export function AIAssistantTab({
  reservationId,
  active = true,
  setPendingApply,
  setAnswer,
}: Props) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  // The assistant answer streams in: isStreaming gates the input, statusText
  // shows the current "analyzing" / "running tools" phase, and streamingText
  // is the partial answer growing token by token in a live bubble.
  const [isStreaming, setIsStreaming] = useState(false);
  const [statusText, setStatusText] = useState<string>("");
  const [streamingText, setStreamingText] = useState<string>("");
  const [conversationId, setConversationId] = useState<string | null>(() =>
    storedConversationId(reservationId),
  );
  // One turn at a time: the input is disabled while a turn streams, and this
  // ref refuses a second submit (an Enter that reaches the handler anyway)
  // before React has re-rendered.
  const turnInFlight = useRef(false);
  const threadRef = useRef<HTMLDivElement>(null);

  // Auto-scroll the thread to the bottom as messages and streamed text grow,
  // and when the tab is shown again: a browser drops the scroll offset of an
  // element under display:none and ignores a scrollTop write there.
  useEffect(() => {
    const el = threadRef.current;
    if (el && active) {
      el.scrollTop = el.scrollHeight;
    }
  }, [active, messages.length, isStreaming, streamingText, statusText]);

  const persistConversationId = useCallback(
    (id: string | null) => {
      try {
        if (id) {
          sessionStorage.setItem(sessionStorageKey(reservationId), id);
        } else {
          sessionStorage.removeItem(sessionStorageKey(reservationId));
        }
      } catch {
        // sessionStorage may be unavailable (e.g. private browsing); the
        // conversation still works in-memory for the lifetime of the modal.
      }
    },
    [reservationId],
  );

  const resetConversation = useCallback(() => {
    setMessages([]);
    setConversationId(null);
    setInput("");
    markReset(reservationId);
    persistConversationId(null);
  }, [persistConversationId, reservationId]);

  const pushErrorBubble = useCallback((errorText: string) => {
    toast.error(errorText);
    setMessages((prev) => [
      ...prev,
      { id: makeLocalId(), role: "assistant", text: "", errorText },
    ]);
  }, []);

  const handleSubmit = async () => {
    if (turnInFlight.current) return;
    const trimmed = input.trim();
    if (!trimmed) {
      toast.error("Enter a question first");
      return;
    }
    turnInFlight.current = true;
    // The id this tab holds, else the one stored for the reservation: a turn
    // that was still streaming when the dialog closed stores its id when it
    // ends, after a reopened tab read storage.
    const storedAtSend = storedConversationId(reservationId);
    const resetCountAtSend = storedResetCount(reservationId);
    const sendConversationId = conversationId ?? storedAtSend;
    const userMsg: ChatMessage = {
      id: makeLocalId(),
      role: "user",
      text: trimmed,
    };
    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setIsStreaming(true);
    setStatusText("");
    setStreamingText("");

    // Accumulate streamed tokens here; an interim status (a tool turn's
    // pre-tool narration) resets it so only the final answer's text remains.
    let accumulated = "";

    const onEvent = (ev: AssistantStreamEvent) => {
      if (ev.type === "status") {
        if (ev.interim) {
          // Discard provisional tokens streamed before a tool turn.
          accumulated = "";
          setStreamingText("");
        }
        // A frame's fields are untrusted JSON: only string tool names are shown.
        const tools = Array.isArray(ev.tools)
          ? ev.tools.filter((tool): tool is string => typeof tool === "string")
          : [];
        setStatusText(tools.length > 0 ? `Running ${tools.join(", ")}` : "Analyzing");
      } else if (ev.type === "token") {
        accumulated += ev.text;
        setStreamingText(accumulated);
      } else if (ev.type === "done") {
        const result = ev.result;
        const newConvId = result.conversation_id ?? null;
        if (newConvId) {
          setConversationId(newConvId);
          // Compare and set: store the id only while storage still holds the
          // id and the reset count it held when this turn was sent. A turn
          // that outlived its dialog then cannot undo a reset a reopened tab
          // made since, whether or not an id was stored when it was sent, or
          // replace a conversation that tab has started since.
          if (
            storedConversationId(reservationId) === storedAtSend &&
            storedResetCount(reservationId) === resetCountAtSend
          ) {
            persistConversationId(newConvId);
          }
        }
        setMessages((prev) => [
          ...prev,
          {
            id: makeLocalId(),
            role: "assistant",
            text: result.answer,
            toolCalls: result.tool_calls,
            toolIterations: result.tool_iterations,
            pendingApply: result.pending_apply ?? null,
          },
        ]);
        // Bridge the answer and pending_apply the parent modal reads for
        // AIApplyConfirmModal; the chat owns its own message list.
        setAnswer?.(result.answer);
        setPendingApply?.(result.pending_apply ?? null);
      } else if (ev.type === "error") {
        // A failure after the stream opened (timeout or LLM failure).
        // The frame's message is untrusted JSON: the same normalizer as an
        // HTTP error detail, so a non-string never reaches the bubble (#1314).
        pushErrorBubble(detailText(ev.message, "Assistant failed"));
      }
    };

    try {
      await streamReservationAssistant(reservationId, trimmed, sendConversationId, onEvent);
    } catch (err) {
      // Pre-stream failure (the request never opened a stream): map the HTTP
      // status to a sentence for the error bubble and the toast.
      let errorText = "Failed to ask the assistant";
      if (err instanceof AssistantStreamError) {
        const { status, detail } = err;
        if (status === 503) {
          // Issue #2337: the server says which 503 it is (no provider, a failed
          // read); one with no usable detail came from something before it.
          errorText = detail || "The assistant could not be reached; try again";
        } else if (status === 404 && detail?.toLowerCase().includes("conversation")) {
          // Conversation expired or never existed; reset and start fresh.
          errorText = "Conversation expired; starting a new one";
          resetConversation();
        } else if (status === 404) {
          errorText = "Reservation not found";
        } else if (status === 429) {
          errorText = detail || DAILY_AI_LIMIT_TEXT;
        } else if (status === 422) {
          errorText = detail || "Question was rejected";
        } else if (status === 504) {
          errorText = "Assistant timed out; try again";
        } else if (status === 502) {
          errorText = detail || "Assistant failed";
        }
      }
      pushErrorBubble(errorText);
    } finally {
      turnInFlight.current = false;
      setIsStreaming(false);
      setStatusText("");
      setStreamingText("");
    }
  };

  // The id the next turn sends, as handleSubmit picks it, for the label under
  // the input and the reset button. Storage is read at each render, so an id
  // an earlier mount's turn stored after this tab mounted shows at the next
  // render (a keystroke, or the tab being shown).
  const nextConversationId = conversationId ?? storedConversationId(reservationId);

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // Enter sends, Shift+Enter inserts a newline. Standard chat convention.
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void handleSubmit();
    }
  };

  return (
    <div className="flex flex-col h-[28rem] text-sm">
      <div
        ref={threadRef}
        className="flex-1 min-h-0 overflow-y-auto space-y-3 pr-1"
        data-testid="assistant-thread"
      >
        {messages.length === 0 && !isStreaming && (
          <div className="text-gray-400 italic">
            Ask anything about this reservation. The assistant will use only
            this reservation's data.
          </div>
        )}
        {messages.map((m) => (
          <ChatBubble key={m.id} message={m} />
        ))}
        {isStreaming && (
          <div className="flex justify-start" data-testid="assistant-streaming">
            <div className="space-y-1">
              {statusText && (
                <div
                  className="text-xs text-gray-400 italic ml-1"
                  data-testid="assistant-status"
                >
                  {statusText}...
                </div>
              )}
              {streamingText ? (
                <div className="max-w-[80%] bg-gray-50 border border-gray-200 text-gray-800 px-3 py-2 rounded-lg whitespace-pre-wrap">
                  {streamingText}
                  <span className="inline-block w-1.5 h-3.5 ml-0.5 bg-gray-400 animate-pulse align-middle" />
                </div>
              ) : (
                !statusText && (
                  <div className="text-gray-400 italic" data-testid="assistant-pending">
                    Waiting for the assistant...
                  </div>
                )
              )}
            </div>
          </div>
        )}
      </div>

      <div className="mt-3 border-t border-gray-200 pt-2 space-y-2">
        <textarea
          value={input}
          onChange={(e) => setInput(e.target.value.slice(0, MAX_QUESTION_LENGTH))}
          onKeyDown={onKeyDown}
          aria-label="Question"
          placeholder="Type your question. Enter to send, Shift+Enter for a new line."
          rows={2}
          className="w-full text-sm px-2 py-1.5 border border-gray-300 rounded focus:outline-none focus:ring-1 focus:ring-gray-900"
          disabled={isStreaming}
          data-testid="assistant-input"
        />
        <div className="flex items-center justify-between text-xs">
          <div className="text-gray-400">
            {nextConversationId ? (
              <span>
                Conversation:{" "}
                <span className="font-mono">{nextConversationId.slice(0, 8)}</span>
              </span>
            ) : (
              <span>New conversation will start on send.</span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <span className="text-gray-400">
              {input.length} / {MAX_QUESTION_LENGTH}
            </span>
            <button
              type="button"
              onClick={resetConversation}
              disabled={isStreaming || (!nextConversationId && messages.length === 0)}
              className="text-xs px-2 py-1 rounded border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              data-testid="assistant-reset"
            >
              Start new conversation
            </button>
            <button
              type="button"
              onClick={handleSubmit}
              disabled={isStreaming || !input.trim()}
              className="text-sm px-3 py-1.5 rounded bg-gray-900 text-white hover:bg-gray-800 disabled:opacity-50"
              data-testid="assistant-send"
            >
              {isStreaming ? "Asking..." : "Send"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function ChatBubble({ message }: { message: ChatMessage }) {
  const isUser = message.role === "user";
  const containerClass = isUser ? "flex justify-end" : "flex justify-start";
  const bubbleClass = isUser
    ? "max-w-[80%] bg-gray-900 text-white px-3 py-2 rounded-lg whitespace-pre-wrap"
    : "max-w-[80%] bg-gray-50 border border-gray-200 text-gray-800 px-3 py-2 rounded-lg whitespace-pre-wrap";

  return (
    <div className={containerClass} data-testid={`bubble-${message.role}`}>
      <div className="space-y-2">
        <div className={bubbleClass}>
          {message.errorText ? (
            <span className="italic text-red-700">{message.errorText}</span>
          ) : (
            message.text
          )}
        </div>
        {message.toolCalls && message.toolCalls.length > 0 && (
          <details className="text-xs ml-1">
            <summary className="cursor-pointer text-gray-500 hover:text-gray-700 select-none">
              Tool calls ({message.toolCalls.length})
              {message.toolIterations !== undefined && (
                <span className="ml-2 bg-gray-200 text-gray-700 px-1.5 py-0.5 rounded">
                  {message.toolIterations}{" "}
                  {message.toolIterations === 1 ? "iteration" : "iterations"}
                </span>
              )}
            </summary>
            <ul className="mt-2 space-y-2">
              {message.toolCalls.map((tc, idx) => (
                <li
                  key={idx}
                  className="border border-gray-200 rounded p-2 bg-gray-50"
                >
                  <div className="flex justify-between items-baseline">
                    <span className="font-mono text-xs text-gray-800">{tc.name}</span>
                    <span className="text-xs text-gray-500">{tc.duration_ms}ms</span>
                  </div>
                  <pre className="mt-1 text-xs font-mono text-gray-600 whitespace-pre-wrap break-all">
                    {tc.arguments_summary}
                  </pre>
                  {tc.error && (
                    <div className="mt-1 text-xs text-red-800 bg-red-50 border border-red-200 rounded p-1.5">
                      {tc.error}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          </details>
        )}
      </div>
    </div>
  );
}
