import { describe, expect, it } from "vitest";
import { GONE_REFUSAL, STATUS_WORDS } from "@/components/topology-editor/wiring/portRule";

/**
 * The guard for TOPO-WIRE-9 (CONVENTIONS, Topology canvas): which ports take a
 * line, which pairs may be joined, and the words for a refusal come from the port
 * picker (`src/components/topology-editor/wiring/`), never from the dialog that
 * uses it.
 *
 * Every file under `src/` that is not a test and not in the picker's own folder is
 * read as text, comments blanked, strings kept, each run of white space read as one
 * space. It fails when such a file:
 *
 * - reads a device's ports, by a call of `usePorts(`, `fetchPorts(`, or
 *   `usePortAvailability(`, and is not in `PORT_READERS` below. An entry says that
 *   the file picks ports, and then it must call one of the picker's judgments,
 *   `usePortPicker(`, `portVisuals(`, or `pairRefusal(`; or it says why it picks
 *   none;
 * - reads the port id of a line on the canvas, as a property (`.source_port_id`,
 *   `?.target_port_id`) or in brackets (`["source_port_id"]`): a file that does so
 *   judges by itself which ports the canvas uses, and misses a line that names its
 *   port and holds no id. `wiredPortsOf` answers that. Writing the key of a new line
 *   (`source_port_id: port.id`) is no read;
 * - writes one of the statuses that take no line as a string (`"session-wired"`,
 *   `"canvas-wired"`, `"backbone"`, in any quotes);
 * - writes one of the picker's sentences (`WORDS` below) in a string or as text.
 *
 * What it misses: a port list that reaches a file by another way (a prop, a query
 * cache read, a request through `apiClient`), a call under another name (an import
 * renamed with `as`, a call with a type argument), a reader handed on and not called
 * (`ids.map(fetchPorts)`), an optional call (`fetchPorts?.(id)`), a listed picker that
 * calls a judgment and then does not follow it, a line's port id taken out by
 * destructuring, a file that judges a line's ports by their names (other files read
 * those names to show a line or to compare two canvases), a comparison with `"free"`, a
 * sentence in other words or put together from pieces, the code from a `/*` inside a
 * string (`accept="text/*"`) to the end of the next comment, and a file inside the
 * picker's folder.
 * What it wrongly reports: the words in a string that is not about ports
 * (`"backbone"` as any other value), an assignment to a line's port id
 * (`data.source_port_id = id`), and a `//` inside a string, which hides the
 * rest of its line from the scan unless a colon stands before it. The tables in
 * `PortPicker.test.tsx`, `portRule.test.tsx`, and `PortPickerReads.test.tsx` prove
 * the rule itself; this scan only keeps the next dialog from having its own.
 */

const PICKER_FOLDER = "/src/components/topology-editor/wiring/";

const sources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx", "!/src/test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
});

const PICKS = "picks ports";

/** Every file outside the picker that reads a device's ports. The list may only shrink or name a new dialog. */
const PORT_READERS: Record<string, string> = {
  "/src/components/topology-editor/WiringDialog.tsx": PICKS,
  "/src/components/topology-editor/QuickConnectPopover.tsx": PICKS,
  "/src/components/topology-editor/ElementAttachDialog.tsx": PICKS,
  "/src/components/admin/connections/MultiConnectDialog.tsx": PICKS,
  "/src/components/admin/connections/CreateConnectionDialog.tsx": PICKS,
  "/src/api/ports.ts": "defines the two reads",
  "/src/components/devices/PortsSection.tsx": "lists a device's ports to read, add, and delete",
  "/src/components/reservations/ReservationInventoryTab.tsx": "lists a device's ports to read",
  "/src/pages/InventoryPage.tsx": "lists a device's ports to read, and copies them to a new device",
};

const STATUSES = Object.keys(STATUS_WORDS);
const WORDS = [
  ...Object.values(STATUS_WORDS).flatMap((words) => Object.values(words)),
  GONE_REFUSAL,
  "Cannot connect a port to itself",
  "Pick a device on each side",
  "No free ports left to pair",
  "Need at least two free ports to pair",
  "selected. Click a port",
  "Drag from one port to another",
  "Release on a highlighted port",
];

