/**
 * The production bundle's budget (issue #1340), checked on the built chunk
 * graph by a Vite plugin, so `npm run build` FAILS on a regression wherever it
 * runs: the per-PR `frontend` CI job, the gates' "Building frontend" step, and
 * the frontend image build.
 *
 * The initial load is every chunk with `isEntry` plus every chunk those reach
 * through static `imports`: the browser fetches all of them before the first
 * render, whatever the route. Dynamic imports (the lazy pages) are left out.
 * The check fails when:
 * - the initial load holds a module matching one of `LAZY_MODULES`: a module
 *   of an `@xyflow/` package, a module under one of the `src/components/`
 *   directories `LAZY_COMPONENT_DIRS` names (the ones only lazy pages import),
 *   or a page under `src/pages/` other than `ENTRY_PAGES` (each must load on
 *   its route's first visit, never with the sign-in page);
 * - the initial load, all its chunks together, is over `MAX_INITIAL_BYTES`;
 * - any chunk, the entry included, is over `MAX_CHUNK_BYTES`, the 500 kB of
 *   Vite's default `build.chunkSizeWarningLimit`, which only warns;
 * - the bundle has no entry chunk, or the initial load names a chunk the
 *   bundle does not hold (the walk would otherwise judge less than it should).
 * Sizes are the UTF-8 bytes of each chunk's minified code as written to
 * `dist/`, before compression: the plugin reads the bundle in `writeBundle`,
 * after Vite has inserted its preload map into the chunks that import lazily.
 * 1 kB is 1000 bytes, as Vite's size report counts them.
 *
 * Limits: a module is matched by its resolved id, so a page or component
 * renamed or moved out of the matched paths is not judged until a pattern
 * names it again; every directory under `src/components/` must be in
 * `LAZY_COMPONENT_DIRS` or `EAGER_COMPONENT_DIRS`
 * (src/test/tooling/bundleBudget.test.ts fails otherwise), but a file directly
 * in `src/components/` and every module outside `src/pages/` and
 * `src/components/` (`src/lib/`, `src/api/`, the stores, the hooks) is not
 * judged; CSS assets are not judged. Because the check runs in `writeBundle`,
 * a build that fails it has already written its files to `dist/`; the build
 * still exits non-zero.
 *
 * No Node or Vite import here, so the vitest suite type-checks and tests the
 * same file the build runs (src/test/tooling/bundleBudget.test.ts).
 */

export const MAX_CHUNK_BYTES = 500 * 1000;
export const MAX_INITIAL_BYTES = 600 * 1000;

/**
 * The pages the entry chunk holds: the ones routes.tsx renders outside
 * AppLayout, which a signed-out visitor can open. Every other page loads
 * lazily (src/test/routes.test.tsx pins that this list matches the route
 * table).
 */
export const ENTRY_PAGES = ["ConfigPage", "LoginPage", "OidcCompletePage", "RegisterPage"] as const;

/**
 * The `src/components/` directories that only lazy pages import, subdirectories
 * included: none of their modules may reach the initial load.
 */
export const LAZY_COMPONENT_DIRS = [
  "admin",
  "device-config",
  "devices",
  "equipment-browser",
  "inventory",
  "profile",
  "reservations",
  "templates",
  "topology-editor",
] as const;

/**
 * The `src/components/` directories the entry's own code imports (the app
 * layout and the shared UI kit); the check does not judge them.
 */
export const EAGER_COMPONENT_DIRS = ["layout", "ui"] as const;

