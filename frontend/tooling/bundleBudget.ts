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
 * - the initial load holds a module matching one of `LAZY_MODULES` (each must
 *   load on its route's first visit, never with the sign-in page);
 * - the initial load, all its chunks together, is over `MAX_INITIAL_BYTES`;
 * - any chunk, the entry included, is over `MAX_CHUNK_BYTES`, the 500 kB of
 *   Vite's default `build.chunkSizeWarningLimit`, which only warns;
 * - the bundle has no entry chunk, or the initial load names a chunk the
 *   bundle does not hold (the walk would otherwise judge less than it should).
 * Sizes are the minified code's UTF-8 bytes, before compression; 1 kB is 1000
 * bytes, as Vite's size report counts them.
 *
 * Limits: a module is matched by its resolved id, so a page renamed or moved
 * out of the matched paths is not judged until a pattern names it again; CSS
 * assets are not judged.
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

/** Modules that must stay out of the initial load, with what each is. */
export const LAZY_MODULES: readonly (readonly [pattern: RegExp, what: string])[] = [
  [/\/node_modules\/@xyflow\//, "@xyflow/react"],
  [/\/src\/components\/topology-editor\//, "a topology editor component"],
  [
    new RegExp(`/src/pages/(?!(?:${ENTRY_PAGES.join("|")})\\.tsx$)`),
    "a page that loads lazily (every page under AppLayout)",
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

/** File names of the chunks the initial load fetches, entries first. */
export function initialChunks(chunks: readonly BuiltChunk[]): string[] {
  const byName = new Map(chunks.map((c) => [c.fileName, c]));
  const seen = new Set<string>();
  const queue = chunks.filter((c) => c.isEntry).map((c) => c.fileName);
  while (queue.length > 0) {
    const name = queue.shift()!;
    if (seen.has(name)) continue;
    seen.add(name);
    for (const imported of byName.get(name)?.imports ?? []) queue.push(imported);
  }
  return Array.from(seen);
}

function kB(bytes: number): string {
  return `${(bytes / 1000).toFixed(2)} kB`;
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
  for (const name of initialChunks(chunks)) {
    const chunk = byName.get(name);
    if (!chunk) {
      problems.push(`the initial load imports ${name}, which the bundle does not hold`);
      continue;
    }
    initialBytes += chunk.bytes;
    for (const id of chunk.moduleIds) {
      // A module id can carry a query (`?raw`) and, on Windows, backslashes;
      // match on the path with forward slashes and no query.
      const path = id.replace(/\\/g, "/").replace(/\?.*$/, "");
      for (const [pattern, what] of limits.lazyModules) {
        if (pattern.test(path)) {
          problems.push(`${what} (${id}) is in ${name}, which the initial load fetches`);
        }
      }
    }
  }
  if (initialBytes > limits.maxInitialBytes) {
    problems.push(
      `the initial load is ${kB(initialBytes)}, over the ${kB(limits.maxInitialBytes)} budget`,
    );
  }
  for (const chunk of chunks) {
    if (chunk.bytes > limits.maxChunkBytes) {
      const kind = chunk.isEntry ? "entry chunk" : "chunk";
      problems.push(
        `${kind} ${chunk.fileName} is ${kB(chunk.bytes)}, over the ${kB(limits.maxChunkBytes)} limit`,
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
 * The Vite plugin (build only) that runs the check on the generated bundle
 * and fails the build with every problem it found.
 */
export function bundleBudgetPlugin() {
  return {
    name: "herd-bundle-budget",
    apply: "build" as const,
    generateBundle(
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