function codeOf(text: string): string {
  return text
    .replace(/\/\*[\s\S]*?\*\//g, " ")
    .replace(/(^|[^:])\/\/.*$/gm, "$1")
    .replace(/\s+/g, " ");
}

const readsPorts = (code: string) => /\b(usePorts|fetchPorts|usePortAvailability) ?\(/.test(code);
const readsALinesPortId = (code: string) => /(\.|[\w)\].]\[ ?\W)(source|target)_port_id\b/.test(code);
const asksThePicker = (code: string) => /\b(usePortPicker|portVisuals|pairRefusal) ?\(/.test(code);

/** What this file decides or words that is the picker's. */
function problems(path: string, text: string): string[] {
  if (path.startsWith(PICKER_FOLDER)) return [];
  const code = codeOf(text);
  const found: string[] = [];
  if (readsPorts(code)) {
    if (!(path in PORT_READERS)) found.push("reads ports and is not listed");
    else if (PORT_READERS[path] === PICKS && !asksThePicker(code)) found.push("picks ports by a rule of its own");
  }
  if (readsALinesPortId(code)) found.push("reads the port id of a line");
  for (const status of STATUSES) {
    if (new RegExp(`(["'\`])${status}\\1`).test(code)) found.push(`writes the status ${status}`);
  }
  for (const words of WORDS) {
    if (code.includes(words)) found.push(`writes "${words}"`);
  }
  return found;
}

describe("a dialog that picks ports takes the rule and its words from the port picker", () => {
  it("finds the files it is meant to read", () => {
    expect(sources[`${PICKER_FOLDER}portRule.tsx`]).toBeDefined();
    for (const path of Object.keys(PORT_READERS)) expect(sources[path], path).toBeDefined();
  });

  it("no file outside the picker has a rule or words of its own", () => {
    const offenders = Object.entries(sources).flatMap(([path, text]) =>
      problems(path, text).map((problem) => `${path}: ${problem}`),
    );
    expect(offenders).toEqual([]);
  });

  it("every listed reader still reads ports, so the list never outlives its reason", () => {
    expect(Object.keys(PORT_READERS).filter((path) => !readsPorts(codeOf(sources[path])))).toEqual([]);
  });

  it("every sentence it looks for is still the picker's", () => {
    const picker = Object.entries(sources)
      .filter(([path]) => path.startsWith(PICKER_FOLDER))
      .map(([, text]) => codeOf(text))
      .join(" ");
    expect(WORDS.filter((words) => !picker.includes(words))).toEqual([]);
  });
});

describe("the scan itself", () => {
  const NEW = "/src/components/New.tsx";
  const WIRING = "/src/components/topology-editor/WiringDialog.tsx";

  it.each([
    [NEW, "const q = usePorts(id);", "reads ports and is not listed"],
    [NEW, "const a = usePortAvailability (a, b);", "reads ports and is not listed"],
    [NEW, "await fetchPorts(id)", "reads ports and is not listed"],
    [WIRING, "usePortAvailability(a, b); const free = ports.filter(isFree);", "picks ports by a rule of its own"],
    [NEW, "if (e.source === node && e.data?.source_port_id) ids.add(e.data.source_port_id);", "reads the port id of a line"],
    [NEW, "const id = e.data?.target_port_id;", "reads the port id of a line"],
    [NEW, 'const id = data["source_port_id"];', "reads the port id of a line"],
    [NEW, "const id = edge.data?.['target_port_id'];", "reads the port id of a line"],
    [NEW, "map.set(id, { status: 'canvas-wired' })", "writes the status canvas-wired"],
    [NEW, 'if (status === "backbone") return;', "writes the status backbone"],
    [NEW, 'toast.error("Cannot connect a port to itself")', 'writes "Cannot connect a port to itself"'],
    [
      NEW,
      "<p>{name} is no longer\n        available; pick a port again</p>",
      'writes "is no longer available; pick a port again"',
    ],
  ])("reports, in %s: %s", (path, code, problem) => {
    expect(problems(path, code)).toEqual([problem]);
  });

  it.each([
    [WIRING, "usePortAvailability(a, b); const picker = usePortPicker({});"],
    ["/src/pages/InventoryPage.tsx", "const q = usePorts(id);"],
    [NEW, "import { usePorts } from '@/api/ports';"],
    [NEW, "// usePorts(id) was here\n/* a port is never \"backbone\" */"],
    [NEW, "const queryClientPorts = reusePorts(id);"],
    [NEW, "const backbone = port.backbone;"],
    [NEW, "addEdge({ source_port_id: line.sourcePortId, target_port_id: port.id });"],
    [NEW, "const label = `${data.source_port_name} to ${data.target_port_name}`;"],
    [NEW, 'const KEYS = ["source_port_id", "target_port_id"];'],
    [NEW, "interface LayerEdgeData { source_port_id?: string }"],
    [`${PICKER_FOLDER}portRule.tsx`, 'const s = "backbone"; usePorts(id);'],
  ])("passes, in %s: %s", (path, code) => {
    expect(problems(path, code)).toEqual([]);
  });

  // The limits the comment above names, so that it stays true.
  it.each([
    ["a renamed import", "import { usePorts as read } from '@/api/ports'; read(id);"],
    ["a call with a type argument", "usePortAvailability<T>(a, b);"],
    ["a reader handed on", "ids.map(fetchPorts)"],
    ["an optional call", "fetchPorts?.(id)"],
    ["code after a comment's start in a string", '<input accept="text/*" />; usePorts(id); /* a comment */'],
    ["a line's port id taken by destructuring", "const { source_port_id: id } = edge.data;"],
    ["a line's ports judged by name", "if (e.data?.source_port_name) used.add(e.data.source_port_name);"],
    ["a comparison with free", 'visual.status === "free"'],
    ["a sentence from pieces", '"Cannot connect " + "a port to itself"'],
  ])("does not see %s", (_what, code) => {
    expect(problems(NEW, code)).toEqual([]);
  });
});
