import { useCallback, useState, type ReactNode } from "react";

/** What was last said, and which saying it was. `text` is null while nothing is said. */
export interface Said {
  id: number;
  text: ReactNode;
}

/**
 * A message about an action that was refused or only partly done, and the way to
 * say it or, with null, take it back. Saying the same words again is a new saying,
 * so `Announcement` puts a new element on the page and a screen reader reads it
 * again.
 */
export function useAnnouncement(): [Said, (text: ReactNode) => void] {
  const [said, setSaid] = useState<Said>({ id: 0, text: null });
  const say = useCallback(
    (text: ReactNode) =>
      setSaid((prev) => (text === null && prev.text === null ? prev : { id: prev.id + 1, text })),
    [],
  );
  return [said, say];
}
