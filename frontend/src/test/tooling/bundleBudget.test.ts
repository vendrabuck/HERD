import { describe, expect, it } from "vitest";
import {
  BUDGET,
  ENTRY_PAGES,
  LAZY_MODULES,
  MAX_CHUNK_BYTES,
  MAX_INITIAL_BYTES,
  bundleBudgetPlugin,
  bundleBudgetProblems,
  initialChunks,
  type BuiltChunk,
} from "../../../tooling/bundleBudget";
import viteConfig from "../../../vite.config";

// Issue #1340: the bundle budget the production build enforces. These tests
// feed the check built chunk graphs, so each rule is proven to fail on a
// breaking graph and to pass the graph one step short of breaking it.

const ROOT = "/repo/frontend";

function chunk(fileName: string, over: Partial<BuiltChunk> = {}): BuiltChunk {
  return { fileName, isEntry: false, imports: [], moduleIds: [], bytes: 1000, ...over };
}

// The shape the real build has: an entry that statically imports a vendor and
// a shared chunk, and lazy page chunks reached only through dynamic imports.
function healthyGraph(): BuiltChunk[] {
  return [
    chunk("assets/index.js", {
      isEntry: true,
      imports: ["assets/vendor.js", "assets/cn.js"],
      moduleIds: [
        `${ROOT}/src/main.tsx`,
        `${ROOT}/src/routes.tsx`,
        ...ENTRY_PAGES.map((p) => `${ROOT}/src/pages/${p}.tsx`),
      ],
      bytes: 99_000,
    }),
    chunk("assets/vendor.js", {
      moduleIds: [`${ROOT}/node_modules/react-dom/cjs/react-dom-client.production.js`],
      bytes: 314_000,
    }),
    chunk("assets/cn.js", { imports: ["assets/vendor.js"], moduleIds: [`${ROOT}/src/lib/cn.ts`] }),
    chunk("assets/TopologyEditorPage.js", {
      imports: ["assets/xyflow.js", "assets/vendor.js"],
      moduleIds: [
        `${ROOT}/src/pages/TopologyEditorPage.tsx`,
        `${ROOT}/src/components/topology-editor/RoutingPanel.tsx`,
      ],
      bytes: 125_000,
    }),
    chunk("assets/xyflow.js", {
      imports: ["assets/vendor.js"],
      moduleIds: [`${ROOT}/node_modules/@xyflow/react/dist/esm/index.js`],
      bytes: 246_000,
    }),
    chunk("assets/UsersPage.js", { moduleIds: [`${ROOT}/src/pages/admin/UsersPage.tsx`] }),
    chunk("assets/ReportingPage.js", { moduleIds: [`${ROOT}/src/pages/ReportingPage.tsx`] }),
    chunk("assets/ReservationCalendarPage.js", {
      moduleIds: [`${ROOT}/src/pages/ReservationCalendarPage.tsx`],
    }),
  ];
}

function withChunk(graph: BuiltChunk[], name: string, change: Partial<BuiltChunk>): BuiltChunk[] {
  return graph.map((c) => (c.fileName === name ? { ...c, ...change } : c));
}

function adding(graph: BuiltChunk[], name: string, moduleId: string): BuiltChunk[] {
  return graph.map((c) => (c.fileName === name ? { ...c, moduleIds: [...c.moduleIds, moduleId] } : c));
}

describe("initialChunks", () => {
  it("is the entries plus every chunk their static imports reach, transitively", () => {
    expect(initialChunks(healthyGraph()).sort()).toEqual(
      ["assets/cn.js", "assets/index.js", "assets/vendor.js"].sort(),
    );
  });

  it("follows a chain of static imports more than one chunk deep", () => {
    const graph = [
      chunk("a.js", { isEntry: true, imports: ["b.js"] }),
      chunk("b.js", { imports: ["c.js"] }),
      chunk("c.js"),
      chunk("lazy.js"),
    ];
    expect(initialChunks(graph).sort()).toEqual(["a.js", "b.js", "c.js"]);
  });

  it("terminates on an import cycle", () => {
    const graph = [
      chunk("a.js", { isEntry: true, imports: ["b.js"] }),
      chunk("b.js", { imports: ["a.js"] }),
    ];
    expect(initialChunks(graph).sort()).toEqual(["a.js", "b.js"]);
  });
});

