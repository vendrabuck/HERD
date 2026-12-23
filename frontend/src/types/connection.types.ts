// ADR 0019 phase 1: a recorded trunk between two Layer 2 switches may be shared by
// any number of live reservations; every other cable is exclusive. No page shows or
// changes it yet.
export type ConnectionSharing = "exclusive" | "shared";

export interface Connection {
  id: string;
  device_a_id: string;
  port_a: string;
  device_b_id: string;
  port_b: string;
  connection_type: string;
  notes: string | null;
  sharing: ConnectionSharing;
  created_by: string;
  created_at: string;
  modified_by: string | null;
  updated_at: string | null;
}

/**
 * One cable of GET /cabling/connections, with the name of the device at each end
 * (issue #2154, TOPO-CONN-15): null when it is withheld from the caller, could not be
 * read, or there is no such device. `device_a_visible` and `device_b_visible` say whether the caller may
 * read that device, so whether its page opens for them.
 */
export interface ListedConnection extends Connection {
  device_a_name: string | null;
  device_a_visible: boolean;
  device_b_name: string | null;
  device_b_visible: boolean;
}

// A transit hop through a device outside a non-admin caller's device-group
// visibility comes back redacted (issue #763): device_id null, hidden true, and
// no port names. The hop keeps its place in the path, so hop_count and
// reachability are what they always were; only the identity is withheld. Any
// consumer that looks a hop up by device_id must tolerate null.
export interface PathHop {
  device_id: string | null;
  port_in: string | null;
  port_out: string | null;
  hidden?: boolean;
}

export interface PathfindResponse {
  reachable: boolean;
  hop_count: number;
  paths: PathHop[][];
}

export interface PathfindBatchResult extends PathfindResponse {
  source_device_id: string;
  target_device_id: string;
  // Per-pair refusal (issue #763): set when the pair names a device the caller
  // cannot see, null on every ordinary result, so an unreachable pair stays
  // distinguishable from a refused one.
  error?: string | null;
}

export interface PathfindBatchResponse {
  results: PathfindBatchResult[];
}

export interface ConnectionCreate {
  device_a_id: string;
  port_a: string;
  device_b_id: string;
  port_b: string;
  connection_type?: string;
  notes?: string;
  sharing?: ConnectionSharing;
}

/**
 * PATCH /cabling/connections/{id}: change the sharing of the connection's whole
 * chain. `connection_ids` names the chain as the admin confirmed it (the ids
 * GET .../sharing-chain answered); another chain is refused with 409.
 */
export interface ConnectionUpdate {
  sharing: ConnectionSharing;
  connection_ids: string[];
}

/** GET /cabling/connections/{id}/sharing-chain, admin only. */
export interface SharingChain {
  connection_ids: string[];
  end_device_ids: string[];
  shareable: boolean;
  // The 422 body a change to shared would get, or null when the chain is shareable.
  refusal: Record<string, unknown> | null;
}

export type BulkConnectionRowStatus = "created" | "rejected";

/**
 * One row of a POST /cabling/connections/bulk response, positionally keyed to
 * the request's `items` array by `index`.
 */
export interface BulkConnectionRow {
  index: number;
  status: BulkConnectionRowStatus;
  connection_id: string | null;
  error: string | null;
}

/**
 * The bulk create result. A row-level rejection is NOT an HTTP error: the
 * endpoint answers 200 even when `rejected` is non-zero, so a caller that
 * only checks the HTTP status will report success for a batch that partly
 * failed. Always read `created`, `rejected`, and `rows`.
 */
export interface BulkConnectionResult {
  created: number;
  rejected: number;
  rows: BulkConnectionRow[];
}
