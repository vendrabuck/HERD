import { http, HttpResponse } from "msw";
import type { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastCalls = vi.hoisted(() => [] as unknown[][]);
vi.mock("react-hot-toast", () => {
  const told = (...args: unknown[]) => void toastCalls.push(args);
  return { default: Object.assign(told, { success: told, error: told, dismiss: vi.fn(), remove: vi.fn() }) };
});

import { PASSWORD_MANAGER_OPT_OUT } from "@/components/admin/secretFieldGuards";
import apiClient from "@/api/client";
import { CONFIRM_WITH_TEMPLATE_MS } from "@/api/devicePlans";
import { NEW_PLAN_LOST_TEXT } from "@/lib/devicePlans";
import { KIND_LABELS, NOT_ANSWERED_TEXT, PROPOSAL_LOST_TEXT, type FieldKind } from "@/lib/templateDrafts";
import { useAuthStore } from "@/stores/authStore";
import type { DevicePlan, DevicePlanOutcome, PlannedTemplate, PlanTemplateRequest } from "@/types/devicePlan.types";
import { flushPending } from "../flushPending";
import { server } from "../mocks/server";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { toastText } from "../toastText";
import {
  button,
  coded,
  DRIVER,
  driver,
  fakeService,
  passwordBox,
  plan,
  PLAN_A,
  PLAN_B,
  PLAN_C,
  planOfBoth,
  planOfTemplate,
  plannedGroup,
  plannedTemplate,
  proposal,
  refusedWith,
  renderCreateWithAI,
  row,
  stored,
  template,
  type Answer,
  type FakeService,
  type User,
} from "../fixtures/devicePlans";
import { generatedProposal, generatedTemplate } from "../fixtures/generatedTemplates";
import { fakeTables, rowSource, sourceTable, TABLE } from "../fixtures/planTables";

const NEW = "?new=template";
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-/i;
let watch: LeakWatch;

beforeEach(() => {
  toastCalls.length = 0;
  localStorage.clear();
  sessionStorage.clear();
  watch = startLeakWatch();
});
afterEach(() => {
  stopLeakWatch(watch);
  vi.useRealTimers();
});

/** Every place but the boxes on screen that holds `secret`. */
const leaks = (secret: string, client: QueryClient) => placesHoldingSecret(secret, { client, toastCalls, watch, shownField: "none" });

const planIt = () => button("Plan the template");
const questions = () => screen.queryAllByRole("group", { name: /hold a password or another secret\?$/ });
const questionOf = (label: string) => screen.getByRole("group", { name: `Does ${label} hold a password or another secret?` });
const answer = (user: User, label: string, said: "Yes" | "No") => user.click(within(questionOf(label)).getByRole("radio", { name: said }));
const fieldGroup = (name: string) => screen.getByRole("group", { name: `Field ${name}` });

async function propose(user: User, text = "a leaf switch") {
  await user.click(await screen.findByLabelText("Device model"));
  await user.paste(text);
  await user.click(button("Propose the fields"));
  await waitFor(() => expect(questions().length).toBeGreaterThan(0));
}

async function pickDriver(user: User, name = /eos-ssh/) {
  await user.selectOptions(screen.getByLabelText("Driver"), await screen.findByRole("option", { name }));
}

describe("Create with AI: the form of a new template (AI-PLAN-26, AI-PLAN-27)", () => {
  it("is found beside the template of a draft, and sends what the person corrected and answered", async () => {
    const service = fakeService();
    const { user } = renderCreateWithAI();
    await user.click(await screen.findByRole("link", { name: "Plan a new template" }));
    expect(screen.getByTestId("location")).toHaveTextContent(NEW);
    await propose(user);
    expect(screen.getByText("I was not sure of the speeds.")).toBeVisible();
    expect(screen.getByLabelText("Name")).toHaveAccessibleDescription("not found in the text");
    expect(planIt()).toBeDisabled();
    await user.clear(screen.getByLabelText("Name"));
    await user.type(screen.getByLabelText("Name"), "Leaf 7280");
    expect(screen.getByLabelText("Name")).not.toHaveAccessibleDescription();
    expect(screen.getByText(/^HERD answered/)).toHaveTextContent(`HERD answered "Yes, a secret" for these 2 fields, and you did not change it: ${stored("Password")}, ${stored("SNMP community")}.`);
    expect(screen.getAllByText("HERD set this answer; change it if it is wrong. The name of this field is one that passwords often have.")).toHaveLength(1);
    await pickDriver(user);
    await user.click(screen.getByRole("checkbox", { name: /^Exclusive/ }));
    await answer(user, "IP address", "No");
    // One act makes the page's yes the person's no, and one their own yes.
    await answer(user, "SNMP community", "No");
    expect(questionOf("SNMP community")).toHaveAccessibleDescription(/^The name of this field is one that passwords often have/);
    await answer(user, "SNMP community", "Yes");
    expect(questionOf("SNMP community")).not.toHaveAccessibleDescription(/HERD set|often have/);
    expect(screen.getByText(/^HERD answered/)).toHaveTextContent(/for this field, and you did not change it: value Password\.$/);
    expect(planIt()).toBeDisabled();
    await answer(user, "Speed", "No");
    await user.selectOptions(within(fieldGroup("1.4")).getByLabelText("Default"), "25G");
    await user.click(planIt());
    expect(await screen.findByRole("heading", { name: "Plan of the new template Arista 7280" })).toHaveFocus();
    const expected: PlanTemplateRequest = {
      name: "Leaf 7280",
      vendor: "Arista",
      model: "7280SR3",
      part_number: null,
      description: null,
      driver_id: DRIVER,
      exclusive: false,
      sections: [
        {
          name: "Login",
          fields: [
            { key: "ip", label: "IP address", type: "string", secret: false, required: true, default: null, options: null },
            { key: "password", label: "Password", type: "password", secret: true, required: true, default: null, options: null },
            { key: "snmp", label: "SNMP community", type: "string", secret: true, required: false, default: null, options: null },
            { key: "speed", label: "Speed", type: "dropdown", secret: false, required: false, default: "25G", options: ["10G", "25G"] },
            { key: "owned", label: "Owned", type: "boolean", required: false, default: null, options: null },
          ],
        },
      ],
    };
    expect(service.bodiesOf("propose")).toEqual([{ text: "a leaf switch" }]);
    expect(service.bodiesOf("template")).toEqual([expected]);
    expect([service.bodiesOf("confirm"), service.bodiesOf("draft")]).toEqual([[], []]);
  });

  it.each([1, 2, 3, 5, 8, 13, 21, 34])("whatever is proposed (%i), a yes stands only where the kind or the name points to a secret, no default is filled, no driver picked, and nothing can be sent", async (seed) => {
    const service = fakeService();
    const proposed = generatedProposal(seed);
    service.answers.propose = () => HttpResponse.json(proposed);
    const { user, container } = renderCreateWithAI(undefined, NEW);
    await screen.findByLabelText("Driver");
    await user.click(screen.getByLabelText("Device model"));
    await user.paste("x");
    await user.click(button("Propose the fields"));
    const fields = proposed.sections.flatMap((section) => section.fields);
    await waitFor(() => expect(screen.getAllByRole("group", { name: /^Field \d/ })).toHaveLength(fields.length));
    const asked = fields.filter((field) => field.type !== "boolean");
    expect(questions()).toHaveLength(asked.length);
    for (const [index, question] of questions().entries()) {
      const isSet = asked[index].type === "password" || asked[index].secret === true;
      expect((within(question).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(isSet);
      expect(within(question).getByRole("radio", { name: "No" })).not.toBeChecked();
      expect(within(question).queryByText(/HERD set this answer/) !== null).toBe(isSet);
    }
    for (const box of screen.queryAllByLabelText("Default")) expect(box).toHaveValue("");
    // A field that is proposed as a password is shown as one, without a box for a default.
    for (const [index, group] of screen.getAllByRole("group", { name: /^Field \d/ }).entries()) {
      const isPassword = fields[index].type === "password" || (fields[index].type !== "boolean" && fields[index].secret === true);
      expect(within(group).getByLabelText("Kind")).toHaveDisplayValue(KIND_LABELS[fields[index].type as FieldKind]);
      expect(within(group).queryByLabelText("Default") === null).toBe(isPassword);
      expect(within(group).getByLabelText("Label")).toHaveValue(fields[index].label.trim());
    }
    expect(screen.getByLabelText("Driver")).toHaveValue("");
    expect(screen.getByRole("checkbox", { name: /^Exclusive/ })).toBeChecked();
    expect(planIt()).toBeDisabled();
    await pickDriver(user);
    for (const box of ["Name", "Vendor", "Model"]) await user.type(screen.getByLabelText(box), "x");
    const isAllSet = asked.every((field) => field.type === "password" || field.secret === true);
    expect((planIt() as HTMLButtonElement).disabled).toBe(!isAllSet);
    // Markup of the model is text.
    expect(container.querySelector("script, fieldset b")).toBeNull();
    expect(service.sent.filter(({ route }) => route !== "list" && route !== "propose")).toEqual([]);
  });

  it("is filled by hand without an AI provider, and keeps the focus where the person works", async () => {
    const service = fakeService();
    service.status = { enabled: false, admin_assistant: true };
    const { user } = renderCreateWithAI(undefined, NEW);
    expect(await screen.findByText(/AI is not set up/)).toBeVisible();
    await user.type(screen.getByLabelText("Device model"), "x");
    expect(button("Propose the fields")).toBeDisabled();
    for (const [label, text] of [["Name", "T"], ["Vendor", "V"], ["Model", "M"], ["Part number (optional)", "P"], ["Description (optional)", "D"]]) {
      await user.type(screen.getByLabelText(label), text);
    }
    await pickDriver(user);
    await user.click(button("Add a section"));
    expect(screen.getByLabelText("Name of section 1")).toHaveFocus();
    await user.keyboard("Access");
    await user.type(screen.getByLabelText("Label"), "Port");
    await user.type(screen.getByLabelText("Key"), "port");
    await user.selectOptions(screen.getByLabelText("Kind"), "Number");
    await user.type(screen.getByLabelText("Default"), "22x");
    await answer(user, "Port", "No");
    expect(within(screen.getByRole("list", { name: "Open in field 1.1" })).getByRole("listitem")).toHaveTextContent(/no number that HERD can keep/);
    expect(planIt()).toBeDisabled();
    await user.type(screen.getByLabelText("Default"), "{Backspace}");
    await user.click(screen.getByRole("checkbox", { name: "Required" }));
    await user.click(button("Add a field to section 1"));
    expect(within(fieldGroup("1.2")).getByLabelText("Label")).toHaveFocus();
    expect(screen.getByText(NOT_ANSWERED_TEXT)).toBeVisible();
    await user.click(button("Remove field 1.2"));
    expect(button("Add a field to section 1")).toHaveFocus();
    await user.click(planIt());
    await screen.findByRole("heading", { name: /^Plan of the new template/ });
    expect(service.bodiesOf("template")).toEqual([
      {
        name: "T", vendor: "V", model: "M", part_number: "P", description: "D", driver_id: DRIVER, exclusive: true,
        sections: [{ name: "Access", fields: [{ key: "port", label: "Port", type: "number", secret: false, required: true, default: 22, options: null }] }],
      },
    ]);
  });

  it("a yes takes the boxes for a default and for choices away, and what was typed there with them", async () => {
    fakeService();
    const { client, user } = renderCreateWithAI(undefined, NEW);
    await propose(user);
    const ip = () => within(fieldGroup("1.1"));
    await user.type(ip().getByLabelText("Default"), "hunter2");
    await answer(user, "IP address", "Yes");
    expect(ip().queryByLabelText("Default")).toBeNull();
    expect(leaks("hunter2", client)).toEqual([]);
    expect(questionOf("IP address")).toHaveAccessibleDescription(/Stored as a password field, with no default\. You type it in the review of the devices\./);
    await answer(user, "IP address", "No");
    expect(ip().getByLabelText("Default")).toHaveValue("");
    await answer(user, "Password", "No");
    expect(within(fieldGroup("1.2")).getByText(/A password field holds a secret/)).toBeVisible();
    expect(questionOf("SNMP community")).toHaveAccessibleDescription(/The name of this field is one that passwords often have/);
    await answer(user, "Speed", "Yes");
    expect(within(fieldGroup("1.4")).queryByLabelText(/^Choices/)).toBeNull();
  });

  it("marks what is not in the person's text, and says what it got only in part", async () => {
    const service = fakeService();
    service.answers.propose = () => HttpResponse.json(proposal({ masked_lines: [2] }));
    const { user } = renderCreateWithAI(undefined, NEW);
    await propose(user, "leaf\nthe password is hunter2");
    expect(screen.getByText(/line 2 of the text\. Check what the form says of it/)).toBeVisible();
    expect(within(fieldGroup("1.4")).getAllByText("not found in the text", { exact: false })[0]).toHaveTextContent(`${stored("25G")} not found in the text`);
    expect(within(fieldGroup("1.1")).getByText(/the assistant.s words/)).toBeVisible();
    await user.type(within(fieldGroup("1.1")).getByLabelText("Label"), "x");
    expect(within(fieldGroup("1.1")).queryByText(/the assistant.s words/)).toBeNull();
    await user.click(button("Start over"));
    expect(screen.queryByText(/hunter2/)).toBeNull();
    expect([screen.getByLabelText("Name"), screen.getByLabelText("Device model")].map((box) => (box as HTMLInputElement).value)).toEqual(["", ""]);
  });

  it("offers each driver of a device by its name, never a hypervisor's, and points at the fields its other templates have", async () => {
    const service = fakeService();
    service.drivers = [driver(DRIVER, "eos-ssh"), driver("h-1", "proxmox", "Hypervisor"), driver("l-1", "glimmer", "Layer 1 Switch")];
    service.templates = [template("t-1", "Other", { driver_id: DRIVER, sections: [{ name: "S", fields: [{ key: "ip", label: "IP" }, { key: "HERD_username", label: "User" }] }] })];
    const { user, container } = renderCreateWithAI(undefined, NEW);
    await propose(user);
    const offered = within(await screen.findByLabelText("Driver")).getAllByRole("option").map((option) => option.textContent?.replace(/[\u2068\u2069]/g, ""));
    expect(offered).toEqual(["Select a driver...", "eos-ssh", "glimmer"]);
    expect(container.textContent).not.toMatch(UUID);
    await pickDriver(user);
    expect(await screen.findByText(/A template with this driver has fields that this one lacks/)).toHaveTextContent(`lacks: ${stored("HERD_username")}. The driver may read them`);
  });

  it("without a driver, or when they cannot be read, it says so", async () => {
    const service = fakeService();
    service.drivers = [driver("h-1", "proxmox", "Hypervisor")];
    const { unmount } = renderCreateWithAI(undefined, NEW);
    expect(await screen.findByText(/No driver for a device yet/)).toBeVisible();
    unmount();
    server.use(http.get("/api/inventory/drivers", () => HttpResponse.json({ detail: "restarting" }, { status: 503 })));
    renderCreateWithAI(undefined, NEW);
    expect(await screen.findByText(/Could not load the drivers/)).toBeVisible();
    expect(screen.queryByText(/No driver for a device yet/)).toBeNull();
  });

  it("says what one plan makes, and nothing of groups", async () => {
    fakeService();
    const { container } = renderCreateWithAI(undefined, NEW);
    expect(await screen.findByText(/^Plan a new device template\./)).toHaveTextContent(
      "One plan makes one template, and its devices can be added to the plan. Dynamic and port templates are made in the template editor.",
    );
    expect(container.textContent).not.toMatch(/\bgroup/i);
  });
});

describe("Create with AI: a proposal or a plan of a template that does not come (AI-PLAN-26, AI-PLAN-24, AI-PLAN-25)", () => {
  const PROPOSAL_ENDS: [string, Answer, string | RegExp][] = [
    ["refused for its size", coded(422, "too_many_fields", "The text describes more than 60 fields."), "The text describes more than 60 fields."],
    ["unreadable", coded(502, "proposal_unreadable", "The assistant's answer could not be read as a template, so nothing was proposed. Try again."), /nothing was proposed/],
    ["over the day's limit", refusedWith(429, "Daily AI token limit reached"), /limit/],
    ["lost at the gateway", refusedWith(502, undefined), PROPOSAL_LOST_TEXT],
    ["lost on the way", () => HttpResponse.error(), PROPOSAL_LOST_TEXT],
    ["of another shape", () => HttpResponse.json({ items: [] }), PROPOSAL_LOST_TEXT],
    ["empty", () => HttpResponse.json(null), PROPOSAL_LOST_TEXT],
  ];
  it.each(PROPOSAL_ENDS)("a proposal that is %s is told where it was asked for, and the form stays as it was", async (_how, end, said) => {
    const service = fakeService();
    service.answers.propose = end;
    const { user } = renderCreateWithAI(undefined, NEW);
    await user.type(await screen.findByLabelText("Vendor"), "Mine");
    await user.click(screen.getByLabelText("Device model"));
    await user.paste("x");
    await user.click(button("Propose the fields"));
    expect(await screen.findByText(said)).toBeVisible();
    expect(screen.getByLabelText("Vendor")).toHaveValue("Mine");
    expect(button("Propose the fields")).toBeEnabled();
    expect(service.bodiesOf("propose")).toHaveLength(1);
  });

  it.each([
    ["the form it filled", () => HttpResponse.json(proposal()), () => screen.findByRole("heading", { name: "The new template" })],
    ["where it is told that there is none", refusedWith(502, undefined), async () => (await screen.findByText(PROPOSAL_LOST_TEXT)).closest("[tabindex='-1']")],
  ] as [string, Answer, () => Promise<Element | null>][])("its answer takes the focus to %s, unless the person went on to another control", async (_where, end, place) => {
    const service = fakeService();
    let open = () => {};
    service.answers.propose = () => new Promise<Response>((resolve) => (open = () => resolve(end() as Response)));
    const { user } = renderCreateWithAI(undefined, NEW);
    await user.type(await screen.findByLabelText("Device model"), "x");
    const back = screen.getByRole("link", { name: "Back to all plans" });
    for (const isGoing of [false, true]) {
      await user.click(button("Propose the fields"));
      await waitFor(() => expect(service.bodiesOf("propose")).toHaveLength(isGoing ? 2 : 1));
      // Chromium takes the focus from a button that goes off; jsdom leaves it there.
      act(() => (isGoing ? back.focus() : (document.activeElement as HTMLElement).blur()));
      await act(async () => open());
      await waitFor(() => expect(button("Propose the fields")).toBeEnabled());
      if (isGoing) expect(back).toHaveFocus();
      else expect(await place()).toHaveFocus();
    }
  });

  it("one request is out at a time, the form is held meanwhile, and its answer is told where the person went", async () => {
    const service = fakeService(plan());
    let open = () => {};
    service.answers.propose = () => new Promise<Response>((resolve) => (open = () => resolve(HttpResponse.json(proposal()))));
    const { user } = renderCreateWithAI(undefined, NEW);
    await user.click(await screen.findByLabelText("Device model"));
    await user.paste("x");
    await user.dblClick(button("Propose the fields"));
    expect(screen.getByLabelText("Name")).toBeDisabled();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await waitFor(() => expect(service.bodiesOf("propose")).toHaveLength(1));
    await act(async () => open());
    await waitFor(() => expect(toastCalls.map(([said]) => toastText(said)).join()).toMatch(/the assistant proposed a template/));
    expect(screen.getByRole("link", { name: "2 devices from Leaf switch" })).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Plan a new template" }));
    expect(screen.getByLabelText("Vendor")).toHaveValue("Arista");
  });

  /** The form, whole, as far as Plan the template. */
  async function wholeForm(user: User) {
    await propose(user);
    await pickDriver(user);
    for (const [label, said] of [["IP address", "No"], ["Password", "Yes"], ["SNMP community", "No"], ["Speed", "No"]] as const) await answer(user, label, said);
  }

  it.each([
    ["a name that is taken", coded(422, "template_refused", "The inventory refused this template: Template with name 'x' already exists. No plan was made.")],
    ["a driver that is gone", coded(404, "driver_not_found", "This driver does not exist any more. No plan was made.")],
    ["a list that was not checked", coded(502, "list_not_checked", "The template could not be checked, so no plan was made. Try again.")],
  ])("%s is told in the service's words, and the form is still there", async (_what, end) => {
    const service = fakeService();
    service.answers.template = end;
    const { user } = renderCreateWithAI(undefined, NEW);
    await wholeForm(user);
    await user.click(planIt());
    expect(await screen.findByText(/[Nn]o plan was made/)).toBeVisible();
    expect(within(questionOf("Password")).getByRole("radio", { name: "Yes" })).toBeChecked();
    expect(planIt()).toBeEnabled();
  });

  it.each(["starts over", "has another proposal", "goes to the form of another template"])("what a template was refused for is not told any more when the person %s", async (way) => {
    const named = plannedTemplate({ name: "Other" });
    const service = fakeService(planOfTemplate({ template_name: "Other", new_template: named }));
    service.answers.template = coded(422, "template_refused", "The inventory refused this template: Template with name 'x' already exists. No plan was made.");
    const { user } = renderCreateWithAI(undefined, NEW);
    await wholeForm(user);
    await user.click(planIt());
    expect(await screen.findByText(/already exists/)).toBeVisible();
    // Correcting the form leaves it there to be read.
    await user.type(screen.getByLabelText("Name"), "x");
    expect(screen.getByText(/already exists/)).toBeVisible();
    if (way === "starts over") await user.click(button("Start over"));
    else if (way === "has another proposal") {
      await user.click(button("Propose the fields"));
      await waitFor(() => expect(screen.getByLabelText("Name")).toHaveValue("Arista 7280"));
    } else {
      await user.click(screen.getByRole("link", { name: "Back to all plans" }));
      await user.click(await screen.findByRole("link", { name: "New template Other" }));
      await user.click(await screen.findByRole("button", { name: "Change the template" }));
      expect(screen.getByLabelText("Name")).toHaveValue("Other");
    }
    expect(screen.queryByText(/already exists/)).toBeNull();
  });

  const ANSWERS: [string, Answer, RegExp][] = [
    ["a refusal", coded(422, "template_refused", "The inventory refused this template. No plan was made."), /No plan was made\./],
    ["a plan", () => HttpResponse.json(planOfTemplate({ id: PLAN_B }), { status: 201 }), /^The plan of a new template is ready\./],
  ];
  it.each(ANSWERS)("%s that comes while the form of another template is there is told in a toast, and leaves that form", async (_what, end, said) => {
    const named = plannedTemplate({ name: "Other" });
    const service = fakeService(planOfTemplate({ template_name: "Other", new_template: named }));
    let open = () => {};
    service.answers.template = () => new Promise<Response>((resolve) => (open = () => resolve(end() as Response)));
    const { user } = renderCreateWithAI(undefined, NEW);
    await wholeForm(user);
    await user.click(planIt());
    await waitFor(() => expect(service.bodiesOf("template")).toHaveLength(1));
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "New template Other" }));
    await user.click(await screen.findByRole("button", { name: "Change the template" }));
    await act(async () => open());
    await waitFor(() => expect(toastCalls.map(([told]) => toastText(told))).toEqual([expect.stringMatching(said)]));
    expect(screen.getByLabelText("Name")).toHaveValue("Other");
    expect(screen.queryByText(/No plan was made/)).toBeNull();
  });

  it("one whose answer was lost is looked for in the list, and found beside a draft of devices", async () => {
    const service = fakeService();
    service.answers.template = () => {
      service.stored.set(PLAN_A, planOfTemplate({ created_at: "2030-02-01T00:00:00Z" }));
      service.stored.set(PLAN_C, plan({ id: PLAN_C, created_at: "2030-02-01T00:00:01Z" }));
      return HttpResponse.error();
    };
    const { user } = renderCreateWithAI(undefined, NEW);
    await wholeForm(user);
    await user.click(planIt());
    const told = await screen.findByText(/^Plan of a new template of /);
    expect(told.textContent).toMatch(new RegExp(`a plan was made meanwhile|${NEW_PLAN_LOST_TEXT}`));
    expect(await screen.findByRole("link", { name: "Open the plan of the new template Arista 7280" })).toBeVisible();
    expect(service.bodiesOf("template")).toHaveLength(1);
  });
});

