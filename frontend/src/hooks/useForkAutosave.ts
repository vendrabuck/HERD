import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { putForkCanvas } from "@/api/reservations";
import { errorDetail, responseStatus } from "@/lib/errors";
import { isSignedInAs } from "@/lib/signedInAccount";
import { useAuthStore } from "@/stores/authStore";
import type { ForkCanvasDraftResult } from "@/types/reservation.types";
import type { CanvasData } from "@/types/topology.types";

// The debounced fork-draft autosave interval. A draft PUT is cheap by design
// (loose store, no reconcile, no version append), so we save a couple of seconds
// after edits pause rather than on every keystroke-equivalent canvas mutation.
export const FORK_AUTOSAVE_DELAY_MS = 2000;

export type ForkAutosaveStatus = "idle" | "saving" | "saved" | "error";

// What a draft PUT refused with 403 says when its answer carries no readable detail.
export const DRAFT_REFUSED_FALLBACK = "The draft was refused";

export interface ForkAutosaveController {
  status: ForkAutosaveStatus;
  // The server's sentence for a draft PUT it refused with 403 (an admin's draft of
  // another user's reservation naming a device the owner cannot see, RES-FORK-4),
  // while the canvas it refused is the one on screen; null otherwise. A refusal is
  // not retried by the debounce: the next edit sends the next PUT.
  refusal: string | null;
  // An explicit save stored `sent`, the canvas it carried: that one is the baseline, so
  // it is not sent again as a draft. Never the canvas on screen, which may have been
  // edited since: such an edit is still unsaved, and goes out as any other
  // (issue #2288).
  markClean: (sent: CanvasData) => void;
  // Fire the pending debounced PUT immediately (and cancel its timer) if the
  // canvas has diverged from the last-saved baseline; a no-op otherwise. Call
  // this before anything hijacks the canvas out from under the debounce (a
  // fork-history preview/diff, issue #622 review): the debounce effect's own
  // cleanup only CANCELS a pending PUT when `enabled` flips false, it never
  // sends one, so an edit made just before entering a history view would
  // otherwise sit unsaved until the next real edit re-arms the timer.
  // Settles once every draft PUT this hook sent has been answered, taken or
  // not, and never rejects: a restore waits for it, so no draft can reach the
  // server after the restore and replace what it restored (issue #2241).
  flush: () => Promise<void>;
  // The stored draft was replaced by something other than this canvas (a
  // restore, issue #2241): nothing of the canvas held so far is owed to the
  // server any more, and the canvas shown when autosave is next enabled is the
  // baseline.
  forgetBaseline: () => void;
}

// What the editor writes onto a line by itself after every load, never from a
// user's edit: the page's pathfind effect stores each line's fresh path answer
// (`updateEdgePathStatuses` in the topology store). A line's other data is set
// when the line is drawn or edited.
const EDGE_COMPUTED_FIELDS = ["pathValid", "pathHopCount"] as const;

function edgeContentData(data: unknown): unknown {
  if (typeof data !== "object" || data === null || Array.isArray(data)) return data;
  if (!EDGE_COMPUTED_FIELDS.some((key) => key in data)) return data;
  const { pathValid: _pathValid, pathHopCount: _pathHopCount, ...rest } = data as Record<string, unknown>;
  return rest;
}

// A content-only signature of the canvas: the fields that define the wiring,
// stripped of React Flow's transient per-render churn (selection, drag flags,
// measured dimensions) and of the path answer the editor stores on each line
// after loading (EDGE_COMPUTED_FIELDS). Two canvases with the same signature are
// the same draft, so selection, hover, and the pathfind answer that lands after
// live edit opens never trigger a draft PUT: opening live edit writes nothing.
// A PUT sent for a real edit still carries the canvas whole, path answers
// included.
function canvasSignature(canvas: CanvasData): string {
  const nodes = (canvas.nodes ?? []).map((n) => ({
    id: n.id,
    type: n.type,
    position: n.position,
    data: n.data,
  }));
  const edges = (canvas.edges ?? []).map((e) => ({
    id: e.id,
    source: e.source,
    target: e.target,
    sourceHandle: e.sourceHandle ?? null,
    targetHandle: e.targetHandle ?? null,
    type: e.type,
    data: edgeContentData(e.data),
  }));
  return JSON.stringify({ nodes, edges, selectedEdgeLayer: canvas.selectedEdgeLayer });
}

