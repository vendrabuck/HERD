import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAuthStore } from "@/stores/authStore";
import { dropped, forTheAccountSignedIn, isSignedInAs } from "@/lib/signedInAccount";
import { MODEL_LIMIT_MS } from "./boundWrites";
import apiClient, { freshTokenOfSameAccount } from "./client";
import { readAgainWithoutWaiting } from "./readAgain";
import { dailyAiLimitText, detailText } from "@/lib/errors";
import type {
  AICommitRequest,
  AICommitResponse,
  AIGenerateRequest,
  AIGenerateResponse,
  AIStatusResponse,
  AssistantResponse,
  IdentitySuggestion,
  SuggestIdentityRequest,
} from "@/types/ai.types";
import type { PurposeClassification, PurposePreviewRequest } from "@/types/reservation.types";

async function generateTopology(req: AIGenerateRequest): Promise<AIGenerateResponse> {
  const formData = new FormData();
  formData.append("prompt", req.prompt);
  for (const file of req.files ?? []) {
    formData.append("files", file);
  }
  if (req.start_time !== undefined && req.end_time !== undefined) {
    formData.append("start_time", req.start_time);
    formData.append("end_time", req.end_time);
  }
  const resp = await apiClient.post<AIGenerateResponse>("/ai/generate", formData, {
    headers: { "Content-Type": "multipart/form-data" },
    limitMs: MODEL_LIMIT_MS,
  });
  return resp.data;
}

async function commitProposal(req: AICommitRequest): Promise<AICommitResponse> {
  const resp = await apiClient.post<AICommitResponse>("/ai/commit", req, {
    // It pushes a configuration to each device of the proposal, one after another.
    limitMs: MODEL_LIMIT_MS,
  });
  return resp.data;
}

async function fetchAIStatus(): Promise<AIStatusResponse> {
  const resp = await apiClient.get<AIStatusResponse>("/ai/status");
  // An answer that does not say whether AI is on is no answer: read as "off", it would hide AI.
  if (typeof resp.data?.enabled !== "boolean") throw new Error("The AI status answer could not be read");
  return resp.data;
}

export function useAIStatus(options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: ["ai", "status"],
    queryFn: fetchAIStatus,
    enabled: options?.enabled ?? true,
    staleTime: 5 * 60 * 1000,
  });
}

export function useAIGenerate() {
  return useMutation({
    mutationFn: generateTopology,
  });
}

export function useAICommit() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: commitProposal,
    // After a failure too (issue #2220): a commit that ends in an error may have
    // booked a reservation or left a topology, and its message sends the person to
    // the Reservations page.
    onSettled: () => {
      readAgainWithoutWaiting(queryClient, { queryKey: ["topologies"] });
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
  });
}

// SSE events emitted by POST /ai/reservations/{id}/assistant/stream. Mirrors the
// backend's status/token/done/error frames (see docs/AI_ASSISTANT.md).
export interface AssistantStatusEvent {
  type: "status";
  message: string;
  tools: string[];
  interim: boolean;
}
export interface AssistantTokenEvent {
  type: "token";
  text: string;
}
export interface AssistantDoneEvent {
  type: "done";
  result: AssistantResponse;
}
export interface AssistantErrorEvent {
  type: "error";
  message: string;
}
export type AssistantStreamEvent =
  | AssistantStatusEvent
  | AssistantTokenEvent
  | AssistantDoneEvent
  | AssistantErrorEvent;

/**
 * Stream the reservation assistant over SSE, invoking onEvent per frame.
 *
 * Uses fetch + a ReadableStream reader (axios buffers, so it cannot stream), with
 * the same access token and /api base as apiClient. A 401 before the stream opens
 * gets what apiClient gives any request: the client's single-flight refresh
 * (`freshTokenOfSameAccount`), then ONE retry with the new token. A refresh that fails
 * ends as it does for every other call (a refused refresh signs the session out;
 * any other failure keeps the tokens), and the turn fails with the 401; a second
 * 401 fails the turn with no further refresh. Any other pre-stream non-2xx
 * (503/404/422/429...) is thrown as an AssistantStreamError carrying the status
 * and the normalized detail, for the caller to map. Pass an AbortSignal to
 * cancel an in-flight stream.
 *
 * The turn belongs to the account that asked, by the client's rule (IAM-UI-2):
 * it is retried with that account's token only, and once another account, or
 * nobody, is signed in the stream is closed, no further frame is passed on, and
 * the turn is dropped.
 */