describe("Create with AI: a plan with a device group is not shown, whichever way it comes (AI-PLAN-29)", () => {
  const withGroup = (made: DevicePlan): DevicePlan => ({ ...made, groups: 1, new_groups: [plannedGroup()] });
  const expectNothingOfIt = () => {
    expect(screen.queryByText(/Leaves/)).toBeNull();
    expect(screen.queryByRole("heading", { name: /^Plan of/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Create \d/ })).toBeNull();
  };

  it("as the answer to a new template", async () => {
    const service = fakeService();
    service.answers.template = () => HttpResponse.json(withGroup(planOfTemplate()), { status: 201 });
    const { user } = renderCreateWithAI(undefined, NEW);
    await propose(user);
    await pickDriver(user);
    for (const label of ["IP address", "Speed"]) await answer(user, label, "No");
    await user.click(planIt());
    expect(await screen.findByText(new RegExp(NEW_PLAN_LOST_TEXT))).toBeVisible();
    expectNothingOfIt();
  });

  it("as the answer to devices on a new template, from a text and from a table", async () => {
    const tables = fakeTables(planOfTemplate());
    const both = planOfBoth({ id: PLAN_B, from_plan_id: PLAN_A });
    tables.service.answers.devices = () => HttpResponse.json(withGroup(both), { status: 201 });
    tables.table = () =>
      HttpResponse.json(withGroup({ ...both, source_table: sourceTable(), rows: [row(1, { source: rowSource(2) }), row(2, { source: rowSource(3) })] }), { status: 201 });
    const { user } = renderCreateWithAI(undefined, `?on=${PLAN_A}`);
    await user.click(await screen.findByLabelText("Devices"));
    await user.paste("leaf-01 10.0.0.1");
    await user.click(button("Draft plan"));
    expect(await screen.findByText(new RegExp(NEW_PLAN_LOST_TEXT))).toBeVisible();
    expectNothingOfIt();
    await user.click(screen.getByLabelText("As a table or a CSV file"));
    await user.click(screen.getByLabelText("Table"));
    await user.paste(TABLE);
    await user.click(button("Read the columns"));
    await user.click(await screen.findByLabelText(/^Line 1, as shown/));
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    await waitFor(() => expect(button("Draft plan")).toBeEnabled());
    expectNothingOfIt();
  });

  it("as the plan another one was made from", async () => {
    const before = withGroup(planOfBoth({ rows: [row(1, { result: "refused", reason: "x" })] }, "created"));
    fakeService(before, plan({ id: PLAN_B, from_plan_id: PLAN_A }));
    renderCreateWithAI(PLAN_B);
    expect(await screen.findByText(/Could not load the plan this one was made from/)).toBeVisible();
    expect(screen.queryByText(/Leaves/)).toBeNull();
  });
});

