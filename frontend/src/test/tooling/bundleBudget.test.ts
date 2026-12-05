import { describe, expect, it } from "vitest";
import {
  BUDGET,
  EAGER_COMPONENT_DIRS,
  ENTRY_PAGES,
  LAZY_COMPONENT_DIRS,
  LAZY_MODULES,
  MAX_CHUNK_BYTES,
  MAX_INITIAL_BYTES,
  bundleBudgetPlugin,
  bundleBudgetProblems,
  initialChunks,
  initialImportChains,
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

  // d.js is reached directly and through b.js and c.js; both import orders,
  // so a depth-first walk takes the long way in one of them.
  it.each([[["b.js", "d.js"]], [["d.js", "b.js"]]])(
    "maps each initial chunk to a shortest chain of static imports from an entry (entry imports %j)",
    (imports) => {
      const graph = [
        chunk("a.js", { isEntry: true, imports }),
        chunk("b.js", { imports: ["c.js"] }),
        chunk("c.js", { imports: ["d.js"] }),
        chunk("d.js"),
        chunk("lazy.js"),
      ];
      expect(Object.fromEntries(initialImportChains(graph))).toEqual({
        "a.js": ["a.js"],
        "b.js": ["a.js", "b.js"],
        "c.js": ["a.js", "b.js", "c.js"],
        "d.js": ["a.js", "d.js"],
      });
    },
  );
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
    ["the reporting page", "/src/pages/ReportingPage.tsx"],
    ["the calendar page", "/src/pages/ReservationCalendarPage.tsx"],
    ["an admin page", "/src/pages/admin/UsersPage.tsx"],
    ["a main page under the layout", "/src/pages/InventoryPage.tsx"],
    // A component of every directory only lazy pages import, one level down
    // too (admin/connections, topology-editor/nodes).
    ...LAZY_COMPONENT_DIRS.map((dir): [string, string] => [
      `a ${dir} component`,
      `/src/components/${dir}/Widget.tsx`,
    ]),
    ["a nested admin component", "/src/components/admin/connections/Widget.tsx"],
    ["a nested topology editor component", "/src/components/topology-editor/nodes/Widget.tsx"],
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
      `@xyflow/react (${ROOT}/node_modules/@xyflow/react/dist/esm/index.js) is in assets/xyflow.js, which the initial load fetches (static imports assets/index.js to assets/cn.js to assets/xyflow.js)`,
    ]);
  });

  it("names the chunk that holds the module and how the entry reaches it", () => {
    const module = `${ROOT}/src/components/admin/UserManagementTable.tsx`;
    expect(bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", module))).toEqual([
      `a module of src/components/admin/, a LAZY_COMPONENT_DIRS directory only lazy pages may import (${module}) is in assets/index.js, which the initial load fetches (an entry chunk)`,
    ]);
    expect(bundleBudgetProblems(adding(healthyGraph(), "assets/vendor.js", module))).toEqual([
      `a module of src/components/admin/, a LAZY_COMPONENT_DIRS directory only lazy pages may import (${module}) is in assets/vendor.js, which the initial load fetches (static imports assets/index.js to assets/vendor.js)`,
    ]);
  });

  it("tells a page outside ENTRY_PAGES to load lazily or join ENTRY_PAGES", () => {
    const page = `${ROOT}/src/pages/ReportingPage.tsx`;
    expect(bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", page))).toEqual([
      `a page outside ENTRY_PAGES, which must load lazily or be added to ENTRY_PAGES (${page}) is in assets/index.js, which the initial load fetches (an entry chunk)`,
    ]);
  });

  it("does not judge the eager component directories or a file directly in src/components/", () => {
    for (const dir of EAGER_COMPONENT_DIRS) {
      expect(
        bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", `${ROOT}/src/components/${dir}/Widget.tsx`)),
      ).toEqual([]);
    }
    // A documented limit: a top-level component file is not judged.
    expect(
      bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", `${ROOT}/src/components/guards.tsx`)),
    ).toEqual([]);
    // A directory whose name only starts like a lazy one is not matched.
    expect(
      bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", `${ROOT}/src/components/adminish/Widget.tsx`)),
    ).toEqual([]);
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

  it("judges an entry page's id with a query suffix by its path: still an entry page", () => {
    for (const page of ENTRY_PAGES) {
      expect(
        bundleBudgetProblems(adding(healthyGraph(), "assets/index.js", `${ROOT}/src/pages/${page}.tsx?used`)),
      ).toEqual([]);
    }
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

describe("src/components/ directories", () => {
  // Every file under src/components/, by path; the modules are not loaded.
  const componentFiles = Object.keys(import.meta.glob("/src/components/**/*"));
  const directories = Array.from(
    new Set(
      componentFiles
        .map((file) => file.split("/"))
        .filter((parts) => parts.length > 4)
        .map((parts) => parts[3]),
    ),
  ).sort();

  it("reads the real tree", () => {
    expect(directories).toEqual(expect.arrayContaining(["admin", "layout", "topology-editor", "ui"]));
  });

  it("each is in LAZY_COMPONENT_DIRS or EAGER_COMPONENT_DIRS, so a new one is never missed silently", () => {
    const classified = new Set<string>([...LAZY_COMPONENT_DIRS, ...EAGER_COMPONENT_DIRS]);
    const unclassified = directories.filter((dir) => !classified.has(dir));
    expect(
      unclassified.map(
        (dir) =>
          `src/components/${dir}/ is in neither list: add it to LAZY_COMPONENT_DIRS in ` +
          "frontend/tooling/bundleBudget.ts if only lazy pages import it, or to " +
          "EAGER_COMPONENT_DIRS if the entry's own code (the layout, the sign-in pages) does",
      ),
    ).toEqual([]);
  });

  it("names only directories that exist, and none in both lists", () => {
    expect([...LAZY_COMPONENT_DIRS, ...EAGER_COMPONENT_DIRS].filter((d) => !directories.includes(d))).toEqual([]);
    expect(LAZY_COMPONENT_DIRS.filter((d) => (EAGER_COMPONENT_DIRS as readonly string[]).includes(d))).toEqual([]);
  });
});

describe("bundleBudgetProblems: sizes", () => {
  it("limits every chunk to Vite's default 500 kB warning limit, the entry included", () => {
    expect(MAX_CHUNK_BYTES).toBe(500_000);
    // The lazy chunks: one over the limit fails, exactly at it passes.
    for (const name of ["assets/xyflow.js", "assets/TopologyEditorPage.js", "assets/UsersPage.js"]) {
      expect(bundleBudgetProblems(withChunk(healthyGraph(), name, { bytes: MAX_CHUNK_BYTES }))).toEqual([]);
      expect(bundleBudgetProblems(withChunk(healthyGraph(), name, { bytes: MAX_CHUNK_BYTES + 1 }))).toEqual([
        `chunk ${name} is 500001 bytes (500.00 kB), over the 500000 bytes (500.00 kB) limit`,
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
      "entry chunk assets/index.js is 500001 bytes (500.00 kB), over the 500000 bytes (500.00 kB) limit",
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
      "the initial load is 600001 bytes (600.00 kB), over the 600000 bytes (600.00 kB) budget",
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
  type Bundle = Parameters<ReturnType<typeof bundleBudgetPlugin>["writeBundle"]>[1];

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
      bundleBudgetPlugin().writeBundle.call(context, {}, bundle);
    } catch {
      // the failure is read from `message`
    }
    return message;
  }

  it("runs at build time only", () => {
    expect(bundleBudgetPlugin()).toMatchObject({ name: "herd-bundle-budget", apply: "build" });
  });

  it("checks the bundle in writeBundle, where the code is what dist/ receives", () => {
    // Vite inserts its preload map after a user plugin's generateBundle, so a
    // check there would measure every chunk that imports lazily short.
    const plugin = bundleBudgetPlugin();
    expect(Object.keys(plugin).sort()).toEqual(["apply", "name", "writeBundle"]);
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
        `- a page outside ENTRY_PAGES, which must load lazily or be added to ENTRY_PAGES (${ROOT}/src/pages/admin/GrantsPage.tsx) is in assets/index.js, which the initial load fetches (an entry chunk)`,
    );
  });

  it("measures a chunk in UTF-8 bytes, not characters", () => {
    const bundle = outputOf(withChunk(healthyGraph(), "assets/UsersPage.js", { bytes: 0 }));
    // 250,001 two-byte characters: 500,002 bytes, over the limit.
    (bundle["assets/UsersPage.js"] as { code: string }).code = "\u00e9".repeat(250_001);
    expect(run(bundle)).toContain(
      "chunk assets/UsersPage.js is 500002 bytes (500.00 kB), over the 500000 bytes (500.00 kB) limit",
    );
  });

  it("is in vite.config.ts's plugin list", () => {
    const names = (viteConfig.plugins ?? []).flat().map((p) => (p as { name?: string } | null)?.name);
    expect(names).toContain("herd-bundle-budget");
  });

  it("vite.config.ts no longer raises the chunk size warning limit", () => {
    expect(viteConfig.build?.chunkSizeWarningLimit).toBeUndefined();
  });
});
