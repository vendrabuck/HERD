/*
 * What the form for one connection must say after creates whose answer was lost
 * (TOPO-ADMINUI-9), told from what was done and answered alone: nothing here is taken from
 * the form. `test/pages/ConnectionsPage.singleFormWalk.test.tsx` leads the page through
 * every step of this model and compares the two after each.
 */

export const STORED =
  "The connections were read again: a connection between these two ports is stored. Create adds a second one.";
export const NONE_YET =
  "The connections were read again: no connection between these two ports was there yet. The create may still be running, so wait a moment before you create it again.";
export const READING =
  "No usable answer came back, so the connection may have been created. Reading the connections again...";
export const UNREAD =
  "No usable answer came back, so the connection may have been created. Nothing can be sent until they are read.";

/** Device A, Port A, Device B, Port B; an empty text where nothing is chosen. */
export type Ends = readonly [deviceA: string, portA: string, deviceB: string, portB: string];

export const SPINE = "device-src";
export const LEAF = "device-tgt";
export const THIRD = "device-third";

/** Q, R, and T each differ from P in one thing: Port A, Port B, Device A. */
const PAIRS: Record<string, Ends> = {
  P: [SPINE, "eth1", LEAF, "0/0/1"],
  Q: [SPINE, "eth3", LEAF, "0/0/1"],
  R: [SPINE, "eth1", LEAF, "0/0/2"],
  T: [THIRD, "eth1", LEAF, "0/0/1"],
};
const NOTHING: Ends = ["", "", "", ""];

const swapped = ([deviceA, portA, deviceB, portB]: Ends): Ends => [deviceB, portB, deviceA, portA];
/** The same text for the same two ports in either order. */
export const pairOf = (ends: Ends) => [ends, swapped(ends)].map((order) => order.join(" ")).sort()[0];
const isWhole = (ends: Ends) => ends.every(Boolean);

/** What cabling holds when a dialog opens: R, stored the other way round, by somebody else. */
export const FIRST_CABLES: readonly Ends[] = [swapped(PAIRS.R)];

export interface FormState {
  chosen: Ends;
  /** What the newest read of a device showed, for each device read after a lost create; the newest read is last. */
  reads: readonly { device: string; shown: readonly string[] }[];
  /** The pairs that were sent, lost, and read after it. */
  sent: readonly string[];
  /** The lost create whose read is out for the first time, failed, or out again. */
  unread: { phase: "reading" | "failed" | "retrying"; sent: Ends } | null;
  cables: readonly Ends[];
}

export type PressAnswer = "accepted" | "refused" | "lost" | "nothing sent";
export type ReadAnswer = "connected" | "not connected" | "fails" | "another shape";
export type Action =
  | { does: "choose"; what: string; to: Ends }
  | { does: "press"; answer: PressAnswer }
  | { does: "read"; answer: ReadAnswer }
  | { does: "retry" }
  | { does: "close and open" };

export function nameOf(action: Action): string {
  if (action.does === "choose") return action.what;
  if (action.does === "press") return `Create (${action.answer})`;
  return action.does === "read" ? `the read answers (${action.answer})` : action.does;
}

const opened = (chosen: Ends): FormState => ({ chosen, reads: [], sent: [], unread: null, cables: FIRST_CABLES });
/** The dialog just opened, with P chosen. */
export const START = opened(PAIRS.P);

/** The one sentence the form must show, or null for none. */
export function saysOf({ chosen, reads, sent, unread }: FormState): string | null {
  if (unread) return unread.phase === "reading" ? READING : UNREAD;
  if (!isWhole(chosen)) return null;
  const newest = reads.filter(({ device }) => device === chosen[0] || device === chosen[2]).at(-1);
  if (newest?.shown.includes(pairOf(chosen))) return STORED;
  return sent.includes(pairOf(chosen)) ? NONE_YET : null;
}

export const touches = (cable: Ends, device: string) => cable[0] === device || cable[2] === device;

function afterRead(state: FormState, sent: Ends, isConnected: boolean): FormState {
  const others = state.cables.filter((cable) => pairOf(cable) !== pairOf(sent));
  const cables = isConnected ? [...others, sent] : others;
  const device = sent[0];
  const shown = cables.filter((cable) => touches(cable, device)).map(pairOf).sort();
  return {
    ...state,
    cables,
    unread: null,
    reads: [...state.reads.filter((read) => read.device !== device), { device, shown }],
    sent: [...new Set([...state.sent, pairOf(sent)])].sort(),
  };
}

interface Step {
  action: Action;
  to: FormState;
}

const choose = (state: FormState, what: string, to: Ends): Step => ({
  action: { does: "choose", what, to },
  to: { ...state, chosen: to },
});

/** What the person can choose or clear next. A pair is swapped only when it is whole. */
function choicesFrom(state: FormState): Step[] {
  const [deviceA, portA, deviceB, portB] = state.chosen;
  const pairs = Object.entries(PAIRS).map(([name, pair]) => choose(state, `choose ${name}`, pair));
  if (!isWhole(state.chosen)) {
    return state.chosen.some(Boolean) ? [...pairs, choose(state, "clear the rest", NOTHING)] : pairs;
  }
  return [
    ...pairs,
    choose(state, "swap Device A and Device B", swapped(state.chosen)),
    choose(state, "clear Device A", ["", "", deviceB, portB]),
    choose(state, "clear Port A", [deviceA, "", deviceB, portB]),
    choose(state, "clear Device B", [deviceA, portA, "", ""]),
    choose(state, "clear Port B", [deviceA, portA, deviceB, ""]),
  ];
}

