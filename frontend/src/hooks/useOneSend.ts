import { useCallback, useEffect, useRef } from "react";

/**
 * The write of one dialog or form. `oneSend` runs `send` unless one is still out, a
 * second click before the page has drawn the first included. `isShown` tells `send`,
 * when its answer arrives, whether the dialog that sent it is still on screen: one that
 * was closed meanwhile, or closed and opened again, must not close or change what is
 * open now. The dialog is mounted for one opening only.
 */
export function useOneSend(): (send: (isShown: () => boolean) => Promise<void>) => Promise<void> {
  const shown = useRef(true);
  const out = useRef(false);
  useEffect(() => {
    shown.current = true;
    return () => {
      shown.current = false;
    };
  }, []);
  return useCallback(async (send) => {
    if (out.current) return;
    out.current = true;
    try {
      await send(() => shown.current);
    } finally {
      out.current = false;
    }
  }, []);
}
