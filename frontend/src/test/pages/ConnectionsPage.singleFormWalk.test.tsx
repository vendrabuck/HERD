import { AxiosError, type AxiosAdapter, type InternalAxiosRequestConfig } from "axios";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterAll, beforeAll, expect, it, vi } from "vitest";

const toastSuccess = vi.hoisted(() => vi.fn());
const toastError = vi.hoisted(() => vi.fn());
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError, dismiss: vi.fn() } }));

import apiClient from "@/api/client";
import { createQueryClient } from "@/lib/createQueryClient";
import { ConnectionsPage } from "@/pages/admin/ConnectionsPage";
import {
  FIRST_CABLES, LEAF, SPINE, START, THIRD, nameOf, opensAnew, pairOf, planWalk, saysOf, touches,
  type Action, type Ends, type FormState, type PressAnswer, type ReadAnswer,
} from "../singleFormModel";

/*
 * The form for one connection says what it read, and only that (TOPO-ADMINUI-9), in every
 * state that `singleFormModel.ts` reaches: the real page, against a cabling that answers as
 * the walk says, is compared with the model after each step. A step is something the person
 * does, with cabling's answer to a press, or an answer to the read after a lost create.
 */

const NAMES: Record<string, string> = { [SPINE]: "spine-1", [LEAF]: "leaf-2", [THIRD]: "spine-3" };
const PORTS: Record<string, string[]> = { [SPINE]: ["eth1", "eth3"], [LEAF]: ["0/0/1", "0/0/2"], [THIRD]: ["eth1"] };

/** Cabling and inventory. A read of a device's connections waits until the walk answers it. */
const lab = {
  cables: FIRST_CABLES,
  sent: 0,
  pressAnswer: "lost" as PressAnswer,
  waitingRead: null as ((answer: ReadAnswer) => void) | null,
  failsOnceMore: false,
};

const page = (items: unknown[]) => ({ items, total: items.length, skip: 0, limit: 500 });
function reply(config: InternalAxiosRequestConfig, status: number, data: unknown) {
  const response = { data, status, statusText: "", headers: {}, config };
  if (status < 400) return response;
  throw new AxiosError("refused", undefined, config, null, response);
}
function answerPress(config: InternalAxiosRequestConfig) {
  lab.sent += 1;
  if (lab.pressAnswer === "lost") throw new AxiosError("Network Error", "ERR_NETWORK", config, null);
  return lab.pressAnswer === "refused" ? reply(config, 409, { detail: "refused" }) : reply(config, 201, { id: "new" });
}
async function answerDeviceRead(config: InternalAxiosRequestConfig, device: string) {
  // The client asks a second time by itself, so a read fails twice.
  const answer = lab.failsOnceMore ? "fails" : await new Promise<ReadAnswer>((resolve) => (lab.waitingRead = resolve));
  if (answer === "fails") {
    lab.failsOnceMore = !lab.failsOnceMore;
    return reply(config, 503, { detail: "cabling is restarting" });
  }
  if (answer === "another shape") return reply(config, 200, page([{ id: "c0" }]));
  const rows = lab.cables
    .filter((cable) => touches(cable, device))
    .map(([device_a_id, port_a, device_b_id, port_b], at) => ({ id: `c${at}`, device_a_id, port_a, device_b_id, port_b }));
  return reply(config, 200, page(rows));
}
const answerAsTheLab: AxiosAdapter = async (config) => {
  const url = config.url ?? "";
  const { device_id: device } = (config.params ?? {}) as { device_id?: string };
  if (url === "/cabling/connections" && config.method === "post") return answerPress(config);
  if (url === "/cabling/connections" && device) return answerDeviceRead(config, device);
  if (url === "/inventory/devices") return reply(config, 200, page(Object.entries(NAMES).map(([id, name]) => ({ id, name }))));
  const ports = /^\/inventory\/devices\/(.+)\/ports$/.exec(url);
  return reply(config, 200, ports ? PORTS[ports[1]].map((name) => ({ id: name, name })) : page([]));
};

