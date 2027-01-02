import { http, HttpResponse } from "msw";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { AuthGuard } from "@/components/guards";
import { createQueryClient } from "@/lib/createQueryClient";
import { CreateWithAIPage } from "@/pages/admin/CreateWithAIPage";
import { useAuthStore } from "@/stores/authStore";
import type { DevicePlan, DevicePlanField, DevicePlanOutcome, DevicePlanRow, DevicePlanSummary, PlannedGroup, PlannedTemplate, ProposedTemplate } from "@/types/devicePlan.types";
import { MemoryDataRouter } from "../dataRouter";
import { server } from "../mocks/server";
import { ALICE } from "./accountChange";
import { Elsewhere, LocationProbe } from "./routerProbes";

/** The Create with AI page on a stand-in for ai-orchestrator's routes (AI-PLAN-18 to -32). */

export const PLAN_A = "aaaaaaaa-1111-4111-8111-111111111111";
export const PLAN_B = "bbbbbbbb-2222-4222-8222-222222222222";
export const PLAN_C = "eeeeeeee-5555-4555-8555-555555555555";
export const DRIVER = "dddddddd-4444-4444-8444-444444444444";
const TEMPLATE = "cccccccc-3333-4333-8333-333333333333";
const MADE = "2030-01-02T03:04:05Z";

export const FIELDS: DevicePlanField[] = [
  { key: "ip", label: "IP address", type: "string", required: true, options: null, default: null, has_default: false },
  { key: "login", label: "Login", type: "string", required: false, options: null, default: "root", has_default: true },
  { key: "password", label: "Password", type: "password", required: true, options: null, default: null, has_default: false },
];

export function row(number: number, over: Partial<DevicePlanRow> = {}): DevicePlanRow {
  return {
    number,
    name: `leaf-0${number}`,
    values: { ip: `10.0.0.${number}`, login: "admin" },
    waits_for: ["password"],
    marks: { name: [], values: {}, from_template: [], missing: [] },
    refused: null,
    result: null,
    reason: null,
    ...over,
  };
}

/** A plan with the counts its rows give it, as the service counts them. */
export function plan(over: Partial<DevicePlan> = {}): DevicePlan {
  const rows = over.rows ?? [row(1), row(2)];
  const outcomes: DevicePlan["outcomes"] = {};
  for (const { result } of rows) if (result) outcomes[result] = (outcomes[result] ?? 0) + 1;
  const ended = rows.some((each) => each.result !== null);
  return {
    id: PLAN_A,
    state: ended ? "done" : "open",
    mine: true,
    person: "alice",
    template_name: "Leaf switch",
    topology_type: "PHYSICAL",
    devices: rows.length,
    refused: rows.filter((each) => each.refused !== null).length,
    outcomes,
    created_at: MADE,
    confirmed_by: ended ? "alice" : null,
    confirmed_at: ended ? MADE : null,
    finished_at: ended ? MADE : null,
    fingerprint: "fingerprint-a",
    from_plan_id: null,
    fields: FIELDS,
    rows,
    explanation: "",
    masked_lines: [],
    problem: null,
    ...over,
  };
}

/** A plan that creates a template, alone or with the rows of `over`, as the service answers it. */
export const templatePlan = (over: Partial<DevicePlan> = {}) => ({
  ...plan({ rows: [], fields: [FIELDS[0]] }),
  template_name: "Arista 7280",
  creates_template: true as const,
  topology_type: null,
  new_template: {
    name: "Arista 7280",
    driver_id: "dddddddd-4444-4444-8444-444444444444",
    driver_name: "eos-ssh",
    exclusive: true,
    description: null,
    vendor: "Arista",
    model: "7280SR3",
    part_number: null,
    sections: [{ name: "Login", fields: [{ key: "ip", label: "IP address", type: "string" as const, required: true, default: null, options: null, warning: null }] }],
    result: null,
    reason: null,
    template_id: null,
  },
  ...over,
});

/** The new template of the plans below: one field of each kind, each answered. */
export const plannedTemplate = (over: Partial<PlannedTemplate> = {}): PlannedTemplate => ({
  ...templatePlan().new_template,
  description: "A leaf",
  part_number: "DCS-7280SR3",
  sections: [
    {
      name: "Login",
      fields: [
        { key: "ip", label: "IP address", type: "string", required: true, default: null, options: null, warning: null },
        { key: "login", label: "Login", type: "string", required: false, default: "root", options: null, warning: null },
        { key: "password", label: "Password", type: "password", required: true, default: null, options: null, warning: null },
      ],
    },
    {
      name: "Hardware",
      fields: [
        { key: "port", label: "Port", type: "number", required: false, default: 22, options: null, warning: null },
        { key: "speed", label: "Speed", type: "dropdown", required: false, default: "25G", options: ["10G", "25G"], warning: null },
        { key: "owned", label: "Owned", type: "boolean", required: false, default: true, options: null, warning: null },
        { key: "snmp_community", label: "SNMP community", type: "string", required: false, default: null, options: null, warning: "Everyone who may see the device will read this value." },
      ],
    },
  ],
  ...over,
});