/** Modules that must stay out of the initial load, with what each is. */
export const LAZY_MODULES: readonly (readonly [pattern: RegExp, what: string])[] = [
  [/\/node_modules\/@xyflow\//, "@xyflow/react"],
  ...LAZY_COMPONENT_DIRS.map(
    (dir) =>
      [
        new RegExp(`/src/components/${dir}/`),
        `a module of src/components/${dir}/, a LAZY_COMPONENT_DIRS directory only lazy pages may import`,
      ] as const,
  ),
  [
    new RegExp(`/src/pages/(?!(?:${ENTRY_PAGES.join("|")})\\.tsx$)`),
    "a page outside ENTRY_PAGES, which must load lazily or be added to ENTRY_PAGES",
  ],
];

/** The slice of a built output chunk the check reads. */
export interface BuiltChunk {
  fileName: string;
  isEntry: boolean;
  /** File names of the chunks this one imports statically. */
  imports: readonly string[];
  /** Resolved ids of the modules rendered into this chunk. */
  moduleIds: readonly string[];
  /** The chunk's size in bytes. */
  bytes: number;
}

export interface BudgetLimits {
  lazyModules: readonly (readonly [RegExp, string])[];
  maxChunkBytes: number;
  maxInitialBytes: number;
}

export const BUDGET: BudgetLimits = {
  lazyModules: LAZY_MODULES,
  maxChunkBytes: MAX_CHUNK_BYTES,
  maxInitialBytes: MAX_INITIAL_BYTES,
};

/**
 * Each chunk the initial load fetches, mapped to a shortest chain of static
 * imports that reaches it from an entry (the entry first, the chunk last), in
 * the order the walk finds them, entries first.
 */
export function initialImportChains(chunks: readonly BuiltChunk[]): Map<string, string[]> {
  const byName = new Map(chunks.map((c) => [c.fileName, c]));
  const chains = new Map<string, string[]>();
  const queue: string[][] = chunks.filter((c) => c.isEntry).map((c) => [c.fileName]);
  while (queue.length > 0) {
    const chain = queue.shift()!;
    const name = chain[chain.length - 1];
    if (chains.has(name)) continue;
    chains.set(name, chain);
    for (const imported of byName.get(name)?.imports ?? []) queue.push([...chain, imported]);
  }
  return chains;
}

/** File names of the chunks the initial load fetches, entries first. */
export function initialChunks(chunks: readonly BuiltChunk[]): string[] {
  return Array.from(initialImportChains(chunks).keys());
}

/** A size with its exact byte count, so an overage of one byte shows. */
function size(bytes: number): string {
  return `${bytes} bytes (${(bytes / 1000).toFixed(2)} kB)`;
}

/** Every way the bundle breaks the budget, as sentences; empty when it holds. */
export function bundleBudgetProblems(
  chunks: readonly BuiltChunk[],
  limits: BudgetLimits = BUDGET,
): string[] {
  const problems: string[] = [];
  if (!chunks.some((c) => c.isEntry)) problems.push("the bundle has no entry chunk");
  const byName = new Map(chunks.map((c) => [c.fileName, c]));
  let initialBytes = 0;
  for (const [name, chain] of Array.from(initialImportChains(chunks))) {
    const chunk = byName.get(name);
    if (!chunk) {
      problems.push(`the initial load imports ${name}, which the bundle does not hold`);
      continue;
    }
    initialBytes += chunk.bytes;
    const how = chain.length === 1 ? "an entry chunk" : `static imports ${chain.join(" to ")}`;
    for (const id of chunk.moduleIds) {
      // A module id can carry a query (`?raw`) and, on Windows, backslashes;
      // match on the path with forward slashes and no query.
      const path = id.replace(/\\/g, "/").replace(/\?.*$/, "");
      for (const [pattern, what] of limits.lazyModules) {
        if (pattern.test(path)) {
          problems.push(`${what} (${id}) is in ${name}, which the initial load fetches (${how})`);
        }
      }
    }
  }
  if (initialBytes > limits.maxInitialBytes) {
    problems.push(
      `the initial load is ${size(initialBytes)}, over the ${size(limits.maxInitialBytes)} budget`,
    );
  }
  for (const chunk of chunks) {
    if (chunk.bytes > limits.maxChunkBytes) {
      const kind = chunk.isEntry ? "entry chunk" : "chunk";
      problems.push(
        `${kind} ${chunk.fileName} is ${size(chunk.bytes)}, over the ${size(limits.maxChunkBytes)} limit`,
      );
    }
  }
  return problems;
}

/** The output chunk fields the plugin reads, as Rollup and Rolldown give them. */
interface OutputChunkLike {
  type: "chunk";
  fileName: string;
  isEntry: boolean;
  imports: string[];
  moduleIds: string[];
  code: string;
}

interface OutputAssetLike {
  type: "asset";
}

/**
 * The Vite plugin (build only) that runs the check on the bundle as written
 * and fails the build with every problem it found. It runs in `writeBundle`,
 * not `generateBundle`: Vite inserts its preload map into the chunks' code
 * after a user plugin's `generateBundle` has run, so only `writeBundle` sees
 * the bytes the browser downloads.
 */
export function bundleBudgetPlugin() {
  return {
    name: "herd-bundle-budget",
    apply: "build" as const,
    writeBundle(
      this: { error: (message: string) => never },
      _options: unknown,
      bundle: Record<string, OutputChunkLike | OutputAssetLike>,
    ) {
      const encoder = new TextEncoder();
      const chunks: BuiltChunk[] = Object.values(bundle)
        .filter((item): item is OutputChunkLike => item.type === "chunk")
        .map((c) => ({
          fileName: c.fileName,
          isEntry: c.isEntry,
          imports: c.imports,
          moduleIds: c.moduleIds,
          bytes: encoder.encode(c.code).length,
        }));
      const problems = bundleBudgetProblems(chunks);
      if (problems.length > 0) {
        this.error(
          "Bundle budget (frontend/tooling/bundleBudget.ts, issue #1340):\n- " + problems.join("\n- "),
        );
      }
    },
  };
}