/** Every text of a template that the review has to show, with how often. */
function textsOf({ name, vendor, model, part_number, description, driver_name, sections }: PlannedTemplate): string[] {
  return [name, vendor, model, part_number, driver_name, description]
    .filter((text): text is string => text !== null)
    .concat(sections.flatMap((section) => [section.name, ...section.fields.flatMap((field) => [field.label, field.key, ...(field.options ?? []), ...(field.default === null ? [] : [String(field.default)])])]));
}
const templateCard = async () => (await screen.findByText("New template", { selector: "h3" })).closest("div.shadow-sm") as HTMLElement;

describe("Create with AI: a plan with a new template is shown whole (AI-PLAN-29)", () => {
  const TEMPLATES = Array.from({ length: 20 }, (_each, seed) => seed);
  it.each(TEMPLATES)("every part of a generated template is on screen as it is stored (%i)", async (seed) => {
    const new_template = generatedTemplate(seed);
    fakeService(planOfTemplate({ new_template, template_name: new_template.name }));
    const { container } = renderCreateWithAI(PLAN_A);
    const card = await templateCard();
    const shown = [...card.querySelectorAll("[data-stored] bdi")].map((each) => each.textContent);
    expect(shown.sort()).toEqual(textsOf(new_template).sort());
    for (const [index, { fields }] of new_template.sections.entries()) {
      const lines = within(within(card).getByRole("table", { name: new RegExp(`^Section ${index + 1}:`) })).getAllByRole("row").slice(1);
      expect(lines).toHaveLength(fields.length);
      for (const [at, field] of fields.entries()) {
        const cells = [...lines[at].children].map((cell) => cell.textContent ?? "");
        expect(cells[2].startsWith(KIND_LABELS[field.type])).toBe(true);
        expect(cells[3]).toBe(field.required ? "Yes" : "No");
        expect(cells[4]).toBe({ password: "Yes", boolean: "Not asked: a yes or no" }[field.type as string] ?? `No${field.warning ?? ""}`);
        expect(cells[5]).toBe(field.default === null ? "not set" : stored(String(field.default)));
      }
    }
    expect(within(card).getByText("Exclusive").nextSibling).toHaveTextContent(new_template.exclusive ? /^Yes/ : /^No/);
    // The address is not the page's.
    expect((container.textContent ?? "").replace(screen.getByTestId("location").textContent ?? "", "")).not.toMatch(UUID);
    expect(card.querySelector("script, b")).toBeNull();
  });

  it("stands above its devices, and the button counts and sends both", async () => {
    const service = fakeService(planOfBoth({ rows: [row(1), row(2), row(3, { refused: "taken" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("heading", { name: "Plan of the new template Arista 7280 and 3 devices" })).toBeVisible();
    const card = await templateCard();
    const devices = screen.getByRole("table", { name: "Devices of this plan" });
    expect(card.compareDocumentPosition(devices) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText(/^HERD creates the template first/)).toHaveTextContent("Each new device joins the device group No Pool, so only administrators and people with access to that group see it until you put it in another group on the Device Groups page.");
    expect(screen.getByText(/plans no default for a password field/)).toBeVisible();
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 1 template and 2 devices"));
    expect(await screen.findByText("Template: created. Devices: 2 created, 1 not tried.")).toBeVisible();
    expect(service.bodiesOf("confirm")).toEqual([
      { fingerprint: "fingerprint-a", writes: { template: 1, devices: 2, groups: 0 }, passwords: { password: "typed" }, row_passwords: {} },
    ]);
  });

  it("without devices it can be confirmed alone, once for a double click", async () => {
    const service = fakeService(planOfTemplate());
    const { user } = renderCreateWithAI(PLAN_A);
    await user.dblClick(await screen.findByRole("button", { name: "Create 1 template" }));
    expect(await screen.findByText("Template: created.")).toBeVisible();
    expect(screen.queryByRole("table", { name: "Devices of this plan" })).toBeNull();
    expect(screen.queryByLabelText("What should change")).toBeNull();
    expect(service.bodiesOf("confirm")).toEqual([{ fingerprint: "fingerprint-a", writes: { template: 1, devices: 0, groups: 0 }, passwords: {}, row_passwords: {} }]);
    // Nothing is left, so nothing is offered.
    expect(screen.queryByRole("button", { name: /again|Create|Change/ })).toBeNull();
  });

  it("whose every device was left out still creates its template", async () => {
    const service = fakeService(planOfBoth({ rows: [row(1, { refused: "taken" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Create 1 template" }));
    await screen.findByText("Template: created. Devices: 1 not tried.");
    expect(service.bodiesOf("confirm")).toMatchObject([{ writes: { template: 1, devices: 0, groups: 0 } }]);
  });

  it("is in the list by what it creates, with a link to it", async () => {
    fakeService(planOfTemplate(), planOfBoth({ id: PLAN_B, rows: [row(1, { result: "created" })] }, "created"));
    const { user } = renderCreateWithAI();
    const both = await screen.findByRole("link", { name: "New template Arista 7280 and 1 device" });
    expect(both.closest("tr")).toHaveTextContent("1 createdTemplate: open the plan to see");
    await user.click(screen.getByRole("link", { name: "New template Arista 7280" }));
    expect(await screen.findByRole("button", { name: "Create 1 template" })).toBeVisible();
  });
});

describe("Create with AI: devices on a template that is not created yet (AI-PLAN-28)", () => {
  it("are described on the plan of the template, and the new plan holds both", async () => {
    const service = fakeService(planOfTemplate());
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("link", { name: "Add devices" }));
    expect(screen.getByTestId("location")).toHaveTextContent(`?on=${PLAN_A}`);
    expect(await screen.findByText(/^New template/)).toHaveTextContent("New template Arista 7280");
    expect(screen.queryByLabelText("Template")).toBeNull();
    await user.selectOptions(screen.getByLabelText("Topology type"), "CLOUD");
    await user.click(screen.getByLabelText("Devices"));
    await user.paste("leaf-01 10.0.0.1");
    await user.click(button("Draft plan"));
    expect(await screen.findByRole("heading", { name: "Plan of the new template Arista 7280 and 2 devices" })).toHaveFocus();
    expect(service.sent.find(({ route }) => route === "devices")).toEqual({ route: "devices", path: `/api/ai/admin/plans/${PLAN_A}/devices`, body: { topology_type: "CLOUD", text: "leaf-01 10.0.0.1" } });
    expect(service.bodiesOf("draft")).toEqual([]);
    // It is the first list on that template: no value came in with a remark, and no row is new.
    await user.type(await passwordBox(), "typed");
    await waitFor(() => expect(button("Create 1 template and 2 devices")).toBeEnabled());
    expect(screen.queryByText(/a remark of yours|new row|Made from the plan/)).toBeNull();
  });

  it("a refinement of them is compared with the first list, and other devices go on the template's own plan", async () => {
    const first = planOfBoth({ id: PLAN_B, from_plan_id: PLAN_A });
    fakeService(planOfTemplate(), first, planOfBoth({ id: PLAN_C, from_plan_id: PLAN_B, rows: [row(1), row(2, { values: { ip: "10.9.9.9", login: "admin" } })] }));
    const { user } = renderCreateWithAI(PLAN_C);
    expect(await screen.findByText(/a remark of yours has this value/)).toBeVisible();
    expect(screen.getByText(/^Made from the plan of/)).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Draft other devices" }));
    expect(screen.getByTestId("location")).toHaveTextContent(`?on=${PLAN_A}`);
  });

  it.each([
    ["was confirmed", planOfTemplate({}, "created"), /was confirmed, or it is another person.s/],
    ["is another person's", planOfTemplate({ mine: false }), /was confirmed, or it is another person.s/],
    ["creates no template", plan(), /creates no template/],
  ])("are not drafted on a plan that %s", async (_what, made, said) => {
    const service = fakeService(made);
    renderCreateWithAI(undefined, `?on=${PLAN_A}`);
    expect(await screen.findByText(said)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Draft plan" })).toBeNull();
    expect(service.sent.every(({ route }) => route === "read")).toBe(true);
  });

  it("a refusal is told on the form it was asked from, and on no other", async () => {
    const service = fakeService(planOfTemplate());
    service.answers.devices = coded(409, "plan_not_open", "This plan was confirmed, so no devices are drafted on it.");
    const { user } = renderCreateWithAI(undefined, `?on=${PLAN_A}`);
    await user.type(await screen.findByLabelText("Devices"), "leaf-01");
    await user.click(button("Draft plan"));
    expect(await screen.findByText("This plan was confirmed, so no devices are drafted on it.")).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await screen.findByText("No template for these devices?", { exact: false });
    expect(screen.queryByText("This plan was confirmed, so no devices are drafted on it.")).toBeNull();
  });

  it("a plan that is ready after the person went to the list is told there, and moves nobody", async () => {
    const service = fakeService(planOfTemplate());
    let open = () => {};
    service.answers.devices = () =>
      new Promise<Response>((resolve) => (open = () => resolve(HttpResponse.json(planOfBoth({ id: PLAN_B, from_plan_id: PLAN_A }), { status: 201 }))));
    const { user } = renderCreateWithAI(undefined, `?on=${PLAN_A}`);
    await user.type(await screen.findByLabelText("Devices"), "leaf-01");
    await user.click(button("Draft plan"));
    await waitFor(() => expect(service.bodiesOf("devices")).toHaveLength(1));
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await act(async () => open());
    await waitFor(() => expect(toastCalls.map(([said]) => toastText(said))).toEqual(["The plan of a new template and 2 devices is ready. It is in the list under Create with AI."]));
    expect(screen.getByRole("heading", { name: "Plans" })).toBeVisible();
  });

  it("come from a table too, which is read for the plan, and whose columns can be changed there", async () => {
    const tables = fakeTables(planOfTemplate());
    const made = planOfBoth({ id: PLAN_B, from_plan_id: PLAN_A, source_table: sourceTable(), rows: [row(1, { source: rowSource(2) }), row(2, { source: rowSource(3) })] });
    tables.table = () => {
      tables.service.stored.set(PLAN_B, made);
      return HttpResponse.json(made, { status: 201 });
    };
    const { user } = renderCreateWithAI(undefined, `?on=${PLAN_A}`);
    await user.click(await screen.findByLabelText("As a table or a CSV file"));
    await user.click(screen.getByLabelText("Table"));
    await user.paste(TABLE);
    await user.click(button("Read the columns"));
    await user.click(await screen.findByLabelText(/^Line 1, as shown/));
    await user.click(button("Draft plan"));
    await screen.findByRole("heading", { name: "Plan of the new template Arista 7280 and 2 devices" });
    expect(tables.sentColumns.map((form) => [form.plan_id, form.template_id])).toEqual([[[PLAN_A], undefined]]);
    expect(tables.sentTables.map((form) => [form.plan_id, form.template_id])).toEqual([[[PLAN_A], undefined]]);
    await user.click(button("Change the columns"));
    expect(screen.getByTestId("location")).toHaveTextContent(`?on=${PLAN_A}`);
    expect(await screen.findByRole("heading", { name: "Columns HERD read" })).toBeVisible();
    // The columns were read for that template, so another one's form does not show them.
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(await screen.findByLabelText("Table")).toHaveValue(TABLE);
    await user.selectOptions(screen.getByLabelText("Template"), await screen.findByRole("option", { name: /Leaf switch/ }));
    expect(screen.queryByRole("heading", { name: "Columns HERD read" })).toBeNull();
    await user.click(button("Read the columns"));
    await screen.findByRole("heading", { name: "Columns HERD read" });
    expect(tables.sentColumns.at(-1)?.plan_id).toBeUndefined();
  });
});

describe("Create with AI: changing the template of a plan (AI-PLAN-28)", () => {
  it("goes back to the form with its own answers, while it still is that template", async () => {
    const service = fakeService();
    const { user } = renderCreateWithAI(undefined, NEW);
    service.answers.template = () => {
      const given = service.bodiesOf("template").at(-1) as PlanTemplateRequest;
      const sections = given.sections.map(({ name, fields }) => ({
        name,
        fields: fields.map(({ secret, type, ...field }) => ({ ...field, type: secret ? ("password" as const) : type, warning: null }) as never),
      }));
      const made = planOfTemplate({ new_template: plannedTemplate({ ...(given as object), sections }) });
      service.stored.set(PLAN_A, made);
      return HttpResponse.json(made, { status: 201 });
    };
    await propose(user);
    await pickDriver(user);
    for (const [label, said] of [["IP address", "No"], ["Password", "Yes"], ["SNMP community", "Yes"], ["Speed", "No"]] as const) await answer(user, label, said);
    await user.click(planIt());
    await user.click(await screen.findByRole("button", { name: "Change the template" }));
    expect(screen.getByTestId("location")).toHaveTextContent(NEW);
    expect(within(questionOf("SNMP community")).getByRole("radio", { name: "Yes" })).toBeChecked();
    expect(screen.getByText("I was not sure of the speeds.")).toBeVisible();
    expect(planIt()).toBeEnabled();
  });

  it("keeps the answers of two templates apart, and finds each form's own again", async () => {
    const [first, second] = ["First", "Second"].map((name, at) => {
      const made = planOfTemplate({ id: at === 0 ? PLAN_A : PLAN_B });
      return { ...made, template_name: name, new_template: plannedTemplate({ name }) };
    });
    fakeService(first, second);
    const { user } = renderCreateWithAI();
    const go = async (name: string) => {
      await user.click(screen.queryByRole("link", { name: "Back to all plans" }) ?? document.body);
      await user.click(await screen.findByRole("link", { name: `New template ${name}` }));
      await user.click(await screen.findByRole("button", { name: "Change the template" }));
      expect(screen.getByLabelText("Name")).toHaveValue(name);
    };
    const answers = () => questions().map((each) => within(each).getAllByRole("radio").map((radio) => (radio as HTMLInputElement).checked));
    const open = [false, false];
    await go("First");
    await answer(user, "IP address", "No");
    await go("Second");
    expect(answers()).toEqual(Array(6).fill(open));
    await answer(user, "IP address", "Yes");
    // A secret is another template than the one planned, so this form is no more the second's.
    await answer(user, "IP address", "No");
    await answer(user, "Login", "No");
    await go("First");
    expect(answers()).toEqual([[false, true], ...Array(5).fill(open)]);
    await go("Second");
    // The default of the field went with the yes, so nothing but the two answers is there.
    expect(answers()).toEqual([[false, true], [false, true], ...Array(4).fill(open)]);
  });

  it("finds the answers of a template it planned after another proposal took the form", async () => {
    const service = fakeService();
    const { user } = renderCreateWithAI(undefined, NEW);
    service.answers.template = () => {
      const given = service.bodiesOf("template").at(-1) as PlanTemplateRequest;
      const sections = given.sections.map(({ name, fields }) => ({
        name,
        fields: fields.map(({ secret, type, ...field }) => ({ ...field, type: secret ? ("password" as const) : type, warning: null }) as never),
      }));
      const made = planOfTemplate({ new_template: plannedTemplate({ ...(given as object), sections }) });
      service.stored.set(PLAN_A, made);
      return HttpResponse.json(made, { status: 201 });
    };
    await propose(user);
    await pickDriver(user);
    for (const label of ["IP address", "SNMP community", "Speed"]) await answer(user, label, "No");
    await user.click(planIt());
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "Plan a new template" }));
    service.answers.propose = () => HttpResponse.json(proposal({ name: "Another" }));
    await user.click(button("Propose the fields"));
    await waitFor(() => expect(screen.getByLabelText("Name")).toHaveValue("Another"));
    expect(within(questionOf("SNMP community")).getByRole("radio", { name: "Yes" })).toBeChecked();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "New template Arista 7280" }));
    await user.click(await screen.findByRole("button", { name: "Change the template" }));
    expect(screen.getByLabelText("Name")).toHaveValue("Arista 7280");
    expect(within(questionOf("SNMP community")).getByRole("radio", { name: "No" })).toBeChecked();
    expect(planIt()).toBeEnabled();
  });

  it("finds them after Start over too, and says nothing any more of what the assistant wrote of the form before", async () => {
    const service = fakeService();
    service.answers.template = () => {
      // As the service plans what is sent: the SNMP community answered with a no.
      const fields = (service.bodiesOf("template").at(-1) as PlanTemplateRequest).sections[0].fields.map(
        ({ secret, type, ...field }) => ({ ...field, type: secret ? ("password" as const) : type, warning: null }) as never,
      );
      const made = planOfTemplate({ new_template: plannedTemplate({ description: null, part_number: null, sections: [{ name: "Login", fields }] }) });
      service.stored.set(PLAN_A, made);
      return HttpResponse.json(made, { status: 201 });
    };
    const { user } = renderCreateWithAI(undefined, NEW);
    await propose(user);
    await pickDriver(user);
    for (const label of ["IP address", "SNMP community", "Speed"]) await answer(user, label, "No");
    await user.click(planIt());
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "Plan a new template" }));
    await user.click(button("Start over"));
    service.answers.propose = () => HttpResponse.json({ ...proposal({ name: "Another", explanation: "Of another one." }), sections: [] });
    await user.click(screen.getByLabelText("Device model"));
    await user.paste("x");
    await user.click(button("Propose the fields"));
    expect(await screen.findByText("Of another one.")).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "New template Arista 7280" }));
    await user.click(await screen.findByRole("button", { name: "Change the template" }));
    expect(within(questionOf("SNMP community")).getByRole("radio", { name: "No" })).toBeChecked();
    expect(screen.queryByText("Of another one.")).toBeNull();
  });

  it("after a reload fills the form from the plan, and asks every question again", async () => {
    fakeService(planOfTemplate());
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Change the template" }));
    expect(screen.getByLabelText("Name")).toHaveValue("Arista 7280");
    await waitFor(() => expect(screen.getByLabelText("Driver")).toHaveValue(DRIVER));
    expect(within(fieldGroup("2.1")).getByLabelText("Default")).toHaveValue("22");
    expect(questions()).toHaveLength(6);
    for (const radio of questions().flatMap((each) => within(each).getAllByRole("radio"))) expect(radio).not.toBeChecked();
    expect(planIt()).toBeDisabled();
  });

  it("drops a proposal that was still out, which would replace the template gone back to", async () => {
    const service = fakeService(planOfTemplate());
    let open = () => {};
    service.answers.propose = () => new Promise<Response>((resolve) => (open = () => resolve(HttpResponse.json(proposal({ name: "Too late" })))));
    const { user } = renderCreateWithAI(undefined, NEW);
    await user.type(await screen.findByLabelText("Device model"), "x");
    await user.click(button("Propose the fields"));
    await waitFor(() => expect(service.bodiesOf("propose")).toHaveLength(1));
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "New template Arista 7280" }));
    await user.click(await screen.findByRole("button", { name: "Change the template" }));
    await act(async () => open());
    await flushPending();
    expect(screen.getByLabelText("Name")).toHaveValue("Arista 7280");
    expect(screen.getByLabelText("Name")).toBeEnabled();
    expect(toastCalls).toEqual([]);
  });
});

