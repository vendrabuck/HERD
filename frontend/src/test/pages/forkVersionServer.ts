import { http, HttpResponse } from "msw";

// A reservations service with one reservation and its fork, for the tests of a Commit that
// names its version. It stores drafts and versions, and judges a save as cabling does
// (TOPO-ORDER-4): refused when a version its canvas was not made from wired other lines.

const AT = "2026-06-01T00:00:00.000Z";

export const INSTANCES_TEXT =
  "This canvas does not show every dynamic instance of the reservation, so nothing was saved. Reload the page, then commit again.";

export interface ForkStart {
  /** The lines of version 1, each named by its two devices. */
  lines: string[];
  booked: string[];
  instances?: string[];
}

interface Origin {
  version: number;
  canvas_id?: string;
}
type Canvas = ReturnType<Fork["canvas"]>;
interface Version {
  canvas: Canvas;
  canvas_id?: string;
}

const device = (id: string) => ({
  id,
  name: `name-of-${id}`,
  topology_type: id.startsWith("vm") ? "CLOUD" : "PHYSICAL",
});
const linesOf = (canvas: Canvas) => canvas.edges.map((e) => `${e.source}${e.target}`).sort();

class Fork {
  rid = crypto.randomUUID();
  booked: string[];
  versions: Version[];
  draft: { canvas: Canvas; from: number };
  drawn: string[];
  undrawn: string[] = [];
  saves: { canvas: Canvas; made_from: Origin; status: number }[] = [];
  drafts: { canvas: Canvas; made_from: Origin }[] = [];
  restores: { version: string; made_from: Origin }[] = [];
  patches: string[][] = [];
  saysOrigin = true;
  loseNextAnswer = false;
  releasedRoutes: unknown[] = [];
  releasedLines: unknown[] | null = null;
  beforeSave: () => Promise<unknown> = () => Promise.resolve();
  answerNextSave: (() => Response) | null = null;
  answerNextRestore: (() => Response) | null = null;

  constructor(private readonly given: ForkStart) {
    this.booked = [...given.booked];
    this.drawn = given.booked.filter((id) => !given.instances?.includes(id));
    this.versions = [{ canvas: this.canvas(...given.lines) }];
    this.draft = { canvas: this.complete(this.versions[0].canvas), from: 1 };
  }

  /** A canvas of every device of the start, and of each end of a line, with these lines. */
  canvas(...lines: string[]) {
    const ids = [...new Set([...this.drawn, ...lines.join("")])];
    return {
      nodes: ids.map((id) => ({
        id,
        type: "deviceNode",
        position: { x: 0, y: 0 },
        data: { device: device(id) },
      })),
      edges: lines.map((line) => ({
        id: `e-${line}`,
        source: line[0],
        target: line[1],
        data: { layer: "L2", source_port_name: `to-${line[1]}`, target_port_name: `to-${line[0]}` },
      })),
      selectedEdgeLayer: "L2",
    };
  }

  wired = () => linesOf(this.versions.at(-1)!.canvas);

  anotherEditorCommits(...lines: string[]) {
    this.versions.push({ canvas: this.canvas(...lines), canvas_id: crypto.randomUUID() });
    this.draft = { canvas: this.versions.at(-1)!.canvas, from: this.versions.length };
  }

  private complete(canvas: Canvas): Canvas {
    const there = canvas.nodes.map((n) => n.id);
    const missing = (this.given.instances ?? []).filter((id) => !there.includes(id));
    const nodes = missing.map((id) => ({
      id,
      type: "deviceNode",
      position: { x: 500, y: 0 },
      data: { device: device(id) },
    }));
    return { ...canvas, nodes: [...canvas.nodes, ...nodes] };
  }

  private seen({ version, canvas_id }: Origin): number {
    const own = this.versions.flatMap((v, i) => (canvas_id && v.canvas_id === canvas_id ? [i + 1] : []));
    return Math.max(version, ...own);
  }

  private refusal(canvas: Canvas, made_from: Origin) {
    const wired = this.wired();
    const base = this.versions[this.seen(made_from) - 1];
    if (base && linesOf(base.canvas).join() === wired.join()) return null;
    return {
      error: "fork_version_changed",
      message: "A newer version was committed",
      current_version: this.versions.length,
      current_version_id: `fv-${this.versions.length}`,
      released_lines:
        this.releasedLines ??
        wired
          .filter((line) => !linesOf(canvas).includes(line))
          .map(([a, b]) => ({ device_a_id: a, port_a: `to-${b}`, device_b_id: b, port_b: `to-${a}` })),
      released_routes: this.releasedRoutes,
    };
  }