const fieldsOf = ({ sections }: PlannedTemplate): DevicePlanField[] =>
  sections.flatMap(({ fields }) =>
    fields.map(({ key, label, type, required, options, default: filled }) => ({ key, label, type, required, options, default: filled, has_default: filled !== null })),
  );

/** A plan that creates a template and devices on it. `end` is what became of the template, for one that is done. */
export function planOfBoth(over: Partial<DevicePlan> = {}, end: DevicePlanOutcome | null = null, reason: string | null = null): DevicePlan {
  const planned = plannedTemplate({ result: end, reason, template_id: end === "created" ? TEMPLATE : null });
  return {
    ...plan({ rows: over.rows ?? [row(1), row(2)], state: end === null ? "open" : "done", fields: fieldsOf(planned) }),
    template_name: planned.name,
    creates_template: true,
    new_template: planned,
    ...over,
  };
}

/** The same without devices. */
export const planOfTemplate = (over: Partial<DevicePlan> = {}, end: DevicePlanOutcome | null = null, reason: string | null = null): DevicePlan =>
  planOfBoth({ rows: [], topology_type: null, ...over }, end, reason);

const proposedField = (key: string, label: string, over: Partial<ProposedTemplate["sections"][number]["fields"][number]> = {}) => ({
  key,
  label,
  type: "string" as const,
  required: false,
  options: null,
  secret: null,
  ...over,
});

export const proposal = (over: Partial<ProposedTemplate> = {}): ProposedTemplate => ({
  name: "Arista 7280",
  vendor: "Arista",
  model: "7280SR3",
  part_number: null,
  description: null,
  marks: { name: ["not_in_text"], vendor: [], model: [], part_number: [] },
  sections: [
    {
      name: "Login",
      fields: [
        proposedField("ip", "IP address", { required: true }),
        proposedField("password", "Password", { type: "password", required: true, secret: true }),
        proposedField("snmp", "SNMP community", { secret: true }),
        proposedField("speed", "Speed", { type: "dropdown", options: [{ value: "10G", marks: [] }, { value: "25G", marks: ["not_in_text"] }] }),
        proposedField("owned", "Owned", { type: "boolean" }),
      ],
    },
  ],
  explanation: "I was not sure of the speeds.",
  masked_lines: [],
  ...over,
});

/** A new device group of a plan, for its first device: no page shows one yet. */
export const plannedGroup = (over: Partial<PlannedGroup> = {}): PlannedGroup => ({
  name: "Leaves",
  description: null,
  who_sees: "Only administrators see its devices.",
  members: [{ row: 1, result: null, reason: null }],
  result: null,
  reason: null,
  group_id: null,
  ...over,
});

export const done = (over: Partial<DevicePlan> = {}) =>
  plan({ rows: [row(1, { result: "created" }), row(2, { result: "created" })], ...over });

const summaryOf = (whole: DevicePlan): DevicePlanSummary => {
  const { fingerprint, fields, rows, explanation, masked_lines, problem, new_template, new_groups, ...summary } = whole;
  void [fingerprint, fields, rows, explanation, masked_lines, problem, new_template, new_groups];
  return summary;
};

export type Answer = () => Response | Promise<Response>;
export type RouteName = "draft" | "refine" | "again" | "confirm" | "list" | "read" | "propose" | "template" | "devices";

export const template = (id: string, name: string, over: object = {}) => ({
  id,
  name,
  template_type: "device",
  vendor: "Acme",
  model: "X1",
  sections: [],
  created_at: MADE,
  updated_at: MADE,
  ...over,
});

export const driver = (id: string, name: string, connection_type = "Management") => ({ id, name, connection_type });

/** The stand-in: what is stored, what each route answers, and every request it got. */
export interface FakeService {
  stored: Map<string, DevicePlan>;
  status: Record<string, unknown>;
  templates: object[];
  drivers: object[];
  answers: Partial<Record<RouteName, Answer>>;
  sent: { route: RouteName; path: string; body: unknown }[];
  bodiesOf: (route: RouteName) => unknown[];
}