/** What can happen next to the create: a press and its answer, or the read after a lost one. */
function endsFrom(state: FormState): Step[] {
  const { chosen, unread } = state;
  const press = (answer: PressAnswer, to: FormState): Step => ({ action: { does: "press", answer }, to });
  const read = (answer: ReadAnswer, to: FormState): Step => ({ action: { does: "read", answer }, to });
  if (!unread) {
    if (!isWhole(chosen)) return [press("nothing sent", state)];
    return [
      press("refused", state),
      press("lost", { ...state, unread: { phase: "reading", sent: chosen } }),
      press("accepted", opened(NOTHING)),
    ];
  }
  const { sent } = unread;
  if (unread.phase === "failed") {
    return [{ action: { does: "retry" }, to: { ...state, unread: { phase: "retrying", sent } } }];
  }
  const failed: FormState = { ...state, unread: { phase: "failed", sent } };
  return [
    read("connected", afterRead(state, sent, true)),
    read("not connected", afterRead(state, sent, false)),
    read("fails", failed),
    read("another shape", failed),
  ];
}

/**
 * Two states are the same when all of this is: the rule can then never say different
 * things after them. Of a choice with something missing it says nothing whatever is left,
 * and the next pair is chosen whole, so all of those are one.
 */
const keyOf = ({ chosen, reads, sent, unread, cables }: FormState) =>
  JSON.stringify([isWhole(chosen) ? chosen : null, reads, sent, unread, cables.map(pairOf).sort()]);

/** Every sequence of so many steps is walked, a read's answer counted as one. */
export const STEPS = 5;
/** So is every sequence of so many things the person does, whatever the reads between them answer. */
export const PERSON_STEPS = 4;

class Place {
  steps: { action: Action; to: Place }[] = [];
  untried: { action: Action; to: Place }[] = [];
  /** The fewest steps, and the fewest of the person's, that lead here. */
  distance = { all: Infinity, person: Infinity };
  constructor(readonly state: FormState) {}
}

const costOf = (action: Action, counts: "all" | "person") => (counts === "person" && action.does === "read" ? 0 : 1);

/** The places within reach of the start, each with the steps out of it that are to be tried. */
function placesInReach(): { start: Place; places: Place[] } {
  const places = new Map<string, Place>();
  const placeOf = (state: FormState) => {
    const known = places.get(keyOf(state)) ?? new Place(state);
    places.set(keyOf(state), known);
    return known;
  };
  const start = placeOf(START);
  for (const [counts, limit] of [["all", STEPS], ["person", PERSON_STEPS]] as const) {
    start.distance[counts] = 0;
    const queue = [start];
    for (let place = queue.shift(); place; place = queue.shift()) {
      if (place.steps.length === 0) {
        const { state } = place;
        const closed: Step = { action: { does: "close and open" }, to: opened(NOTHING) };
        place.steps = [...endsFrom(state), ...choicesFrom(state), closed].map(({ action, to }) => ({ action, to: placeOf(to) }));
      }
      for (const step of place.steps) {
        const distance = place.distance[counts] + costOf(step.action, counts);
        if (distance > limit) continue;
        if (!place.untried.includes(step)) place.untried.push(step);
        if (distance >= step.to.distance[counts]) continue;
        step.to.distance[counts] = distance;
        if (costOf(step.action, counts) === 0) queue.unshift(step.to);
        else queue.push(step.to);
      }
    }
  }
  return { start, places: [...places.values()].filter((place) => place.steps.length > 0) };
}

/** The shortest way from one place to the first that `isGoal`, over the places in reach. */
function wayFrom(from: Place, isGoal: (place: Place) => boolean): Place["steps"] | null {
  const cameBy = new Map<Place, { place: Place; step: Place["steps"][number] } | null>([[from, null]]);
  for (const place of cameBy.keys()) {
    if (isGoal(place)) {
      const way: Place["steps"] = [];
      for (let by = cameBy.get(place); by; by = cameBy.get(by.place)) way.unshift(by.step);
      return way;
    }
    for (const step of place.steps) if (!cameBy.has(step.to)) cameBy.set(step.to, { place, step });
  }
  return null;
}

/** A step that changes nothing is tried first, so that what follows it is tried after it; then the choices. */
function orderOf(place: Place, { action, to }: Place["steps"][number]): number {
  if (to === place) return 0;
  return action.does === "choose" ? 1 : action.does === "read" ? 2 : 3;
}

/** An accepted create closes the dialog, and the walk opens it again. */
export const opensAnew = (action: Action) =>
  action.does === "close and open" || (action.does === "press" && action.answer === "accepted");

/** What is chosen after a step, also where a place stands for every choice with something missing. */
function chosenAfter(action: Action, chosen: Ends): Ends {
  if (action.does === "choose") return action.to;
  return opensAnew(action) ? NOTHING : chosen;
}

/**
 * Leads through every step out of every place in reach, one after the other, each at least
 * once. `next` is null when none is left; `restart` says that a new dialog was opened.
 */
export function planWalk() {
  const { start, places } = placesInReach();
  for (const place of places) place.untried.sort((one, other) => orderOf(place, one) - orderOf(place, other));
  const steps = places.reduce((sum, { untried }) => sum + untried.length, 0);
  let here = start;
  let chosen = start.state.chosen;
  let way: Place["steps"] = [];
  return {
    places: places.length,
    steps,
    next(): { action: Action; after: FormState } | null {
      if (way.length === 0) way = here.untried.length > 0 ? [here.untried[0]] : (wayFrom(here, ({ untried }) => untried.length > 0) ?? []);
      const step = way.shift();
      if (!step) return null;
      here.untried = here.untried.filter((other) => other !== step);
      here = step.to;
      chosen = chosenAfter(step.action, chosen);
      return { action: step.action, after: { ...here.state, chosen } };
    },
    restart() {
      here = start;
      chosen = start.state.chosen;
      way = [];
    },
  };
}
