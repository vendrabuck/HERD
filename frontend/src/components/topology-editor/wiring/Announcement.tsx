import type { Said } from "./useAnnouncement";

/**
 * A message of the port picker or of a dialog built on it (TOPO-WIRE-10): a live
 * region, read out when it appears, while focus stays where it is.
 */
export function Announcement({ said, testId }: { said: Said; testId?: string }) {
  if (said.text === null) return null;
  return (
    <p key={said.id} role="alert" data-testid={testId} className="text-xs text-red-600 mt-0.5">
      {said.text}
    </p>
  );
}