export function fakeService(...plans: DevicePlan[]): FakeService {
  const sent: FakeService["sent"] = [];
  const service: FakeService = {
    stored: new Map(plans.map((each) => [each.id, each])),
    status: { enabled: true, admin_assistant: true },
    templates: [template(TEMPLATE, "Leaf switch")],
    drivers: [driver(DRIVER, "eos-ssh"), driver("h-1", "proxmox", "Hypervisor")],
    answers: {},
    sent,
    bodiesOf: (route) => sent.filter((request) => request.route === route).map((request) => request.body),
  };
  const refusal = () =>
    HttpResponse.json({ detail: { code: "plan_not_found", message: "There is no such plan." } }, { status: 404 });
  const made = (whole: DevicePlan) => {
    service.stored.set(whole.id, whole);
    return HttpResponse.json(whole, { status: 201 });
  };
  const usual: Record<RouteName, (id: string) => Response> = {
    draft: () => made(plan()),
    refine: (id) => made(plan({ id: PLAN_B, fingerprint: "fingerprint-b", from_plan_id: id })),
    again: (id) => made(plan({ id: PLAN_B, fingerprint: "fingerprint-b", from_plan_id: id })),
    confirm: (id) => {
      const before = service.stored.get(id);
      if (!before) return refusal();
      const rows = before.rows.map((each) => ({ ...each, result: each.refused ? "not_tried" : "created", reason: each.refused }) as DevicePlanRow);
      const after = plan({ ...before, rows, state: "done", outcomes: undefined, confirmed_by: "alice", confirmed_at: MADE });
      if (before.new_template) after.new_template = { ...before.new_template, result: "created", template_id: TEMPLATE };
      after.outcomes = plan({ rows }).outcomes;
      service.stored.set(id, after);
      return HttpResponse.json(after);
    },
    propose: () => HttpResponse.json(proposal()),
    template: () => made(planOfTemplate()),
    devices: (id) => made(planOfBoth({ id: PLAN_B, fingerprint: "fingerprint-b", from_plan_id: id })),
    list: () => {
      const items = [...service.stored.values()].reverse().map(summaryOf);
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 20 });
    },
    read: (id) => {
      const whole = service.stored.get(id);
      return whole ? HttpResponse.json(whole) : refusal();
    },
  };
  const on =
    (route: RouteName) =>
    async ({ request, params }: { request: Request; params: Record<string, unknown> }) => {
      const text = request.method === "POST" ? await request.text() : "";
      sent.push({ route, path: new URL(request.url).pathname, body: text === "" ? null : JSON.parse(text) });
      return (service.answers[route] ?? (() => usual[route](String(params.id))))();
    };
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json(service.status)),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: service.templates, total: service.templates.length, skip: 0, limit: 500 }),
    ),
    http.get("/api/inventory/drivers", () =>
      HttpResponse.json({ items: service.drivers, total: service.drivers.length, skip: 0, limit: 500 }),
    ),
    http.post("/api/ai/admin/plans/template/proposal", on("propose")),
    http.post("/api/ai/admin/plans/template", on("template")),
    http.post("/api/ai/admin/plans/:id/devices", on("devices")),
    http.get("/api/ai/admin/plans", on("list")),
    http.post("/api/ai/admin/plans", on("draft")),
    http.get("/api/ai/admin/plans/:id", on("read")),
    http.post("/api/ai/admin/plans/:id/refine", on("refine")),
    http.post("/api/ai/admin/plans/:id/again", on("again")),
    http.post("/api/ai/admin/plans/:id/confirm", on("confirm")),
  );
  return service;
}

export function renderCreateWithAI(planId?: string, search = planId ? `?plan=${planId}` : "") {
  useAuthStore.setState({
    user: { id: "alice", role: "admin", username: "alice", email: "a@example.com" },
    accessToken: ALICE,
    refreshToken: "r",
    isAuthenticated: true,
  } as never);
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/admin/create-with-ai${search}`]}>
        <Routes>
          <Route path="/admin/create-with-ai" element={<AuthGuard><CreateWithAIPage /></AuthGuard>} />
          <Route path="/login" element={<p>sign-in page</p>} />
          <Route path="/elsewhere" element={<p>elsewhere page</p>} />
        </Routes>
        <LocationProbe />
        <Elsewhere />
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  return { client, user: userEvent.setup(), ...utils };
}

export type User = ReturnType<typeof userEvent.setup>;

export const button = (name: string | RegExp) => screen.getByRole("button", { name });

export async function draftWith(user: User, text: string) {
  await screen.findByRole("option", { name: /Leaf switch/ });
  await user.selectOptions(screen.getByLabelText("Template"), TEMPLATE);
  await user.click(screen.getByLabelText("Devices"));
  await user.paste(text);
  await user.click(button("Draft plan"));
}

/** The box of `whose` passwords: "every device", or "row 2: leaf-02" for a device of its own. */
export const passwordBox = (whose = "every device") => screen.findByLabelText(`Password for ${whose}`);

/** How a stored text is read out, which no word of the page is (AI-PLAN-20). */
export const stored = (text: string) => `value ${text}`;

/**
 * The texts of a row of the list, by the device's row number: its number, its name, each value
 * the list holds for it, in order and without the label, and last what inventory said of it.
 */
export async function cellsOf(number: number): Promise<string[]> {
  const table = await screen.findByRole("table", { name: "Devices of this plan" });
  const [at, name, end, values] = [...within(table).getAllByRole("row")[number].children];
  const held = values === undefined ? [] : [...values.querySelectorAll("dd")];
  return [at, name, ...held, end].map((cell) => cell.textContent ?? "");
}

export const refusedWith = (status: number, detail: unknown): Answer => () =>
  HttpResponse.json(detail === undefined ? {} : { detail }, { status });
export const coded = (status: number, code: string, message: string): Answer => refusedWith(status, { code, message });
