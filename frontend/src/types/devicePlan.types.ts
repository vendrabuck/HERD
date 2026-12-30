// Plans of devices drafted by the administrators' assistant (ADR 0020, issue #2592): the
// answers and bodies of ai-orchestrator's /admin/plans routes. The rules are AI-PLAN-1 to
// AI-PLAN-17 in docs/specs/ai-features.md, section 8.15.

export type DevicePlanState = "open" | "confirmed" | "done";

export type DevicePlanTopologyType = "PHYSICAL" | "CLOUD";

export type DevicePlanMark = "not_in_text" | "outer_space" | "hidden_characters";

export type DevicePlanOutcome =
  | "created"
  | "refused"
  // Neither a success nor a failure: reading the plan again looks for the device again.
  | "not_known"
  | "not_tried"
  // Inventory changed a device that existed, which must never happen; the plan's
  // `problem` is set too.
  | "changed_existing";

export type DevicePlanValue = string | number | boolean;

export interface DevicePlanField {
  key: string;
  label: string;
  type: string;
  required: boolean;
  options: string[] | null;
  // Null for a password field whatever the template holds; `has_default` says it fills it.
  default: DevicePlanValue | null;
  has_default: boolean;
}

export interface DevicePlanRowMarks {
  name: DevicePlanMark[];
  // A field with no mark is absent.
  values: Record<string, DevicePlanMark[]>;
  from_template: string[];
  missing: string[];
}

export interface DevicePlanRow {
  number: number;
  name: string;
  values: Record<string, DevicePlanValue>;
  // The password fields the person types before the confirm.
  waits_for: string[];
  marks: DevicePlanRowMarks;
  // Inventory's reason in the rehearsal; such a row is never sent.
  refused: string | null;
  result: DevicePlanOutcome | null;
  reason: string | null;
}

export interface DevicePlanSummary {
  id: string;
  state: DevicePlanState;
  mine: boolean;
  person: string;
  template_name: string;
  topology_type: DevicePlanTopologyType;
  devices: number;
  refused: number;
  outcomes: Partial<Record<DevicePlanOutcome, number>>;
  created_at: string;
  confirmed_by: string | null;
  confirmed_at: string | null;
  finished_at: string | null;
  // The plan this one was refined or made again from; if open, it can still be confirmed.
  // Null for a draft.
  from_plan_id: string | null;
}

export interface DevicePlan extends DevicePlanSummary {
  fingerprint: string;
  fields: DevicePlanField[];
  rows: DevicePlanRow[];
  // The assistant's own words, shown as its words. Empty once the plan is confirmed.
  explanation: string;
  // The lines of the text or remark, from 1, that the credential mask cut.
  masked_lines: number[];
  problem: string | null;
}

export interface DevicePlanPage {
  items: DevicePlanSummary[];
  total: number;
  skip: number;
  limit: number;
}

export interface DraftDevicePlanRequest {
  template_id: string;
  topology_type: DevicePlanTopologyType;
  text: string;
}

export interface RefineDevicePlanRequest {
  remark: string;
}

export interface ConfirmDevicePlanRequest {
  fingerprint: string;
  // Field key to the password for every row.
  passwords?: Record<string, string>;
  // Row number, as text, to the passwords of that row alone.
  row_passwords?: Record<string, Record<string, string>>;
}