  private reservation = () => ({
    id: this.rid,
    user_id: "u",
    owner_name: "u",
    device_ids: this.booked,
    device_added_at: Object.fromEntries(this.booked.map((id) => [id, AT])),
    dynamic_requests: (this.given.instances ?? []).map((id) => ({ id: `r-${id}`, template_id: "t" })),
    topology_id: null,
    topology_type: "PHYSICAL",
    purpose: "p",
    start_time: AT,
    end_time: "2026-06-02T00:00:00Z",
    status: "ACTIVE",
    created_at: AT,
  });

  private version = (number: number) => ({
    id: `fv-${number}`,
    fork_id: "fork-1",
    version_number: number,
    restored_from_id: null,
    created_at: AT,
  });

  get handlers() {
    const base = `/api/reservations/${this.rid}`;
    const stored = { id: "fork-1", valid: true, invalid_edges: [] };
    const numberOf = (id: unknown) => Number(String(id).slice(3));
    return [
      http.get(`${base}/fork`, () =>
        HttpResponse.json({
          id: "fork-1",
          reservation_id: this.rid,
          parent_topology_id: null,
          parent_version_id: null,
          status: "ACTIVE",
          canvas_data: {
            ...this.draft.canvas,
            nodes: this.draft.canvas.nodes.filter((n) => !this.undrawn.includes(n.id)),
          },
          ...(this.saysOrigin ? { draft_from_version: this.draft.from } : {}),
          created_at: AT,
          updated_at: AT,
          connections: [],
          l3_routes: [],
          versions: this.versions.map((_v, index) => this.version(index + 1)).reverse(),
          draft_restored_from_id: null,
        }),
      ),
      http.get(`${base}/fork/versions/:id`, ({ params }) => {
        const number = numberOf(params.id);
        return HttpResponse.json({ ...this.version(number), canvas_data: this.versions[number - 1].canvas });
      }),
      http.post(`${base}/fork/versions/:id/restore`, async ({ params, request }) => {
        const { made_from } = (await request.json()) as { made_from: Origin };
        this.restores.push({ version: String(params.id), made_from });
        const answer = this.answerNextRestore;
        this.answerNextRestore = null;
        if (answer) return answer();
        const number = numberOf(params.id);
        this.draft = {
          canvas: this.complete(this.versions[number - 1].canvas),
          from: Math.max(number, this.seen(made_from)),
        };
        return HttpResponse.json({ ...stored, draft_restored_from_id: params.id });
      }),
      http.put(`${base}/fork/canvas`, async ({ request }) => {
        const body = (await request.json()) as { canvas_data: Canvas; made_from: Origin };
        this.drafts.push({ canvas: body.canvas_data, made_from: body.made_from });
        this.draft = { canvas: this.complete(body.canvas_data), from: this.seen(body.made_from) };
        return HttpResponse.json(stored);
      }),
      http.post(`${base}/fork/save`, async ({ request }) => {
        const { canvas_data: canvas, made_from } = (await request.json()) as {
          canvas_data: Canvas;
          made_from: Origin;
        };
        await this.beforeSave();
        const ends = (status: number) => this.saves.push({ canvas, made_from, status });
        const answer = this.answerNextSave;
        this.answerNextSave = null;
        if (answer) {
          const response = answer();
          ends(response.status);
          return response;
        }
        const detail = this.refusal(canvas, made_from);
        if (detail) {
          ends(409);
          return HttpResponse.json({ detail }, { status: 409 });
        }
        this.versions.push({ canvas, canvas_id: made_from.canvas_id });
        this.draft = { canvas, from: this.versions.length };
        if (this.loseNextAnswer) {
          this.loseNextAnswer = false;
          ends(504);
          return new HttpResponse("Gateway Timeout", { status: 504 });
        }
        ends(200);
        return HttpResponse.json({
          fork_id: "fork-1",
          version_number: this.versions.length,
          released: [],
          built: [],
          unchanged_count: 0,
        });
      }),
      http.patch(base, async ({ request }) => {
        this.booked = ((await request.json()) as { device_ids: string[] }).device_ids;
        this.patches.push(this.booked);
        return HttpResponse.json(this.reservation());
      }),
      http.get(base, () => HttpResponse.json(this.reservation())),
      http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        const ids = ((await request.json()) as { device_ids: string[] }).device_ids;
        return HttpResponse.json({
          items: ids.map((id) => ({
            ...device(id),
            connection_type: id.startsWith("vm") ? "Hypervisor" : "Management",
            request_id: id.startsWith("vm") ? `r-${id}` : null,
          })),
        });
      }),
    ];
  }
}

export type { Fork };
export const startFork = (given: ForkStart) => new Fork(given);
