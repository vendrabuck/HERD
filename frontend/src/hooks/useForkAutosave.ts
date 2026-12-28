import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { forkWriteMayBeStored, putForkCanvas } from "@/api/reservations";
import { errorDetail, responseStatus } from "@/lib/errors";
import { canvasSignature, isForkCanvasSuperseded } from "@/lib/forkWriteOrder";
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
  // A Commit ended with no answer that says whether it was stored. Which canvas is
  // stored is then unknown, so the one held now is owed, also when it is edited back to
  // one stored before.
  storedIsUnknown: () => void;
}

// In place of the stored canvas's signature while no answer says which one is stored.
// No canvas has this signature.
const UNKNOWN_STORED = "";

/**
 * `report`, callable when an answer arrives (an async moment, outside any render): always
 * the latest one given, and nothing once the editor is left.
 */
function useWhileMounted<T>(report: ((value: T) => void) | undefined): (value: T) => void {
  const latestRef = useRef<typeof report>(undefined);
  useEffect(() => {
    latestRef.current = report;
  }, [report]);
  useEffect(
    () => () => {
      latestRef.current = undefined;
    },
    [],
  );
  return useCallback((value: T) => latestRef.current?.(value), []);
}

/** The server's sentence for the canvas it refused with 403, or null for another failure. */
function refusalOf(err: unknown, signature: string): { signature: string; text: string } | null {
  if (responseStatus(err) !== 403) return null;
  return { signature, text: errorDetail(err, DRAFT_REFUSED_FALLBACK) };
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

  // The newest PUT's sequence number.
  const putSeqRef = useRef(0);
  const tellValidated = useWhileMounted(onDraftValidated);

  const signature = useMemo(() => canvasSignature(canvas), [canvas]);

  // The last signature we have persisted (or seeded as the baseline), or UNKNOWN_STORED.
  // null means "no baseline yet": autosave stays inert until it is seeded on first enable.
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
  // THE answer to "is there something to send?": the draft the canvas held now is owed as,
  // or null when it is stored, or when nothing may be sent. A draft still on its way, sent
  // after the canvas that is stored, may replace that one, and then only a newer one helps.
  const enabledRef = useRef(false);
  // The draft PUTs with no answer yet, by their sequence numbers.
  const inFlightRef = useRef(new Map<number, Promise<void>>());
  // The newest draft PUT that has been settled, or that a settled Commit came after.
  const settledSeqRef = useRef(0);
  const owedDraft = useCallback(() => {
    const { id, signature: held, canvas: current } = latestRef.current;
    if (!id || !enabledRef.current || lastSavedRef.current === null) return null;
    const newerOut = [...inFlightRef.current.keys()].some((seq) => seq > settledSeqRef.current);
    if (held === lastSavedRef.current && !newerOut) return null;
    return { id, signature: held, canvas: current };
  }, []);
  // Bumped to arm the debounce for a canvas that did not change just now.
  const [owedDrafts, setOwedDrafts] = useState(0);

  // THE way the end of a write changes what is known to be stored: `stored` is the
  // canvas it stored, or UNKNOWN_STORED when no answer says whether it did. `seq` is the
  // draft PUT's own; a Commit has none, and is newer than every draft sent before it ended.
  // A draft settled after a newer write does not say which of the two is stored.
  const settle = useCallback((stored: string, seq?: number) => {
    const late = seq !== undefined && seq <= settledSeqRef.current;
    if (!late) settledSeqRef.current = seq ?? putSeqRef.current;
    lastSavedRef.current = late && stored !== lastSavedRef.current ? UNKNOWN_STORED : stored;
  }, []);
  // Arms the timer of the canvas held now, if it has none left.
  const armOwed = useCallback(() => {
    if (timeoutRef.current === null) setOwedDrafts((n) => n + 1);
  }, []);

  // A canvas that was sent and taken is the baseline. When it is not the canvas held now,
  // that one is still owed (its draft went out, and the answer to an older one came after it).
  const recordStored = useCallback((stored: string, seq?: number) => {
    settle(stored, seq);
    if (latestRef.current.signature !== lastSavedRef.current) armOwed();
  }, [armOwed, settle]);

  // Sends one draft PUT and settles it: the baseline and status on success,
  // the validation callback under the rules above. Shared by the debounce and
  // flush(); the unmount flush stays fire-and-forget.
  const putDraft = useCallback((target: { id: string; signature: string; canvas: CanvasData }) => {
    if (!isSignedInAs(editedAs)) return;
    const seq = ++putSeqRef.current;
    setStatus("saving");
    const settled: Promise<void> = putForkCanvas(target.id, target.canvas)
      .then((result) => {
        recordStored(target.signature, seq);
        setStatus("saved");
        setRefused(null);
        if (seq === putSeqRef.current && target.signature === latestRef.current.signature) {
          tellValidated(result);
        }
      })
      .catch((err: unknown) => {
        if (isForkCanvasSuperseded(err)) {
          // A newer canvas of this page is stored, so this one is not wanted, and nothing
          // is said. The canvas held now, when it is not known to be stored, has a timer or
          // a request of its own, whose answer sets the status.
          if (latestRef.current.signature === lastSavedRef.current) setStatus("saved");
          return;
        }
        if (forkWriteMayBeStored(err)) {
          settle(UNKNOWN_STORED, seq);
          // Edited since it was sent. The same canvas waits for the next edit instead, or
          // it would be sent for as long as no answer comes.
          if (latestRef.current.signature !== target.signature) armOwed();
        }
        setStatus("error");
        setRefused(refusalOf(err, target.signature));
      })
      .finally(() => {
        inFlightRef.current.delete(seq);
      });
    inFlightRef.current.set(seq, settled);
  }, [armOwed, editedAs, recordStored, settle, tellValidated]);

  // Seed the baseline when autosave is enabled and holds none: the first time, and
  // after `forgetBaseline`. Kept while disabled, see the hook's own comment.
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
      // Nothing is owed when it was stored meanwhile, by a Commit of it say.
      const owed = owedDraft();
      if (owed) putDraft(owed);
    }, delay);
    timeoutRef.current = handle;

    return () => {
      clearTimeout(handle);
      if (timeoutRef.current === handle) timeoutRef.current = null;
    };
  }, [signature, enabled, reservationId, delay, owedDraft, putDraft, owedDrafts]);

  // Flush an unsaved draft on unmount (navigate-away). Fire-and-forget: cleanup
  // cannot await, but the loose PUT is idempotent and never appends a version.
  useEffect(() => {
    return () => {
      if (!isSignedInAs(editedAs)) return;
      const owed = owedDraft();
      if (!owed) return;
      void putForkCanvas(owed.id, owed.canvas).catch(() => undefined);
      lastSavedRef.current = owed.signature;
    };
  }, [editedAs, owedDraft]);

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
    const owed = owedDraft();
    if (owed) putDraft(owed);
    return Promise.all(inFlightRef.current.values()).then(() => undefined);
  }, [owedDraft, putDraft]);

  const forgetBaseline = useCallback(() => {
    lastSavedRef.current = null;
  }, []);

  const storedIsUnknown = useCallback(() => {
    if (lastSavedRef.current === null) return;
    settle(UNKNOWN_STORED);
    // A draft on its way may be refused as older than the Commit, and then no answer
    // would settle the status.
    if (inFlightRef.current.size > 0) armOwed();
  }, [armOwed, settle]);

  const refusal = refused !== null && refused.signature === signature ? refused.text : null;

  return { status, refusal, markClean, flush, forgetBaseline, storedIsUnknown };
}
