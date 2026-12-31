import { cn } from "@/lib/cn";
import { ownValue } from "@/lib/ownValue";

/**
 * Single source of truth for status-badge color tokens. Keyed by the backend
 * enum string, value is the pale -100 background + saturated -700/800 text pair
 * the design system prescribes. Centralizes maps that were previously duplicated
 * in InventoryPage, ReservationsPage, and DeviceHealthBadge.
 *
 * Tokens are preserved verbatim from those call sites so existing tests that
 * assert on the class strings (DeviceHealthBadge.test.tsx) keep passing.
 */
const STATUS_COLORS: Record<string, string> = {
  // Device status (inventory)
  AVAILABLE: "bg-green-100 text-green-800",
  RESERVED: "bg-yellow-100 text-yellow-800",
  OFFLINE: "bg-gray-100 text-gray-600",
  MAINTENANCE: "bg-red-100 text-red-700",

  // Reservation lifecycle
  ACTIVE: "bg-green-100 text-green-800",
  PENDING: "bg-yellow-100 text-yellow-800",
  PENDING_PROVISION: "bg-amber-100 text-amber-800",
  COMPLETED: "bg-gray-100 text-gray-600",
  CANCELLED: "bg-red-100 text-red-700",
  FAILED: "bg-red-200 text-red-900",

  // Device health
  HEALTHY: "bg-green-100 text-green-800",
  DEGRADED: "bg-yellow-100 text-yellow-800",
  UNREACHABLE: "bg-red-100 text-red-800",
  UNKNOWN: "bg-gray-100 text-gray-600",

  // LDAP sync run status (ADR 0011 phase 6). Lowercase keys: unlike the
  // enums above, ldap_sync_runs.status is stored lowercase by the backend
  // (services/auth/app/services/ldap_sync_service.py), so the badge is
  // rendered verbatim rather than upper-cased.
  success: "bg-green-100 text-green-800",
  partial: "bg-yellow-100 text-yellow-800",
  aborted: "bg-amber-100 text-amber-800",
  failed: "bg-red-100 text-red-800",
  running: "bg-gray-100 text-gray-600",

  // API token state (issue #1330), derived on the client by apiTokenStatus in
  // lib/apiTokens.ts, so the keys carry a prefix and the page passes a label.
  TOKEN_ACTIVE: "bg-green-100 text-green-800",
  TOKEN_EXPIRED: "bg-amber-100 text-amber-800",
  TOKEN_REVOKED: "bg-gray-100 text-gray-600",

  // Webhook subscription state (issue #1330), from its is_active flag, so the
  // keys carry a prefix and the page passes a label.
  WEBHOOK_ACTIVE: "bg-green-100 text-green-800",
  WEBHOOK_PAUSED: "bg-gray-100 text-gray-600",
  // From its delete_pending flag (issue #1771): a delete that did not finish.
  WEBHOOK_DELETE_PENDING: "bg-amber-100 text-amber-800",

  // Webhook delivery ledger status (issue #1330), lowercase as the integration
  // service stores it and rendered verbatim; `failed` is the entry above.
  delivered: "bg-green-100 text-green-800",
  dead: "bg-red-100 text-red-800",

  // A plan of devices and its rows (AI-PLAN-20), from their state and result, so the keys
  // carry a prefix and the page passes a label.
  PLAN_open: "bg-yellow-100 text-yellow-800",
  PLAN_confirmed: "bg-amber-100 text-amber-800",
  PLAN_done: "bg-gray-200 text-gray-700",
  PLAN_ROW_waiting: "bg-gray-100 text-gray-600",
  PLAN_ROW_created: "bg-green-100 text-green-800",
  PLAN_ROW_refused: "bg-red-100 text-red-700",
  PLAN_ROW_not_tried: "bg-gray-100 text-gray-600",
  PLAN_ROW_not_known: "bg-amber-100 text-amber-800",
  PLAN_ROW_changed_existing: "bg-red-200 text-red-900",
};

const FALLBACK = "bg-gray-100 text-gray-600";

export interface StatusBadgeProps {
  /** Backend enum string, rendered verbatim unless `label` overrides the text. */
  status: string;
  /** Optional display text; keys still come from `status`. */
  label?: string;
  title?: string;
  className?: string;
}

export function StatusBadge({ status, label, title, className }: StatusBadgeProps) {
  return (
    <span
      title={title}
      className={cn(
        "inline-block text-xs px-1.5 py-0.5 rounded font-medium",
        ownValue(STATUS_COLORS, status) ?? FALLBACK,
        className,
      )}
    >
      {label ?? status}
    </span>
  );
}
