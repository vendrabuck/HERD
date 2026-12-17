import { isolated } from "@/lib/operatorText";
import type { DeviceConfigResult } from "@/types/ai.types";

/**
 * The toast an AI commit shows when a device configuration push did not apply
 * (issue #2066, AI-UI-22): a first line that counts each kind of outcome
 * present, then one line per device, `<role>: <reason>`, so the person can tell
 * which devices to look at and why.
 *
 * A kind of outcome is one entry of `CONFIG_PROBLEM_KINDS`: which results it
 * takes and the clause that counts them. A new kind is one more
 * entry; the first line joins the clauses of the kinds
 * present with `; ` in the table's order, and the device lines follow in the
 * same order.
 *
 * Only `failed` is called failed. A push with no answer (`unknown`) may still be
 * running or may have finished, so its clause says it may have been configured and
 * to check it; a device the commit's time limit left unattempted (`skipped` with an
 * error, AI-COMMIT-20) was not configured, and its clause says so (issue #2042).
 */

export interface ConfigProblemKind {
  /** Whether a result belongs to this kind. */
  matches: (result: DeviceConfigResult) => boolean;
  /** The clause that counts this kind's results, after "Topology created, but ". */
  clause: (count: number) => string;
}

/** `<n> device config` or `<n> device configs`. */
export function deviceConfigs(count: number): string {
  return `${count} device config${count === 1 ? "" : "s"}`;
}

export const CONFIG_PROBLEM_KINDS: readonly ConfigProblemKind[] = [
  {
    matches: (r) => r.status === "failed",
    clause: (n) => `${deviceConfigs(n)} failed to apply`,
  },
  {
    matches: (r) => r.status === "unknown",
    clause: (n) =>
      `${deviceConfigs(n)} got no answer in time and may have been configured, so check ${n === 1 ? "it" : "them"}`,
  },
  {
    matches: (r) => r.status === "skipped" && Boolean(r.error),
    clause: (n) =>
      `${deviceConfigs(n)} ${n === 1 ? "was" : "were"} not attempted before the time limit`,
  },
];

/** The reason a device line shows when its result carries no `error` text. */
export const CONFIG_NO_REASON_TEXT = "no reason given";

/** The most device lines the toast lists before `and <n> more`. */
export const CONFIG_PROBLEM_MAX_LINES = 5;

function reasonOf(result: DeviceConfigResult): string {
  const error = typeof result.error === "string" ? result.error.trim() : "";
  return error || CONFIG_NO_REASON_TEXT;
}

/**
 * The toast text for a commit's config results, or null when no result is a
 * problem (every device applied or had no config). A role and a reason are
 * operator and server text, so each goes through `isolated`; the caller
 * gives the toast `BREAK_ANYWHERE_CLASS`.
 */
export function commitConfigProblemText(results: readonly DeviceConfigResult[]): string | null {
  const clauses: string[] = [];
  const problems: DeviceConfigResult[] = [];
  for (const kind of CONFIG_PROBLEM_KINDS) {
    const matched = results.filter(kind.matches);
    if (matched.length === 0) continue;
    clauses.push(kind.clause(matched.length));
    problems.push(...matched);
  }
  if (problems.length === 0) return null;
  const lines = problems
    .slice(0, CONFIG_PROBLEM_MAX_LINES)
    .map((r) => `${isolated(r.role)}: ${isolated(reasonOf(r))}`);
  const rest = problems.length - lines.length;
  if (rest > 0) lines.push(`and ${rest} more`);
  return [`Topology created, but ${clauses.join("; ")}:`, ...lines].join("\n");
}