describe("Create with AI: every end of a plan with a new template (AI-PLAN-31)", () => {
  const LABELS: Record<DevicePlanOutcome, string> = {
    created: "Created",
    refused: "Refused",
    not_known: "Not known",
    not_tried: "Not tried",
    changed_existing: "Existing template changed",
  };
  // What the service says of each end of the template, and of a device beside it.
  const TEMPLATE_ENDS: [DevicePlanOutcome, string | null][] = [
    ["created", null],
    ["created", "The template was created, and somebody changed it since."],
    ["created", "The template was created, but HERD could not read it back to compare it with the plan. HERD looks again each time this plan is opened."],
    ["created", "The template was created, but the inventory does not have it under its name any more."],
    ["refused", "Template with name 'Arista 7280' already exists"],
    ["not_known", "The inventory's answer did not arrive, so HERD does not know whether the template was created. HERD looks again each time this plan is opened."],
    ["not_tried", "HERD stopped before it came to the template, so nothing was sent."],
    ["changed_existing", "The inventory changed the template that already had this name, which this page never asks for. Check that template."],
  ];
  const DEVICE_ENDS: [DevicePlanOutcome, string | null][] = [
    ["created", null],
    ["refused", "Device with name 'leaf-01' already exists"],
    ["not_known", "The inventory's answer did not arrive."],
    ["not_tried", "The template was not created, so nothing was sent."],
  ];

  const check = async (made: DevicePlan, reason: string | null) => {
    const card = await templateCard();
    const end = made.new_template?.result as DevicePlanOutcome;
    expect(within(card).getByText(LABELS[end], { exact: true })).toBeVisible();
    if (reason !== null) expect(within(card).getByText(reason)).toBeVisible();
    else expect(card.querySelector("p")).toBeNull();
    expect(screen.queryByRole("button", { name: /^(Create|Change)/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /devices$/ })).toBeNull();
  };

  it.each(TEMPLATE_ENDS)("a template alone: %s, %s", async (end, reason) => {
    const made = planOfTemplate({}, end, reason);
    fakeService(made);
    const { container } = renderCreateWithAI(PLAN_A);
    await check(made, reason);
    expect(screen.getByText(`Template: ${LABELS[end].toLowerCase()}.`)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Plan the rest again" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Look again" }) !== null).toBe(end === "not_known");
    expect((container.textContent ?? "").replace("Not known is not a failure", "")).not.toMatch(/fail|went wrong|success/i);
  });

  const BOTH_ENDS = TEMPLATE_ENDS.flatMap(([end, reason]) => DEVICE_ENDS.map((device) => [end, reason, ...device] as const));
  it.each(BOTH_ENDS)(
    "with a device: %s (%s), %s (%s)",
    async (end, reason, deviceEnd, deviceReason) => {
      const made = planOfBoth({ rows: [row(1, { result: deviceEnd, reason: deviceReason })] }, end, reason);
      fakeService(made);
      renderCreateWithAI(PLAN_A);
      await check(made, reason);
      expect(screen.getByText(`Template: ${LABELS[end].toLowerCase()}. Devices: 1 ${LABELS[deviceEnd].toLowerCase()}.`)).toBeVisible();
      const line = within(screen.getByRole("table", { name: "Devices of this plan" })).getAllByRole("row")[1];
      expect(line.children[2]).toHaveTextContent(`${LABELS[deviceEnd]}${deviceReason ?? ""}`);
      expect(screen.queryByRole("button", { name: "Plan the rest again" }) !== null).toBe(deviceEnd === "refused" || deviceEnd === "not_tried");
      expect(screen.queryByRole("button", { name: "Look again" }) !== null).toBe(end === "not_known" || deviceEnd === "not_known");
    },
  );

  it("the plan's problem is said in full, above the results", async () => {
    const problem = "Somebody changed, renamed, or deleted the new template after HERD created it. This plan created no device on it after that. Check the template and the devices this plan created on it before you plan more.";
    fakeService(planOfBoth({ rows: [row(1, { result: "created" })], problem }, "created"));
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("alert")).toHaveTextContent(problem);
  });

  it("the rest is planned on what the service answers, a stored template or the new one again", async () => {
    const ended = planOfBoth({ rows: [row(1, { result: "created" }), row(2, { result: "refused", reason: "x" })] }, "created");
    const service = fakeService(ended);
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
    expect(await screen.findByRole("heading", { name: "Plan of 2 devices from the template Leaf switch" })).toBeVisible();
    await user.type(await passwordBox(), "typed");
    // The plan before creates a template, and is read all the same.
    await waitFor(() => expect(button("Create 2 devices")).toBeEnabled());
    expect(screen.queryByText(/Could not load/)).toBeNull();
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    expect(service.bodiesOf("confirm")).toEqual([{ fingerprint: "fingerprint-b", passwords: { password: "typed" }, row_passwords: {} }]);
  });

  it.each(["template_name_taken", "template_gone"])("the rest that cannot be planned says why (%s)", async (code) => {
    const service = fakeService(planOfBoth({ rows: [row(1, { result: "not_tried", reason: "x" })] }, "refused", "taken"));
    service.answers.again = coded(409, code, "The sentence of the service.");
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
    expect(await screen.findByText("The sentence of the service.")).toBeVisible();
  });
});

