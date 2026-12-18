/**
 * Why the topology editor's Use AI button is disabled, when `GET /ai/status`
 * answered and does not report `enabled` (AI-UI-1). The button is shown
 * disabled with this reason as its hover text and its accessible description,
 * instead of being left out, so a reader learns the feature exists and how to
 * get it. An admin or superadmin is told how to turn it on; anyone else is told
 * to ask an administrator, who holds the settings.
 *
 * `degraded` (issue #606) means the settings look sufficient but the provider
 * could not be built; the status names only the error class, so the admin text
 * points at the ai-orchestrator log rather than at the settings.
 */

export const AI_OFF_ADMIN_TEXT =
  "AI is not set up. To turn it on, set AI_PROVIDER and AI_API_KEY or AI_BASE_URL " +
  "in .env or on the HERD Configuration page (/config); docs/AI_PROVIDERS.md has the steps.";

export const AI_BROKEN_ADMIN_TEXT =
  "AI is set up but its provider could not start. The ai-orchestrator log says why; " +
  "docs/AI_PROVIDERS.md has the fixes.";

export const AI_OFF_USER_TEXT = "AI is not available here. Ask an administrator to turn it on.";

export function aiUnavailableReason(status: { degraded?: boolean }, isAdmin: boolean): string {
  if (!isAdmin) return AI_OFF_USER_TEXT;
  return status.degraded === true ? AI_BROKEN_ADMIN_TEXT : AI_OFF_ADMIN_TEXT;
}
