/**
 * Values for `<input type="datetime-local">`, which holds a wall-clock time in the
 * viewer's zone with no offset (`YYYY-MM-DDTHH:MM`).
 */

/** `d` as a datetime-local value in the viewer's zone, to the minute. */
export function toLocalInputValue(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    d.getFullYear() +
    "-" +
    pad(d.getMonth() + 1) +
    "-" +
    pad(d.getDate()) +
    "T" +
    pad(d.getHours()) +
    ":" +
    pad(d.getMinutes())
  );
}

/**
 * The AI dialogs' default booking window: from one hour after `now` to five hours
 * after it, as datetime-local values (issue #1948 shares it between the generate and
 * commit dialogs).
 */
export function defaultWindowInputs(now: Date): { start: string; end: string } {
  return {
    start: toLocalInputValue(new Date(now.getTime() + 60 * 60 * 1000)),
    end: toLocalInputValue(new Date(now.getTime() + 5 * 60 * 60 * 1000)),
  };
}