// Found by plain queries, not by role: the walk asks some ten thousand times.
const dialog = () => document.querySelector<HTMLElement>("dialog[open]");
const button = (name: string, within: ParentNode | null) =>
  [...(within?.querySelectorAll("button") ?? [])].find((el) => el.textContent === name);
const portField = (side: "A" | "B") => document.querySelector<HTMLSelectElement>(`#conn-port-${side.toLowerCase()}`)!;
const deviceField = (side: "A" | "B") =>
  [...dialog()!.querySelectorAll("label")].find((el) => el.textContent === `Device ${side}`)!.parentElement!;
const chosenDevice = (side: "A" | "B") => deviceField(side).querySelector("span")?.textContent ?? "";

const line = (chosen: string[], isHeld: boolean, says: string | null) =>
  `${chosen.map((text) => text || "-").join(" ")}; Create is ${isHeld ? "held" : "free"}; ${says ?? "says nothing"}`;
function whatThePageShows(): string {
  const create = button("Create", dialog());
  if (!create) return "no form that can send";
  // A failed read says two things: the reason, then what it means for the form.
  const notices = [...dialog()!.querySelectorAll('[role="status"], [role="alert"]')];
  const says = notices.map((el) => el.querySelector("p + p")?.textContent ?? el.textContent).join(" | ");
  const chosen = [chosenDevice("A"), portField("A").value, chosenDevice("B"), portField("B").value];
  return line(chosen, create.hasAttribute("disabled"), says || null);
}
const withoutItsSentence = (text: string) => text.split("; ").slice(0, 2).join("; ");
function whatTheRuleAsks(state: FormState): string {
  const [deviceA, portA, deviceB, portB] = state.chosen;
  return line([NAMES[deviceA], portA, NAMES[deviceB], portB], state.unread !== null, saysOf(state));
}

const turn = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
async function until(what: string, holds: () => unknown) {
  for (let turns = 0; turns < 500; turns++) {
    if (holds()) return;
    await turn();
  }
  throw new Error(`never came: ${what}`);
}

async function chooseSide(side: "A" | "B", device: string, port: string) {
  if (chosenDevice(side) !== (NAMES[device] ?? "")) {
    const change = button("Change", deviceField(side));
    if (change) fireEvent.click(change);
    if (!device) return;
    fireEvent.change(deviceField(side).querySelector("input")!, { target: { value: "de" } });
    await until("the device", () => button(NAMES[device], deviceField(side)));
    fireEvent.click(button(NAMES[device], deviceField(side))!);
  }
  if (portField(side).value === port) return;
  await until("the port", () => !port || [...portField(side).options].some((option) => option.value === port));
  fireEvent.change(portField(side), { target: { value: port } });
}
async function choose([deviceA, portA, deviceB, portB]: Ends) {
  await chooseSide("A", deviceA, portA);
  await chooseSide("B", deviceB, portB);
}

