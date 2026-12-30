import { useCallback, useEffect, useRef, useState } from "react";
import type { Connection } from "@/types/connection.types";

/** The read of the cables after a create with no usable answer; `retrying` after a failed one. */
type ReadAgain =
  | { state: "reading" | "read" }
  | { state: "failed"; error: unknown; retrying: boolean };

/**
 * What a form that creates cables does after a create with no usable answer (issue
 * #2574): it reads the cables of one end again, and `isUnread` holds its button until
 * they were read, so the same cable is never sent twice unseen. A failed read says
 * nothing about what is stored, so it holds the button too, and `retry` reads again.
 * `onRead` gets the cables; it is not called for a read that `forget` or a later
 * `readAgain` replaced, or that ends after the form is gone.
 */
export function useCablesReadAgain(read: (deviceId: string) => Promise<Connection[]>) {
  const [lost, setLost] = useState<ReadAgain | null>(null);
  const awaited = useRef<object | null>(null);
  const last = useRef<{ deviceId: string; onRead: (cables: Connection[]) => void } | null>(null);
  useEffect(
    () => () => {
      awaited.current = null;
    },
    [],
  );

  const readAgain = useCallback(
    async (deviceId: string, onRead: (cables: Connection[]) => void) => {
      const own = {};
      awaited.current = own;
      last.current = { deviceId, onRead };
      // A failed read stays said while it is tried again, so Retry keeps its focus.
      setLost((now) => (now?.state === "failed" ? { ...now, retrying: true } : { state: "reading" }));
      try {
        const cables = await read(deviceId);
        if (awaited.current !== own) return;
        setLost({ state: "read" });
        onRead(cables);
      } catch (error) {
        if (awaited.current === own) setLost({ state: "failed", error, retrying: false });
      }
    },
    [read],
  );
  const retry = useCallback(() => {
    if (last.current) void readAgain(last.current.deviceId, last.current.onRead);
  }, [readAgain]);
  const forget = useCallback(() => {
    awaited.current = null;
    last.current = null;
    setLost(null);
  }, []);

  return {
    readAgain,
    retry,
    forget,
    isUnread: lost !== null && lost.state !== "read",
    failure: lost?.state === "failed" ? lost : null,
  };
}
