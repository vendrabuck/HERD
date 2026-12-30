import type { Device } from "./device.types";
import type { NetworkElementType } from "./topology.types";

export interface ProposedDevice {
  role: string;
  template_name: string;
  topology_type: "PHYSICAL" | "CLOUD";
  device: Device | null;
  config?: Record<string, unknown> | null;
}

export interface ProposedEdge {
  source_role: string;
  target_role: string;
  layer: "L1" | "L2" | "L3";
}

// A proposed network element (issue #632, ADR 0012): a synthetic role the
// model invents, distinct from a device role but drawn from the same
// namespace. Mirrors app.schemas.generate.ProposedElement.
export interface AIProposedElement {
  role: string;
  element_type: NetworkElementType;
  label: string;
  attrs: Record<string, unknown>;
}

export interface AIFileSummary {
  filename: string;
  chars: number;
  truncated: boolean;
}

export interface AIGenerateRequest {
  prompt: string;
  files?: File[];
  // The window to plan for (issue #1948), as ISO instants; both or neither. With
  // one, every device the planner offers is free for the whole window.
  start_time?: string;
  end_time?: string;
}

// The window a generation planned for, echoed as UTC instants (issue #1948).
export interface AIGenerateWindow {
  start_time: string;
  end_time: string;
}

export interface AIStatusResponse {
  enabled: boolean;
  // Conditional-UI signal for the recipe drafting panel (issue #28); the
  // panel is usable only when this AND enabled are both true.
  recipe_authoring?: boolean;
  // The administrators' assistant is on (ADR 0020, issue #2592): the setting as it is.
  // Drafting a plan of devices also needs enabled; reading and confirming one do not.
  // Optional so responses from before the field existed still type-check; a missing value
  // is off.
  admin_assistant?: boolean;
  // True when settings look configured but provider construction still
  // failed (issue #606), e.g. a bad ai_ca_cert path or an SDK/http-client
  // mismatch. enabled is already false in this case, so existing enabled
  // gating needs no change; these fields are additive, for an
  // operator-facing hint only.
  degraded?: boolean;
  // Exception class name only, never present with message text (may carry a
  // base URL or key material). Null when not degraded.
  reason?: string | null;
  // Lab purpose classification (issue #646 phase 2). True only when
  // AI_PURPOSE_CLASSIFICATION_ENABLED is set AND the provider is usable;
  // gates both the create-modal preview call and its rendered suggestion.
  // Optional so cached/fixture responses from before this field existed
  // still type-check; treat a missing value as false.
  purpose_classification?: boolean;
  // The window bounds POST /generate judges a window by (issue #1948, AI-GEN-1),
  // reservations' own settings read from the same variables. Optional for
  // responses from before the field existed; without it the dialog leaves those
  // checks to the server.
  generation_window?: AIGenerationWindowBounds;
}

export interface AIGenerationWindowBounds {
  start_grace_seconds: number;
  // 0 disables the bound.
  max_start_ahead_seconds: number;
  // 0 disables the cap.
  max_duration_seconds: number;
}

export interface RecipeValidationSection {
  passed: boolean;
  errors: string[];
}

export interface RecipeDryRunMethod {
  action: string;
  passed: boolean;
  success: boolean;
  output: Record<string, unknown> | null;
  error: string | null;
  duration_ms: number | null;
  transcript: Record<string, unknown>[];
}

export interface RecipeSchemaReport {
  present: boolean;
  schema: Record<string, unknown> | null;
  error: string | null;
}

export interface RecipeDryRunReport {
  passed: boolean;
  methods: RecipeDryRunMethod[];
  error: string | null;
}

export interface RecipeValidationReport {
  valid: boolean;
  structural: RecipeValidationSection;
  policy: RecipeValidationSection;
  schema: RecipeSchemaReport;
  dry_run: RecipeDryRunReport;
}

export interface RecipeDraftResponse {
  draft_id: string;
  valid: boolean;
  attempts: number;
  model: string | null;
  prompt: string;
  hypervisor_type: string | null;
  explanation: string | null;
  driver_py: string;
  driver_metadata: Record<string, unknown>;
  validation: RecipeValidationReport | null;
  package_b64: string;
  created_at: string;
  updated_at: string;
}

export interface AIGenerateResponse {
  purpose: string;
  devices: ProposedDevice[];
  edges: ProposedEdge[];
  elements: AIProposedElement[];
  notes: string;
  file_summaries: AIFileSummary[];
  // The request's window, null without one. Optional only for proposals built
  // before issue #1948; the service always sends the key.
  window?: AIGenerateWindow | null;
}