async function openDialog() {
  lab.cables = FIRST_CABLES;
  fireEvent.click(button("Create Connection", document)!);
  await until("the dialog", dialog);
}
async function openPage() {
  cleanup();
  lab.waitingRead = null;
  lab.failsOnceMore = false;
  // The app's own settings, but for the wait before it asks a second time.
  const client = createQueryClient({ defaultOptions: { queries: { staleTime: 30_000, retry: 1, retryDelay: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConnectionsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(button("Single", document)!);
  await openDialog();
  await choose(START.chosen);
}

async function press(answer: PressAnswer) {
  toastError.mockClear();
  toastSuccess.mockClear();
  lab.sent = 0;
  lab.pressAnswer = answer;
  fireEvent.click(button("Create", dialog())!);
  if (answer === "accepted") {
    await until("the end of the dialog", () => toastSuccess.mock.calls.length > 0 && !dialog());
    return openDialog();
  }
  await until("the message", () => toastError.mock.calls.length > 0);
  if (answer === "lost") await until("the read", () => lab.waitingRead);
  await turn();
  expect(lab.sent).toBe(answer === "nothing sent" ? 0 : 1);
}
async function answerTheRead(answer: ReadAnswer) {
  const give = lab.waitingRead!;
  lab.waitingRead = null;
  give(answer);
  const isUnread = answer === "fails" || answer === "another shape";
  await until("the end of the read", () => (isUnread ? button("Retry", dialog()) : !button("Create", dialog())?.hasAttribute("disabled")));
}
async function closeAndOpen() {
  fireEvent.click(button("Cancel", dialog())!);
  await until("the end of the dialog", () => !dialog());
  await openDialog();
  if (!lab.waitingRead) return;
  // The closed dialog's read is answered now, and must change nothing.
  await answerTheRead("connected");
  await turn();
}

async function take(action: Action, after: FormState) {
  if (action.does === "choose") return choose(action.to);
  if (action.does === "press") return press(action.answer);
  if (action.does === "close and open") return closeAndOpen();
  if (action.does === "read") {
    lab.cables = after.cables;
    return answerTheRead(action.answer);
  }
  fireEvent.click(button("Retry", dialog())!);
  await until("the read", () => lab.waitingRead);
}

/** A step after which the page did not show what the rule asks for. */
interface Wrong { sequence: string[]; pair: string; asked: string; shown: string }

/** How the two ports chosen stand to the creates lost since the dialog opened, the newest last. */
function pairAmong(lost: Ends[], chosen: Ends): string {
  const at = lost.map(pairOf).lastIndexOf(pairOf(chosen));
  if (at < 0) return "not a pair that was sent";
  const order = lost[at].join() === chosen.join() ? "" : ", the other way round";
  return `${at === lost.length - 1 ? "the pair sent last" : "a pair sent before the last"}${order}`;
}

/** The wrong steps as text: of each kind the shortest sequence. */
function shortestOfEachKind(wrong: Wrong[]): string {
  const kinds = new Map<string, Wrong>();
  for (const one of wrong) {
    const says = [one.asked, one.shown].map((text) => text.split("; ").slice(1).join("; "));
    const kind = [one.pair, ...says].join("\n");
    const known = kinds.get(kind);
    if (!known || one.sequence.length < known.sequence.length) kinds.set(kind, one);
  }
  return [...kinds.values()]
    .sort((one, other) => one.sequence.length - other.sequence.length)
    .map(({ sequence, pair, asked, shown }) => `${sequence.join(", ")} (${pair})\n  the rule: ${asked}\n  the page: ${shown}`)
    .join("\n");
}

const APP_ADAPTER = apiClient.defaults.adapter;
beforeAll(() => { apiClient.defaults.adapter = answerAsTheLab; });
afterAll(() => { apiClient.defaults.adapter = APP_ADAPTER; });

it("the form for one says what it read, and holds its button, after every step of the walk", { timeout: 300_000 }, async () => {
  const walk = planWalk();
  const wrong: Wrong[] = [];
  let sequence = ["open with P"];
  let lost: Ends[] = [];
  let pagesLeft = 50;
  await openPage();
  for (let step = walk.next(); step && pagesLeft > 0; step = walk.next()) {
    const { action, after } = step;
    sequence.push(nameOf(action));
    if (action.does === "press" && action.answer === "lost") lost.push(after.chosen);
    const failure = await take(action, after).then(() => null, (error: Error) => error.message);
    const asked = whatTheRuleAsks(after);
    const shown = failure ?? whatThePageShows();
    if (shown !== asked) wrong.push({ sequence: [...sequence], pair: pairAmong(lost, after.chosen), asked, shown });
    // After a wrong sentence the page can still be led on; after anything else it is opened anew.
    if (withoutItsSentence(shown) !== withoutItsSentence(asked)) {
      pagesLeft -= 1;
      walk.restart();
      await openPage();
      [sequence, lost] = [["open with P"], []];
    } else if (opensAnew(action)) {
      [sequence, lost] = [["open"], []];
    }
  }
  expect(shortestOfEachKind(wrong)).toBe("");
  // A smaller model would pass with less: change these only with the model.
  expect([walk.places, walk.steps]).toEqual([846, 4060]);
});
