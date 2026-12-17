// The toast text of an AI commit whose booking succeeded but whose device
// configuration pushes did not all apply (AI-COMMIT-16, AI-COMMIT-20, issue #2042):
// one clause per kind of outcome, in a fixed order. A push with no answer may still
// be running in execution, and a device the commit's time limit left unattempted was
// not configured, so neither is counted as failed.

const configs = (n: number) => `${n} device config${n === 1 ? "" : "s"}`;

export function commitConfigProblemText(
  failed: number,
  unknown: number,
  notAttempted: number,
): string {
  const clauses: string[] = [];
  if (failed > 0) clauses.push(`${configs(failed)} failed to apply`);
  if (unknown > 0) {
    clauses.push(`${configs(unknown)} got no answer in time and may still be applying`);
  }
  if (notAttempted > 0) {
    clauses.push(
      `${configs(notAttempted)} ${notAttempted === 1 ? "was" : "were"} not attempted before the time limit`,
    );
  }
  return `Topology created, but ${clauses.join("; ")}`;
}
