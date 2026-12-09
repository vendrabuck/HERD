/**
 * The holder's long-running test declaration (issue #1943, RES-LONGRUN-7): the
 * note's bound and the state line the detail modal shows.
 */

/** The most characters a long-running note holds (the backend's column and request bound). */
export const LONG_RUNNING_NOTE_MAX_LENGTH = 200;

/** The state line a declared reservation shows: when it was first declared, in local time. */
export function longRunningDeclaredText(declaredAt: string): string {
  return `Long-running test declared ${new Date(declaredAt).toLocaleString()}`;
}