describe("bundleBudgetProblems: lazy modules stay out of the initial load", () => {
  it("passes the healthy graph", () => {
    expect(bundleBudgetProblems(healthyGraph())).toEqual([]);
  });

  // Every module class the issue names, put into every chunk the initial load
  // fetches: the entry itself and the chunks it reaches statically.
  const lazyModules: [string, string][] = [
    ["@xyflow/react", "/node_modules/@xyflow/react/dist/esm/index.js"],
    ["@xyflow/system", "/node_modules/@xyflow/system/dist/esm/index.js"],
    ["the topology editor page", "/src/pages/TopologyEditorPage.tsx"],
    ["a topology editor component", "/src/components/topology-editor/RoutingPanel.tsx"],
    ["the reporting page", "/src/pages/ReportingPage.tsx"],
    ["the calendar page", "/src/pages/ReservationCalendarPage.tsx"],
    ["an admin page", "/src/pages/admin/UsersPage.tsx"],
    ["a main page under the layout", "/src/pages/InventoryPage.tsx"],
  ];
  const initialNames = ["assets/index.js", "assets/vendor.js", "assets/cn.js"];

  for (const [label, path] of lazyModules) {
    it.each(initialNames)(`fails when ${label} is in %s`, (name) => {
      const problems = bundleBudgetProblems(adding(healthyGraph(), name, ROOT + path));
      expect(problems).toHaveLength(1);
      expect(problems[0]).toContain(ROOT + path);
      expect(problems[0]).toContain(`is in ${name}, which the initial load fetches`);
    });
  }

  it("fails when the entry starts importing the xyflow chunk statically", () => {
    // The xyflow chunk is shrunk so the initial-load budget stays met and
    // only the lazy-module rule is broken.
    const graph = withChunk(
      withChunk(healthyGraph(), "assets/cn.js", { imports: ["assets/vendor.js", "assets/xyflow.js"] }),
      "assets/xyflow.js",
      { bytes: 1000 },
    );
    expect(bundleBudgetProblems(graph)).toEqual([
      `@xyflow/react (${ROOT}/node_modules/@xyflow/react/dist/esm/index.js) is in assets/xyflow.js, which the initial load fetches`,
    ]);
  });

  it("passes the entry pages, and only those, inside the initial load", () => {
    for (const page of ENTRY_PAGES) {
      expect(bundleBudgetProblems(adding(healthyGraph(), "assets/cn.js", `${ROOT}/src/pages/${page}.tsx`))).toEqual([]);
    }
    // A name that only starts like an entry page is a lazy page.
    expect(
      bundleBudgetProblems(adding(healthyGraph(), "assets/cn.js", `${ROOT}/src/pages/LoginPageHelp.tsx`)),
    ).toHaveLength(1);
    expect(
      bundleBudgetProblems(adding(healthyGraph(), "assets/cn.js", `${ROOT}/src/pages/admin/LoginPage.tsx`)),
    ).toHaveLength(1);
  });

  it("matches an id with a query or Windows separators", () => {
    expect(
      bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", `${ROOT}/src/pages/admin/AboutPage.tsx?raw`)),
    ).toHaveLength(1);
    expect(
      bundleBudgetProblems(
        adding(healthyGraph(), "assets/index.js", "C:\\repo\\frontend\\node_modules\\@xyflow\\react\\index.js"),
      ),
    ).toHaveLength(1);
  });

  it("names a statically imported chunk the bundle does not hold", () => {
    const graph = withChunk(healthyGraph(), "assets/index.js", {
      imports: ["assets/vendor.js", "assets/cn.js", "assets/gone.js"],
    });
    expect(bundleBudgetProblems(graph)).toEqual([
      "the initial load imports assets/gone.js, which the bundle does not hold",
    ]);
  });

  it("fails a bundle with no entry chunk", () => {
    const graph = healthyGraph().map((c) => ({ ...c, isEntry: false }));
    expect(bundleBudgetProblems(graph)).toEqual(["the bundle has no entry chunk"]);
  });
});