describe("Create with AI: a confirm that takes long (AI-PLAN-31, AI-PLAN-25)", () => {
  const writing = (made: DevicePlan): DevicePlan => ({ ...made, state: "confirmed", confirmed_by: "alice", confirmed_at: new Date().toISOString() });

  it.each([
    ["the answer is lost", () => HttpResponse.error()],
    ["the gateway gives up", refusedWith(504, undefined)],
  ])("reads the plan until it is done when %s, and never calls it failed", async (_how, end) => {
    const both = planOfBoth();
    const service = fakeService(both);
    service.answers.confirm = () => {
      service.stored.set(PLAN_A, writing(both));
      return end();
    };
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { client, user, container } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed-once");
    await user.click(button("Create 1 template and 2 devices"));
    expect(await screen.findByText("The template, and then its devices, are being created. This page shows each result when it is known.")).toBeVisible();
    expect(within(await templateCard()).getByText("Being created")).toBeVisible();
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(container.textContent).not.toMatch(/fail/i);
    expect(screen.queryByRole("button", { name: /^Create/ })).toBeNull();
    service.stored.set(PLAN_A, planOfBoth({ rows: [row(1, { result: "created" }), row(2, { result: "created" })] }, "created"));
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(await screen.findByText("Template: created. Devices: 2 created.")).toBeVisible();
    expect(service.bodiesOf("confirm")).toHaveLength(1);
    expect(leaks("typed-once", client)).toEqual([]);
  });

  it.each([
    ["of a template alone", planOfTemplate(), "the template is being created"],
    ["of both", planOfBoth(), "the template and its devices are being created"],
  ])("one %s that is answered while it is still written is told in a toast to a person who left", async (_what, made, said) => {
    const service = fakeService(made);
    let open = () => {};
    service.answers.confirm = () => new Promise<Response>((resolve) => (open = () => resolve(HttpResponse.json(writing(made)))));
    const { user } = renderCreateWithAI(PLAN_A);
    const confirm = await screen.findByRole("button", { name: /^Create 1 template/ });
    if (made.devices > 0) await user.type(await passwordBox(), "typed");
    await user.click(confirm);
    await waitFor(() => expect(service.bodiesOf("confirm")).toHaveLength(1));
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await act(async () => open());
    await waitFor(() => expect(toastCalls.map(([told]) => toastText(told))).toEqual([`Create with AI: ${said}.`]));
  });

  it("a page opened in the middle goes on reading, and shows a problem that is known a little later", async () => {
    const service = fakeService(writing(planOfBoth()));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderCreateWithAI(PLAN_A);
    await screen.findByText(/are being created/);
    const ended = planOfBoth({ rows: [row(1, { result: "created" }), row(2, { result: "created" })], finished_at: new Date().toISOString() }, "created");
    service.stored.set(PLAN_A, ended);
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(await screen.findByText("Template: created. Devices: 2 created.")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    service.stored.set(PLAN_A, { ...ended, problem: "Somebody changed it." });
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(await screen.findByRole("alert")).toHaveTextContent("Somebody changed it.");
  });

  it.each([
    ["ends before both steps may", CONFIRM_WITH_TEMPLATE_MS / 1000 - 60, 1],
    ["outlasts both steps", CONFIRM_WITH_TEMPLATE_MS / 1000 + 60, 0],
  ])("a sign-in that %s is renewed first, once", async (_what, seconds, refreshes) => {
    const service = fakeService(planOfTemplate());
    const jwt = (left: number) => `${btoa("{}")}.${btoa(JSON.stringify({ sub: "alice", exp: Math.floor(Date.now() / 1000) + left }))}.s`;
    const post = vi.spyOn(apiClient, "post");
    let seen = 0;
    server.use(
      http.post("/api/auth/refresh", () => {
        seen += 1;
        return HttpResponse.json({ access_token: jwt(7200), refresh_token: "r2" });
      }),
    );
    const { user } = renderCreateWithAI(PLAN_A);
    localStorage.setItem("refresh_token", "r");
    localStorage.setItem("access_token", jwt(seconds));
    act(() => useAuthStore.setState({ accessToken: jwt(seconds), refreshToken: "r", lastSubject: "alice" }));
    await user.click(await screen.findByRole("button", { name: "Create 1 template" }));
    await screen.findByText("Template: created.");
    expect([seen, service.bodiesOf("confirm").length]).toEqual([refreshes, 1]);
    // The browser waits as long as the service may take.
    expect(post.mock.calls.filter(([path]) => path.endsWith("/confirm")).map(([, , config]) => config)).toEqual([expect.objectContaining({ limitMs: CONFIRM_WITH_TEMPLATE_MS })]);
    post.mockRestore();
  });

  it.each([
    ["counts that are not the plan's", "not_all_shown"],
    ["a driver that changed", "driver_changed"],
  ])("a confirm refused for %s says so, and can be sent again", async (_what, code) => {
    const service = fakeService(planOfTemplate());
    service.answers.confirm = coded(409, code, "Read the plan again. Nothing was created.");
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Create 1 template" }));
    expect(await screen.findByText("Read the plan again. Nothing was created.")).toBeVisible();
    expect(button("Create 1 template")).toBeEnabled();
  });
});

describe("Create with AI: a password typed for a device on a new template (AI-PLAN-32, ADM-4)", () => {
  const SECRET = "typed-hunter2-&-value";
  /** Every request of the page, whole, in the order it was sent. */
  function requests(): { url: string; text: string }[] {
    const seen: { url: string; text: string }[] = [];
    server.events.on("request:start", ({ request }) => {
      const copy = request.clone();
      const at = seen.push({ url: request.url, text: "" }) - 1;
      void copy.text().then((text) => (seen[at].text = text), () => undefined);
    });
    return seen;
  }
  afterEach(() => server.events.removeAllListeners());

  const planWith = (seed: number): { made: DevicePlan; secrets: string[] } => {
    const new_template = generatedTemplate(seed);
    const fields = new_template.sections.flatMap((section) => section.fields);
    const secrets = fields.filter(({ type, required }) => type === "password" && required).map(({ key }) => key);
    const rows = [1, 2].map((number) => row(number, { values: {}, waits_for: secrets }));
    const shown = fields.map(({ key, label, type, required, options, default: filled }) => ({ key, label, type, required, options, default: filled, has_default: filled !== null }));
    return { made: planOfBoth({ new_template, template_name: new_template.name, fields: shown, rows }), secrets };
  };
  const seeds = Array.from({ length: 60 }, (_each, seed) => seed).filter((seed) => planWith(seed).secrets.length > 0).slice(0, 10);

  it.each(seeds)("is in the confirm's request and nowhere else, whatever the template (%i)", async (seed) => {
    const { made, secrets } = planWith(seed);
    const service: FakeService = fakeService(made);
    const sent = requests();
    const { client, user } = renderCreateWithAI(PLAN_A);
    await screen.findByRole("button", { name: /^Create 1 template/ });
    const boxes = screen.getAllByPlaceholderText("password");
    expect(boxes).toHaveLength(secrets.length);
    for (const [index, box] of boxes.entries()) {
      expect(box).toHaveAttribute("type", "password");
      for (const [name, value] of Object.entries(PASSWORD_MANAGER_OPT_OUT)) expect(box).toHaveAttribute(name === "autoComplete" ? "autocomplete" : name, value);
      await user.click(box);
      await user.paste(`${SECRET}-${index}`);
    }
    // What a person can do before the confirm sends none of it.
    await user.type(screen.getByLabelText("What should change"), "x");
    service.answers.refine = coded(422, "answer_unreadable", "No plan was made.");
    await user.click(button("Refine plan"));
    await screen.findByText("No plan was made.");
    expect(sent.filter(({ url, text }) => (url + text).includes(SECRET))).toEqual([]);
    await user.click(button(/^Create 1 template/));
    await screen.findByText(/^Template: created/);
    await flushPending();
    const holding = sent.filter(({ url, text }) => (url + decodeURIComponent(text)).includes(SECRET));
    expect(holding.map(({ url }) => new URL(url).pathname)).toEqual([`/api/ai/admin/plans/${PLAN_A}/confirm`]);
    expect(JSON.parse(holding[0].text).passwords).toEqual(Object.fromEntries(secrets.map((key, index) => [key, `${SECRET}-${index}`])));
    expect(leaks(SECRET, client)).toEqual([]);
  });

  it.each(["Add devices elsewhere", "Change the template"])("is forgotten when the person leaves the review by %s", async (way) => {
    fakeService(planOfTemplate({ id: PLAN_C }), planOfBoth({ from_plan_id: PLAN_C }));
    const sent = requests();
    const { client, user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), SECRET);
    await user.click(way === "Change the template" ? button(way) : await screen.findByRole("link", { name: "Draft other devices" }));
    await flushPending();
    expect(leaks(SECRET, client)).toEqual([]);
    expect(sent.filter(({ url, text }) => (url + text).includes(SECRET))).toEqual([]);
  });
});