export interface AICommitDevice {
  role: string;
  device_id: string;
  position?: { x: number; y: number };
  config?: Record<string, unknown> | null;
  connection_type?: string | null;
}

export interface AICommitEdge {
  source_role: string;
  target_role: string;
  layer: "L1" | "L2" | "L3";
}

// Mirrors app.schemas.generate.CommitElement for the accept/commit side.
export interface AICommitElement {
  role: string;
  element_type: NetworkElementType;
  label: string;
  attrs: Record<string, unknown>;
}

export interface AICommitRequest {
  topology_name: string;
  purpose?: string | null;
  start_time: string;
  end_time: string;
  devices: AICommitDevice[];
  edges: AICommitEdge[];
  elements?: AICommitElement[];
  apply_configs?: boolean;
}

export interface DeviceConfigResult {
  role: string;
  device_id: string;
  // "unknown": the push got no answer, so execution may still be configuring the
  // device or may have finished (issue #2042, AI-COMMIT-16). A "skipped" device with
  // an `error` was not attempted because the commit's configuration limit passed
  // (AI-COMMIT-20); without one it had no config.
  status: "skipped" | "success" | "failed" | "unknown";
  error?: string | null;
  run_id?: string | null;
}

export interface AICommitResponse {
  topology_id: string;
  reservation_id: string;
  config_results: DeviceConfigResult[];
}

// One edge the commit-time wireability check (cabling's own
// POST /topologies/{id}/validate, called before the reservation is
// created) rejected, named by the proposal's ROLES rather than node or
// device ids, which mean nothing to the user. `reason` mirrors cabling's
// InvalidEdge.reason vocabulary (services/cabling/app/schemas/topology.py):
// currently `missing_device`, `no_path`, `element_to_element`,
// `element_edge_no_port`, or `layer1_path_taken`, though only `no_path`,
// `missing_device`, and `layer1_path_taken` can occur for an AI-committed
// canvas in practice.
export interface AICommitInvalidEdge {
  edge_id: string;
  source_role: string;
  target_role: string;
  reason: string;
}

// The structured 422 app.services.committer._validate_topology_wireable
// raises when the just-saved canvas has no physical path for one or more
// proposed edges (commit-side fail-fast hardening). Relayed verbatim as the
// commit route's HTTPException detail.
export interface AICommitTopologyUnwireableDetail {
  error: "topology_unwireable";
  invalid_edges: AICommitInvalidEdge[];
  message: string;
  /** Present when the rollback did not delete the new topology: the sentence that names it (issue #2322). */
  topology_left?: string;
}

export interface SuggestIdentityRequest {
  name: string;
  description?: string | null;
  sections?: Array<Record<string, unknown>> | null;
}

export interface IdentitySuggestion {
  vendor: string;
  model: string;
  part_number: string | null;
  confidence: "low" | "medium" | "high";
  reasoning: string;
}

// Branch 3: one rendered bubble in the chat thread. id is local-only (uuid
// generated at append time) for React keys; the backend's per-message uuids
// are not exposed to the client. The pendingApply piggybacks on the
// assistant message that scheduled it so the confirmation modal can mount
// from per-turn context.
export type ChatRole = "user" | "assistant";

export interface ChatMessage {
  id: string;
  role: ChatRole;
  text: string;
  toolCalls?: ToolCall[];
  toolIterations?: number;
  pendingApply?: PendingApply | null;
  errorText?: string;
}

export interface PendingApply {
  job_id: string;
  version_id: string;
  device_id: string;
  dry_run: boolean;
  scheduled_for: string;
}

export interface ToolCall {
  name: string;
  arguments_summary: string;
  duration_ms: number;
  error: string | null;
}

export interface AssistantResponse {
  answer: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  stop_reason: string;
  tool_calls: ToolCall[];
  tool_iterations: number;
  conversation_id: string | null;
  pending_apply?: PendingApply | null;
  // Issue #871: set to a pinned reason code ("timeout", "provider_unavailable",
  // or "ai_error") when a later failure cut the turn short after a write
  // tool's write landed, or was sent and its outcome is not known (issue
  // #2265). The turn still returns 200 with real tool_calls and
  // pending_apply and a fixed answer text; null/absent on every ordinary
  // response.
  incomplete?: string | null;
}

export interface CommandLogEntry {
  id: string;
  run_id: string;
  seq: number;
  command: string;
  response: string | null;
  duration_ms: number | null;
  exit_status: string;
  created_at: string;
}