/**
 * Debounced autosave of a reservation fork's draft canvas (ADR 0006 Decision 6).
 *
 * When enabled, PUTs the canvas to the loose-draft endpoint FORK_AUTOSAVE_DELAY_MS
 * after the last edit, and flushes any unsaved draft on unmount (navigate-away).
 * The freshly loaded canvas is seeded as the baseline the first time autosave is
 * enabled, so loading a fork never counts as an edit.
 *
 * `canvas` is the person's own draft, never a version or diff a history view has put
 * on screen (TOPO-UIFORK-14): the page passes the draft kept for Exit meanwhile.
 * While `enabled` is false nothing is sent, on leaving included, and the baseline is
 * kept, so an edit whose PUT failed is still owed once autosave is enabled again.
 *
 * A draft is an edit of the account signed in when the editor opened, and is
 * sent only while that account is signed in (IAM-UI-19): one still unsent when
 * the account changes is dropped. The editor is mounted anew for each account
 * (`AppLayout` keys the page on it).
 */
export function useForkAutosave(params: {
  reservationId: string | null;
  canvas: CanvasData;
  enabled: boolean;
  delay?: number;
  // Issue #1066: called with a draft PUT's answer (its `invalid_edges` is the
  // server's edge validation of the canvas it stored), but only for the
  // newest PUT this hook sent, only while the canvas on screen is still the
  // one that PUT carried, and never after unmount. An older answer arriving
  // late, or an answer for a canvas since replaced or edited, is dropped:
  // the next PUT will answer for what is on screen.
  onDraftValidated?: (result: ForkCanvasDraftResult) => void;
}): ForkAutosaveController {
  const { reservationId, canvas, enabled, delay = FORK_AUTOSAVE_DELAY_MS, onDraftValidated } =
    params;
  const [status, setStatus] = useState<ForkAutosaveStatus>("idle");
  const [refused, setRefused] = useState<{ signature: string; text: string } | null>(null);
  const [editedAs] = useState(() => useAuthStore.getState().accessToken);

  // The newest PUT's sequence number and the latest callback, both read when
  // a PUT settles (an async moment, outside any render).
  const putSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const onDraftValidatedRef = useRef(onDraftValidated);
  useEffect(() => {
    onDraftValidatedRef.current = onDraftValidated;
  }, [onDraftValidated]);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const signature = useMemo(() => canvasSignature(canvas), [canvas]);

  // The last signature we have persisted (or seeded as the baseline). null means
  // "no baseline yet": autosave stays inert until it is seeded on first enable.
  const lastSavedRef = useRef<string | null>(null);
  // Latest values, mirrored into a ref so the unmount cleanup (a stable closure)
  // can flush the current draft rather than a stale one. Synced in an effect
  // (never during render) so it reflects each committed render.
  const latestRef = useRef<{ id: string | null; signature: string; canvas: CanvasData }>({
    id: reservationId,
    signature,
    canvas,
  });
  useEffect(() => {
    latestRef.current = { id: reservationId, signature, canvas };
  }, [reservationId, signature, canvas]);

  // The pending debounce timer's handle, mirrored outside the effect so flush()
  // (an imperative call, not a render-time effect) can cancel it directly.
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Bumped to arm the debounce for a canvas that did not change just now.
  const [owedDrafts, setOwedDrafts] = useState(0);

  // THE way a canvas that was sent and taken becomes the baseline. When it is not the
  // canvas held now, that one is still owed: its timer is armed again if it has none left
  // (its draft went out, and an older canvas was stored after it).
  const recordStored = useCallback((stored: string) => {
    lastSavedRef.current = stored;
    if (stored !== latestRef.current.signature && timeoutRef.current === null) {
      setOwedDrafts((n) => n + 1);
    }
  }, []);

  // Sends one draft PUT and settles it: the baseline and status on success,
  // the validation callback under the rules above. Shared by the debounce and
  // flush(); the unmount flush stays fire-and-forget.
  const inFlightRef = useRef(new Set<Promise<void>>());
  const putDraft = useCallback((target: { id: string; signature: string; canvas: CanvasData }) => {
    if (!isSignedInAs(editedAs)) return;
    const seq = ++putSeqRef.current;
    setStatus("saving");
    const settled: Promise<void> = putForkCanvas(target.id, target.canvas)
      .then((result) => {
        recordStored(target.signature);
        setStatus("saved");
        setRefused(null);
        if (
          mountedRef.current &&
          seq === putSeqRef.current &&
          target.signature === latestRef.current.signature
        ) {
          onDraftValidatedRef.current?.(result);
        }
      })
      .catch((err: unknown) => {
        setStatus("error");
        setRefused(
          responseStatus(err) === 403
            ? { signature: target.signature, text: errorDetail(err, DRAFT_REFUSED_FALLBACK) }
            : null,
        );
      })
      .finally(() => {
        inFlightRef.current.delete(settled);
      });
    inFlightRef.current.add(settled);
  }, [editedAs, recordStored]);

  // Seed the baseline when autosave is enabled and holds none: the first time, and
  // after `forgetBaseline`. Kept while disabled, see the hook's own comment.
  const enabledRef = useRef(false);
  useEffect(() => {
    enabledRef.current = enabled;
    if (enabled && lastSavedRef.current === null) {
      lastSavedRef.current = signature;
      setStatus("idle");
    }
  }, [enabled, signature]);

  // Debounced draft PUT. Every canvas change reschedules the timer; it fires only
  // after `delay` ms of quiet, PUTting the latest canvas.
  useEffect(() => {
    if (!enabled || !reservationId) return;
    if (lastSavedRef.current === null) return; // baseline not seeded yet
    if (signature === lastSavedRef.current) {
      // No unsaved change: the canvas is back to the stored draft (say, the refused
      // device was removed), so a failed PUT no longer stands.
      setStatus((current) => (current === "error" ? "saved" : current));
      return;
    }

    const handle = setTimeout(() => {
      timeoutRef.current = null;
      const target = latestRef.current;
      // Stored meanwhile, by a Commit of it say: nothing is owed.
      if (!target.id || target.signature === lastSavedRef.current) return;
      putDraft({ id: target.id, signature: target.signature, canvas: target.canvas });
    }, delay);
    timeoutRef.current = handle;

    return () => {
      clearTimeout(handle);
      if (timeoutRef.current === handle) timeoutRef.current = null;
    };
  }, [signature, enabled, reservationId, delay, putDraft, owedDrafts]);

  // Flush an unsaved draft on unmount (navigate-away). Fire-and-forget: cleanup
  // cannot await, but the loose PUT is idempotent and never appends a version.
  useEffect(() => {
    return () => {
      if (!isSignedInAs(editedAs)) return;
      const target = latestRef.current;
      if (!target.id || !enabledRef.current) return;
      if (lastSavedRef.current === null) return;
      if (target.signature === lastSavedRef.current) return;
      void putForkCanvas(target.id, target.canvas).catch(() => undefined);
      lastSavedRef.current = target.signature;
    };
  }, [editedAs]);

  const markClean = (sent: CanvasData) => {
    if (!enabledRef.current) return;
    recordStored(canvasSignature(sent));
    setStatus("saved");
  };

  const flush = useCallback(() => {
    if (timeoutRef.current !== null) {
      clearTimeout(timeoutRef.current);
      timeoutRef.current = null;
    }
    const target = latestRef.current;
    if (
      target.id &&
      enabledRef.current &&
      lastSavedRef.current !== null && // no baseline seeded: nothing to flush
      target.signature !== lastSavedRef.current
    ) {
      putDraft({ id: target.id, signature: target.signature, canvas: target.canvas });
    }
    return Promise.all(inFlightRef.current).then(() => undefined);
  }, [putDraft]);

  const forgetBaseline = useCallback(() => {
    lastSavedRef.current = null;
  }, []);

  const refusal = refused !== null && refused.signature === signature ? refused.text : null;

  return { status, refusal, markClean, flush, forgetBaseline };
}