describe("bundleBudgetProblems: sizes", () => {
  it("limits every chunk to Vite's default 500 kB warning limit, the entry included", () => {
    expect(MAX_CHUNK_BYTES).toBe(500_000);
    // The lazy chunks: one over the limit fails, exactly at it passes.
    for (const name of ["assets/xyflow.js", "assets/TopologyEditorPage.js", "assets/UsersPage.js"]) {
      expect(bundleBudgetProblems(withChunk(healthyGraph(), name, { bytes: MAX_CHUNK_BYTES }))).toEqual([]);
      expect(bundleBudgetProblems(withChunk(healthyGraph(), name, { bytes: MAX_CHUNK_BYTES + 1 }))).toEqual([
        `chunk ${name} is 500.00 kB, over the 500.00 kB limit`,
      ]);
    }
  });

  it("names the entry chunk when it is the one over the limit", () => {
    // The vendor chunk shrinks so only the per-chunk rule is broken.
    const graph = withChunk(
      withChunk(healthyGraph(), "assets/vendor.js", { bytes: 1000 }),
      "assets/index.js",
      { bytes: MAX_CHUNK_BYTES + 1 },
    );
    expect(bundleBudgetProblems(graph)).toEqual([
      "entry chunk assets/index.js is 500.00 kB, over the 500.00 kB limit",
    ]);
  });

  it("budgets the initial load as a whole, not only the entry chunk", () => {
    const sizes = (graph: BuiltChunk[]) =>
      initialChunks(graph).reduce((sum, n) => sum + graph.find((c) => c.fileName === n)!.bytes, 0);
    const base = healthyGraph();
    const spare = MAX_INITIAL_BYTES - sizes(base);
    expect(spare).toBeGreaterThan(0);
    // Grown to exactly the budget through a chunk the entry imports: passes.
    const atBudget = withChunk(base, "assets/cn.js", { bytes: 1000 + spare });
    expect(sizes(atBudget)).toBe(MAX_INITIAL_BYTES);
    expect(bundleBudgetProblems(atBudget)).toEqual([]);
    // One byte more: fails, though every chunk is under its own limit.
    const over = withChunk(base, "assets/cn.js", { bytes: 1001 + spare });
    expect(bundleBudgetProblems(over)).toEqual([
      "the initial load is 600.00 kB, over the 600.00 kB budget",
    ]);
    // The same bytes in a lazy chunk do not count against the initial load.
    expect(bundleBudgetProblems(withChunk(base, "assets/UsersPage.js", { bytes: 1001 + spare }))).toEqual([]);
  });

  it("reports every problem at once", () => {
    const graph = adding(
      withChunk(healthyGraph(), "assets/xyflow.js", { bytes: MAX_CHUNK_BYTES + 1 }),
      "assets/index.js",
      `${ROOT}/src/pages/ReportingPage.tsx`,
    );
    expect(bundleBudgetProblems(graph)).toHaveLength(2);
  });

  it("the default limits are the exported constants", () => {
    expect(BUDGET).toEqual({
      lazyModules: LAZY_MODULES,
      maxChunkBytes: MAX_CHUNK_BYTES,
      maxInitialBytes: MAX_INITIAL_BYTES,
    });
  });
});

describe("bundleBudgetPlugin", () => {
  type Bundle = Parameters<ReturnType<typeof bundleBudgetPlugin>["generateBundle"]>[1];

  function outputOf(graph: BuiltChunk[]): Bundle {
    const bundle: Bundle = { "assets/index.css": { type: "asset" } };
    for (const c of graph) {
      bundle[c.fileName] = {
        type: "chunk",
        fileName: c.fileName,
        isEntry: c.isEntry,
        imports: [...c.imports],
        moduleIds: [...c.moduleIds],
        code: "x".repeat(c.bytes),
      };
    }
    return bundle;
  }

  function run(bundle: Bundle): string | undefined {
    let message: string | undefined;
    const context = {
      error: (m: string): never => {
        message = m;
        throw new Error(m);
      },
    };
    try {
      bundleBudgetPlugin().generateBundle.call(context, {}, bundle);
    } catch {
      // the failure is read from `message`
    }
    return message;
  }

  it("runs at build time only", () => {
    expect(bundleBudgetPlugin()).toMatchObject({ name: "herd-bundle-budget", apply: "build" });
  });

  it("passes a healthy bundle and ignores assets", () => {
    expect(run(outputOf(healthyGraph()))).toBeUndefined();
  });

  it("fails the build with every problem listed", () => {
    const bundle = outputOf(
      adding(healthyGraph(), "assets/index.js", `${ROOT}/src/pages/admin/GrantsPage.tsx`),
    );
    expect(run(bundle)).toBe(
      "Bundle budget (frontend/tooling/bundleBudget.ts, issue #1340):\n" +
        `- a page that loads lazily (every page under AppLayout) (${ROOT}/src/pages/admin/GrantsPage.tsx) is in assets/index.js, which the initial load fetches`,
    );
  });

  it("measures a chunk in UTF-8 bytes, not characters", () => {
    const bundle = outputOf(withChunk(healthyGraph(), "assets/UsersPage.js", { bytes: 0 }));
    // 250,001 two-byte characters: 500,002 bytes, over the limit.
    (bundle["assets/UsersPage.js"] as { code: string }).code = "\u00e9".repeat(250_001);
    expect(run(bundle)).toContain("chunk assets/UsersPage.js is 500.00 kB, over the 500.00 kB limit");
  });

  it("is in vite.config.ts's plugin list", () => {
    const names = (viteConfig.plugins ?? []).flat().map((p) => (p as { name?: string } | null)?.name);
    expect(names).toContain("herd-bundle-budget");
  });

  it("vite.config.ts no longer raises the chunk size warning limit", () => {
    expect(viteConfig.build?.chunkSizeWarningLimit).toBeUndefined();
  });
});