async function streamReservationAssistant(
  reservationId: string,
  question: string,
  conversationId: string | null | undefined,
  onEvent: (event: AssistantStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const body: { question: string; conversation_id?: string } = { question };
  if (conversationId) {
    body.conversation_id = conversationId;
  }
  const send = (token: string | null) =>
    fetch(`/api/ai/reservations/${reservationId}/assistant/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(body),
      signal,
    });

  const sentAs = useAuthStore.getState().accessToken;
  let resp = await forTheAccountSignedIn(() => send(sentAs));
  if (resp.status === 401) {
    const refused = resp;
    const unauthorized = await forTheAccountSignedIn(() => streamSetupError(refused));
    if (sentAs === null) throw unauthorized;
    let retryToken: string;
    try {
      retryToken = await freshTokenOfSameAccount(sentAs, unauthorized);
    } catch {
      throw unauthorized;
    }
    resp = await forTheAccountSignedIn(() => send(retryToken));
  }

  if (!resp.ok || !resp.body) {
    // Setup failure before the stream opened (auth/config/quota/validation).
    const failed = resp;
    throw await forTheAccountSignedIn(() => streamSetupError(failed));
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  // The stream is closed as soon as the account changes, not at the next frame.
  const stopWatching = useAuthStore.subscribe(() => {
    if (!isSignedInAs(sentAs)) void reader.cancel().catch(() => undefined);
  });

  try {
    // Parse SSE frames: events are separated by a blank line; each frame has an
    // `event:` line and a `data:` line. Accumulate across chunk boundaries.
    while (true) {
      const { done, value } = await reader.read();
      if (!isSignedInAs(sentAs)) break;
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      let sep: number;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const parsed = parseSseFrame(frame);
        if (parsed) onEvent(parsed);
      }
    }
  } catch (error) {
    if (isSignedInAs(sentAs)) throw error;
  } finally {
    stopWatching();
  }
  return dropped();
}

/** A shaped error (status and detail) for a stream that never opened. */
async function streamSetupError(resp: Response): Promise<AssistantStreamError> {
  let detail: string | undefined;
  try {
    // The same normalizer as the axios paths (issue #1314): a non-blank string
    // or a validation list becomes its readable text. For any other detail, a
    // 429 gets the daily limit's sentence (#2338); every other status leaves
    // it undefined.
    const raw: unknown = (await resp.json())?.detail;
    detail = (resp.status === 429 ? dailyAiLimitText(raw) : detailText(raw, "")) || undefined;
  } catch {
    // non-JSON body; leave detail undefined
  }
  return new AssistantStreamError(resp.status, detail);
}

export class AssistantStreamError extends Error {
  status: number;
  detail?: string;
  constructor(status: number, detail?: string) {
    super(detail ?? `Assistant stream failed (${status})`);
    this.name = "AssistantStreamError";
    this.status = status;
    this.detail = detail;
  }
}

function parseSseFrame(frame: string): AssistantStreamEvent | null {
  let event = "";
  let data = "";
  for (const line of frame.split("\n")) {
    if (line.startsWith("event: ")) event = line.slice(7);
    else if (line.startsWith("data: ")) data = line.slice(6);
  }
  if (!event || !data) return null;
  try {
    const payload = JSON.parse(data);
    if (event === "status")
      return {
        type: "status",
        message: payload.message,
        tools: payload.tools ?? [],
        interim: payload.interim ?? false,
      };
    if (event === "token") return { type: "token", text: payload.text };
    if (event === "done") return { type: "done", result: payload };
    if (event === "error") return { type: "error", message: payload.message };
  } catch {
    return null;
  }
  return null;
}

export { streamReservationAssistant };

async function suggestTemplateIdentity(
  req: SuggestIdentityRequest,
): Promise<IdentitySuggestion> {
  const resp = await apiClient.post<IdentitySuggestion>(
    "/ai/templates/suggest-identity",
    req,
    { limitMs: MODEL_LIMIT_MS },
  );
  return resp.data;
}

export function useSuggestTemplateIdentity() {
  return useMutation({
    mutationFn: suggestTemplateIdentity,
  });
}

// --- Lab purpose classification, creation pass (issue #646 phase 2, ADR 0013
// point 8) -------------------------------------------------------------
// Interactive preview called from the create-reservation modal. Gated on
// useAIStatus().purpose_classification; the caller (hooks/usePurposeSuggestion)
// owns debouncing, in-flight cancellation, and silent-failure handling, so
// this stays a plain signal-aware POST rather than a useMutation: a mutation
// hook's own pending/error state does not compose with "one in flight, cancel
// the rest" the way a caller-supplied AbortSignal does.
export async function classifyPurposePreview(
  body: PurposePreviewRequest,
  signal?: AbortSignal,
): Promise<PurposeClassification> {
  const resp = await apiClient.post<PurposeClassification>(
    "/ai/classify-purpose/preview",
    body,
    { signal, limitMs: MODEL_LIMIT_MS },
  );
  return resp.data;
}
