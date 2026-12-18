// Functional tests for the published manual's search (issue #1298).
//
// The manual is static HTML under docs/manual/, outside this app; its search
// lives in docs/manual/assets/manual.js, which exports its pure matching and
// ranking object (HERDManualSearch) through module.exports when a `module` is
// in scope and runs its browser part otherwise. These tests read the file's
// exact text from disk and run it both ways: with a `module` object, to
// exercise the pure function directly, and without one inside jsdom, to check
// what the browser part renders. tests/e2e/test_manual_search_playwright.py
// covers a real browser.
//
// The file sits outside this app's Vite root, so a `?raw` import is refused
// (server.fs.allow), and this tsconfig carries no Node types; the read goes
// through Node's process.getBuiltinModule with a local type instead.
interface NodeFs {
  readFileSync(path: URL, encoding: "utf-8"): string;
  readdirSync(path: URL): string[];
}
const nodeFs = (
  globalThis as unknown as { process: { getBuiltinModule(id: string): unknown } }
).process.getBuiltinModule("node:fs") as NodeFs;

// A variable base keeps Vite from rewriting `new URL(..., import.meta.url)`
// into an asset import, which its fs.allow check would refuse as well.
const HERE = import.meta.url;

function asset(name: string): string {
  return nodeFs.readFileSync(new URL("../../../../docs/manual/assets/" + name, HERE), "utf-8");
}

const manualJs = asset("manual.js");
const searchIndexJs = asset("search-index.js");

interface Part {
  text: string;
  mark: boolean;
}
interface Result {
  file: string;
  title: string;
  kind: string;
  release: boolean;
  anchor: string;
  href: string;
  heading: string;
  eyebrow: string;
  headingParts: Part[];
  snippetParts: Part[];
}
interface Found {
  terms: { term: string; prefix: boolean }[];
  total: number;
  results: Result[];
}
interface Page {
  file: string;
  title: string;
  kind: string;
}
interface Section {
  page: number;
  anchor: string;
  heading: string;
  eyebrow: string;
  text: string;
}
interface Index {
  format: number;
  pages: Page[];
  sections: Section[];
}
interface Match {
  node: Text;
  offset: number;
  length: number;
  word: string;
  start: number;
}
interface PageRecord {
  anchor: string;
  text: string;
  pieces: { node: Text; at: number }[];
}
interface ManualSearch {
  parseQuery(query: string): { term: string; prefix: boolean }[];
  prepare(index: Index): unknown;
  search(index: Index, query: string, limit?: number): Found;
  sections(doc: Document): PageRecord[];
  locate(doc: Document, anchor: string, query: string, records?: PageRecord[]): Match | null;
  locateEach(doc: Document, anchor: string, query: string, records?: PageRecord[]): Match[];
  closedAround(node: Node): HTMLDetailsElement[];
  reveal(
    doc: Document,
    anchor: string,
    query: string,
    records?: PageRecord[],
  ): { match: Match | null; matches: Match[]; opened: HTMLDetailsElement[] };
}

function load(): ManualSearch {
  const mod: { exports: unknown } = { exports: {} };
  new Function("module", manualJs)(mod);
  return mod.exports as ManualSearch;
}

const S = load();

function index(pages: Page[], sections: Section[]): Index {
  return { format: 1, pages, sections };
}

const PAGE: Page = { file: "guide.html", title: "Guide", kind: "page" };

function sec(anchor: string, heading: string, text: string, page = 0, eyebrow = ""): Section {
  return { page, anchor, heading, eyebrow, text };
}

function anchors(found: Found): string[] {
  return found.results.map((r) => `${r.file}#${r.anchor}`);
}

function joined(parts: Part[]): string {
  return parts.map((p) => p.text).join("");
}

function marked(parts: Part[]): string[] {
  return parts.filter((p) => p.mark).map((p) => p.text);
}

describe("parseQuery", () => {
  it("lower-cases, splits on anything but letters and digits, and makes only the last term a prefix", () => {
    expect(S.parseQuery("  Dry-RUN  eth1/1 ")).toEqual([
      { term: "dry", prefix: false },
      { term: "run", prefix: false },
      { term: "eth1", prefix: false },
      { term: "1", prefix: true },
    ]);
  });

  it("merges a repeated term, keeping the prefix rule when the repeat is last", () => {
    expect(S.parseQuery("fork topology fork")).toEqual([
      { term: "fork", prefix: true },
      { term: "topology", prefix: false },
    ]);
  });

  it("keeps a dotted version as one term and splits a letter run off its front", () => {
    expect(S.parseQuery("Release v0.7.0 notes 3.13.12")).toEqual([
      { term: "release", prefix: false },
      { term: "v", prefix: false },
      { term: "0.7.0", prefix: false },
      { term: "notes", prefix: false },
      { term: "3.13.12", prefix: true },
    ]);
    expect(S.parseQuery("version 0.7.0.")).toEqual([
      { term: "version", prefix: false },
      { term: "0.7.0", prefix: true },
    ]);
    expect(S.parseQuery("eth1/1 ge-0/0")).toEqual([
      { term: "eth1", prefix: false },
      { term: "1", prefix: false },
      { term: "ge", prefix: false },
      { term: "0", prefix: true },
    ]);
  });

  it.each(["", "   ", "--- / ,", "\u2014"])("has no terms for %j", (query) => {
    expect(S.parseQuery(query)).toEqual([]);
    expect(S.search(index([PAGE], [sec("a", "Anything", "words")]), query)).toEqual({
      terms: [],
      total: 0,
      results: [],
    });
  });
});

describe("matching", () => {
  const idx = index(
    [PAGE],
    [
      sec("groups", "Device groups", "A device group controls visibility."),
      sec("health", "Device health", "Polling every device."),
      sec("other", "Unrelated", "Nothing here."),
    ],
  );

  it("requires every term", () => {
    expect(anchors(S.search(idx, "device visibility"))).toEqual(["guide.html#groups"]);
    expect(S.search(idx, "device missingword").total).toBe(0);
  });

  it("is case-insensitive in both query and text", () => {
    expect(anchors(S.search(idx, "VISIBILITY"))).toEqual(["guide.html#groups"]);
  });

  it("matches the last term as a word prefix", () => {
    expect(anchors(S.search(idx, "visib"))).toEqual(["guide.html#groups"]);
    expect(anchors(S.search(idx, "device gro"))).toEqual(["guide.html#groups"]);
  });

  it("matches every other term as a whole word only", () => {
    expect(S.search(idx, "dev polling").total).toBe(0);
    expect(S.search(idx, "isibility").total).toBe(0);
    expect(anchors(S.search(idx, "device polling"))).toEqual(["guide.html#health"]);
  });

  it("lets the page title satisfy a term without giving heading credit", () => {
    const glossary = index(
      [
        { file: "glossary.html", title: "Glossary", kind: "page" },
        { file: "live.html", title: "Live editing", kind: "page" },
      ],
      [sec("fork", "Fork", "A private copy.", 0), sec("x", "Fork history", "glossary fork", 1)],
    );
    const found = S.search(glossary, "glossary fork");
    // Both match; live.html has "glossary" in its body, glossary.html only in its title.
    // Heading hits tie (fork), the exact heading wins.
    expect(anchors(found)).toEqual(["glossary.html#fork", "live.html#x"]);
  });

  it("never counts a page-title match as a heading hit", () => {
    const idx = index(
      [
        { file: "a.html", title: "Fork guide", kind: "page" },
        { file: "b.html", title: "Other", kind: "page" },
      ],
      [sec("a", "Alpha", "fork", 0), sec("b", "Beta", "fork fork", 1)],
    );
    // With title credit a.html#a would lead on heading hits; without it b.html#b
    // leads on body count.
    expect(anchors(S.search(idx, "fork"))).toEqual(["b.html#b", "a.html#a"]);
  });

  it("searches the eyebrow as heading text", () => {
    const eyebrow = index([PAGE], [sec("a", "Writing the prompt", "Click it.", 0, "Asking for what you want")]);
    expect(anchors(S.search(eyebrow, "asking"))).toEqual(["guide.html#a"]);
  });
});

describe("ranking", () => {
  it("puts heading hits above body hits, whatever the body count", () => {
    const idx = index(
      [PAGE],
      [
        sec("body", "Something", "fork fork fork fork fork"),
        sec("head", "The fork panel", "no mention"),
      ],
    );
    expect(anchors(S.search(idx, "fork"))).toEqual(["guide.html#head", "guide.html#body"]);
  });

  it("puts more heading terms above fewer", () => {
    const idx = index(
      [PAGE],
      [sec("one", "Dry", "run run run"), sec("two", "Dry run results", "nothing")],
    );
    expect(anchors(S.search(idx, "dry run"))).toEqual(["guide.html#two", "guide.html#one"]);
  });

  it("puts a heading made only of query words above a longer heading", () => {
    const idx = index(
      [PAGE],
      [sec("long", "Fork history panel", "fork fork fork"), sec("exact", "Fork", "once")],
    );
    expect(anchors(S.search(idx, "fork"))).toEqual(["guide.html#exact", "guide.html#long"]);
  });

  it("then more body matches first, then index order", () => {
    const idx = index(
      [PAGE],
      [
        sec("a", "A", "fork"),
        sec("b", "B", "fork forks forked"),
        sec("c", "C", "fork"),
        sec("d", "D", "fork forks"),
      ],
    );
    expect(anchors(S.search(idx, "fork"))).toEqual([
      "guide.html#b",
      "guide.html#d",
      "guide.html#a",
      "guide.html#c",
    ]);
  });

  it("puts earlier release pages after current pages, even with a heading hit, and labels both release kinds", () => {
    const idx = index(
      [
        { file: "release-0-1-0.html", title: "Release 0.1.0", kind: "earlier-release" },
        { file: "release-0-2-0.html", title: "Release 0.2.0", kind: "release" },
        PAGE,
      ],
      [
        sec("old", "Fork", "fork fork fork", 0),
        sec("new", "Fork", "fork", 1),
        sec("body", "Something", "a fork", 2),
      ],
    );
    const found = S.search(idx, "fork");
    expect(anchors(found)).toEqual([
      "release-0-2-0.html#new",
      "guide.html#body",
      "release-0-1-0.html#old",
    ]);
    expect(found.results.map((r) => [r.kind, r.release])).toEqual([
      ["release", true],
      ["page", false],
      ["earlier-release", true],
    ]);
  });

  it("puts a page whose title holds the queried version first, even an earlier release", () => {
    const idx = index(
      [
        { file: "release-0-3-0.html", title: "Release 0.3.0", kind: "earlier-release" },
        { file: "release-0-4-0.html", title: "Release 0.4.0", kind: "release" },
        PAGE,
      ],
      [
        sec("", "Release 0.3.0", "What 0.3.0 shipped.", 0),
        sec("up", "Upgrading from 0.3.0", "0.3.0 0.3.0", 1),
        sec("x", "Something", "0.3.0 0.3.0 0.3.0", 2),
      ],
    );
    expect(anchors(S.search(idx, "0.3.0"))).toEqual([
      "release-0-3-0.html#",
      "release-0-4-0.html#up",
      "guide.html#x",
    ]);
    expect(marked(S.search(idx, "0.3.0").results[0].headingParts)).toEqual(["0.3.0"]);
  });

  it("is deterministic across runs and does not depend on the limit", () => {
    const sections = Array.from({ length: 30 }, (_, i) => sec(`s${i}`, "Same", "fork"));
    const idx = index([PAGE], sections);
    const all = anchors(S.search(idx, "fork"));
    expect(anchors(S.search(idx, "fork"))).toEqual(all);
    expect(all).toEqual(sections.map((s) => `guide.html#${s.anchor}`));
    const limited = S.search(idx, "fork", 5);
    expect(limited.total).toBe(30);
    expect(anchors(limited)).toEqual(all.slice(0, 5));
  });
});

describe("result shape", () => {
  it("links the anchor, or the page itself for an intro record, carrying the query", () => {
    const idx = index([PAGE], [sec("", "Guide", "intro fork"), sec("x", "X", "fork")]);
    expect(S.search(idx, "fork").results.map((r) => r.href)).toEqual([
      "guide.html?q=fork",
      "guide.html?q=fork#x",
    ]);
  });

  it.each([
    ["  dry   run ", "dry%20run"],
    ["a#b&c?d=e%f", "a%23b%26c%3Fd%3De%25f"],
    ["eth1/1 +x", "eth1%2F1%20%2Bx"],
    ["café", "caf%C3%A9"],
  ])("puts the trimmed query %j into the link as %s, whitespace runs as one space", (query, encoded) => {
    const idx = index([PAGE], [sec("x", "X", "dry run a b c d e f eth1 1 x café")]);
    const [r] = S.search(idx, query).results;
    expect(r.href).toBe(`guide.html?q=${encoded}#x`);
    const back = new URL(r.href, "http://h/").searchParams.get("q");
    expect(back).toBe(query.trim().replace(/\s+/g, " "));
  });

  it("marks exactly the matched words in the heading", () => {
    const idx = index([PAGE], [sec("a", "Device groups and devices", "body")]);
    const [r] = S.search(idx, "device gro").results;
    expect(joined(r.headingParts)).toBe("Device groups and devices");
    expect(marked(r.headingParts)).toEqual(["Device", "groups"]);
  });

  it("cuts the snippet around the first match, at spaces, with ellipses", () => {
    const words = Array.from({ length: 80 }, (_, i) => `w${i}`);
    words[40] = "needle";
    const text = words.join(" ");
    const [r] = S.search(index([PAGE], [sec("a", "A", text)]), "needle").results;
    const snippet = joined(r.snippetParts);
    expect(snippet.startsWith("\u2026")).toBe(true);
    expect(snippet.endsWith("\u2026")).toBe(true);
    const inner = snippet.slice(1, -1);
    expect(text).toContain(inner);
    expect(inner.startsWith("w")).toBe(true);
    expect(inner.length).toBeLessThanOrEqual(200);
    expect(marked(r.snippetParts)).toEqual(["needle"]);
  });

  it("never cuts a snippet between the halves of a surrogate pair", () => {
    const emoji = "\u{1F600}";
    // No spaces, so both cuts fall back to fixed offsets; the "!" on each side of the
    // match shifts the pairs by one, so those offsets land on low surrogates.
    const text = "xy" + emoji.repeat(150) + "!needle!" + emoji.repeat(150);
    const [r] = S.search(index([PAGE], [sec("a", "A", text)]), "needle").results;
    const snippet = joined(r.snippetParts);
    expect(snippet).toContain("needle");
    expect(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(snippet)).toBe(false);
  });

  it("starts the snippet at the body start when only the heading matched", () => {
    const [r] = S.search(index([PAGE], [sec("a", "Fork", "Short body.")]), "fork").results;
    expect(r.snippetParts).toEqual([{ text: "Short body.", mark: false }]);
  });

  it("returns markup-looking page text as plain text parts", () => {
    const evil = 'Type <img src=x onerror="window.__pwned=1"> into the box.';
    const idx = index([PAGE], [sec("a", "<b>Bold</b> heading", evil)]);
    const [r] = S.search(idx, "onerror").results;
    expect(joined(r.snippetParts)).toBe(evil);
    expect(marked(r.snippetParts)).toEqual(["onerror"]);
    expect(r.heading).toBe("<b>Bold</b> heading");
    for (const part of [...r.headingParts, ...r.snippetParts]) {
      expect(Object.keys(part).sort()).toEqual(["mark", "text"]);
      expect(typeof part.text).toBe("string");
    }
  });
});

describe("the committed index", () => {
  const fakeWindow: { HERD_MANUAL_SEARCH_INDEX?: Index } = {};
  new Function("window", searchIndexJs)(fakeWindow);
  const real = fakeWindow.HERD_MANUAL_SEARCH_INDEX as Index;

  it("loads as a script that assigns the global", () => {
    expect(real.format).toBe(1);
    expect(real.pages.length).toBeGreaterThanOrEqual(20);
    expect(real.sections.length).toBeGreaterThan(real.pages.length);
  });

  it.each([
    ["fork", "glossary.html#fork"],
    ["dry run", "glossary.html#dry-run"],
    ["device group", "glossary.html#device-group"],
  ])("ranks the glossary entry first for %j", (query, first) => {
    expect(anchors(S.search(real, query))[0]).toBe(first);
  });

  const releases = real.pages.filter((p) => p.kind === "release" || p.kind === "earlier-release");

  it("has nine release pages", () => {
    expect(releases.map((p) => p.file).sort()).toEqual(
      [1, 2, 3, 4, 5, 6, 7, 8, 9].map((n) => `release-0-${n}-0.html`),
    );
  });

  it.each([1, 2, 3, 4, 5, 6, 7, 8, 9])("ranks release-0-%i-0.html first for its version", (n) => {
    expect(S.search(real, `0.${n}.0`).results[0].file).toBe(`release-0-${n}-0.html`);
  });

  it("ranks no earlier release page above a current page", () => {
    for (const query of ["fork", "reservation", "ldap", "release"]) {
      const kinds = S.search(real, query).results.map((r) => r.kind);
      const firstEarlier = kinds.indexOf("earlier-release");
      if (firstEarlier >= 0) {
        expect(kinds.slice(firstEarlier).every((k) => k === "earlier-release")).toBe(true);
      }
    }
  });
});

describe("browser rendering (jsdom)", () => {
  const win = window as unknown as { HERD_MANUAL_SEARCH_INDEX?: Index; __pwned?: number };

  // Run the file as the browser does (no `module` in scope) under a minimal
  // header. `idx` is preset as the global when given, as if the index had
  // already loaded; without it the box must load the index itself.
  function boot(idx?: Index) {
    document.head.querySelectorAll("script").forEach((s) => s.remove());
    document.body.textContent = "";
    const header = document.createElement("header");
    header.className = "manualbar";
    header.appendChild(document.createElement("nav"));
    document.body.appendChild(header);
    if (idx) win.HERD_MANUAL_SEARCH_INDEX = idx;
    new Function("module", manualJs)(undefined);
    return document.getElementById("msearch-input") as HTMLInputElement;
  }

  function type(input: HTMLInputElement, value: string) {
    input.focus();
    input.value = value;
    input.dispatchEvent(new Event("input"));
  }

  function key(target: EventTarget, k: string, init: KeyboardEventInit = {}) {
    target.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true, ...init }));
  }

  function indexScripts(): HTMLScriptElement[] {
    return Array.from(document.querySelectorAll("script")).filter((s) =>
      s.src.endsWith("assets/search-index.js"),
    );
  }

  const live = () => document.getElementById("msearch-status") as HTMLElement;
  const shown = () => document.querySelector(".msearch-count") as HTMLElement;

  afterEach(() => {
    delete win.HERD_MANUAL_SEARCH_INDEX;
    delete win.__pwned;
    document.body.textContent = "";
  });

  it("injects a labelled combobox, a shortcut hint, and a live region outside the panel", () => {
    const input = boot(index([PAGE], []));
    expect(input.closest("header.manualbar")).not.toBeNull();
    expect(input.getAttribute("role")).toBe("combobox");
    expect(input.getAttribute("aria-controls")).toBe("msearch-results");
    expect(input.getAttribute("aria-expanded")).toBe("false");
    expect(input.getAttribute("aria-keyshortcuts")).toBe("/");
    expect(input.hasAttribute("aria-describedby")).toBe(false);
    expect(document.querySelector(".msearch-key")?.getAttribute("aria-hidden")).toBe("true");
    const label = document.querySelector(`label[for="${input.id}"]`);
    expect(label?.textContent).toBe("Search the manual");
    expect(document.getElementById("msearch-results")?.getAttribute("role")).toBe("listbox");
    // The live region exists, empty, before any query, and is not inside the hidden panel.
    expect(live().getAttribute("role")).toBe("status");
    expect(live().getAttribute("aria-live")).toBe("polite");
    expect(live().textContent).toBe("");
    expect(live().closest(".msearch-panel")).toBeNull();
    expect(live().closest(".msearch")).not.toBeNull();
    expect(shown().getAttribute("aria-hidden")).toBe("true");
  });

  it("renders markup-looking text inert, with the match as a <mark> element", () => {
    const evil = 'Type <img src=x onerror="window.__pwned=1"> and <script>window.__pwned=2</script>';
    const input = boot(index([PAGE], [sec("a", "<em>Heading</em> onerror", evil)]));
    type(input, "onerror");
    const panel = document.querySelector(".msearch-panel") as HTMLElement;
    expect(panel.hidden).toBe(false);
    expect(panel.querySelector("img, script, em")).toBeNull();
    const option = panel.querySelector('[role="option"]') as HTMLElement;
    expect(option.querySelector(".msearch-snippet")?.textContent).toBe(evil);
    expect(option.querySelector(".msearch-heading")?.textContent).toBe("<em>Heading</em> onerror");
    expect(Array.from(option.querySelectorAll("mark")).map((m) => m.textContent)).toEqual([
      "onerror",
      "onerror",
    ]);
    expect(win.__pwned).toBeUndefined();
  });

  it("shows a visible no-results state and announces it", () => {
    const input = boot(index([PAGE], [sec("a", "A", "words")]));
    type(input, "zzzz");
    expect(shown().textContent).toBe("No results for \u201czzzz\u201d.");
    expect(shown().className).toBe("msearch-count empty");
    expect(live().textContent).toBe("No results for \u201czzzz\u201d.");
    expect(document.querySelectorAll('[role="option"]').length).toBe(0);
    expect(input.getAttribute("aria-expanded")).toBe("true");
  });

  it.each([
    [1, "1 result"],
    [3, "3 results"],
    [20, "20 results"],
    [25, "Top 20 of 25 results"],
  ])("with %i matches says %j and lists at most 20", (n, text) => {
    const sections = Array.from({ length: n }, (_, i) => sec(`s${i}`, "Fork", "x"));
    const input = boot(index([PAGE], sections));
    type(input, "fork");
    expect(shown().textContent).toBe(text);
    expect(live().textContent).toBe(text);
    expect(document.querySelectorAll('[role="option"]').length).toBe(Math.min(n, 20));
  });

  it("moves the active option with the arrow keys and closes on Escape", () => {
    const input = boot(index([PAGE], [sec("a", "Fork", "x"), sec("b", "Fork two", "y")]));
    type(input, "fork");
    key(input, "ArrowDown");
    expect(input.getAttribute("aria-activedescendant")).toBe("msearch-opt-0");
    key(input, "ArrowDown");
    expect(input.getAttribute("aria-activedescendant")).toBe("msearch-opt-1");
    expect(document.getElementById("msearch-opt-1")?.getAttribute("aria-selected")).toBe("true");
    key(input, "ArrowDown");
    expect(input.getAttribute("aria-activedescendant")).toBe("msearch-opt-0");
    key(input, "ArrowUp");
    expect(input.getAttribute("aria-activedescendant")).toBe("msearch-opt-1");
    key(input, "Escape");
    expect(input.getAttribute("aria-expanded")).toBe("false");
    expect(input.hasAttribute("aria-activedescendant")).toBe(false);
    expect(input.value).toBe("fork");
    key(input, "Escape");
    expect(input.value).toBe("");
  });

  it("focuses the search on a plain / from the page", () => {
    const input = boot(index([PAGE], []));
    key(document.body, "/");
    expect(document.activeElement).toBe(input);
  });

  function slash(init: KeyboardEventInit): KeyboardEvent {
    const e = new KeyboardEvent("keydown", { key: "/", bubbles: true, cancelable: true, ...init });
    document.body.dispatchEvent(e);
    return e;
  }

  // Issue #1361: where "/" needs AltGr, browsers report the press either with
  // getModifierState("AltGraph") or as Ctrl plus Alt together.
  it.each([
    ["AltGraph", { modifierAltGraph: true }],
    ["Ctrl+Alt, as AltGr is reported on Windows", { ctrlKey: true, altKey: true }],
    ["AltGraph reported along with Ctrl+Alt", { ctrlKey: true, altKey: true, modifierAltGraph: true }],
    ["AltGraph and Shift", { modifierAltGraph: true, shiftKey: true }],
    ["Shift, as on layouts where / is a shifted key", { shiftKey: true }],
  ] as [string, KeyboardEventInit][])("focuses the search on a / typed with %s", (_name, init) => {
    const input = boot(index([PAGE], []));
    const e = slash(init);
    expect(document.activeElement).toBe(input);
    expect(e.defaultPrevented).toBe(true);
  });

  it.each([
    ["Ctrl", { ctrlKey: true }],
    ["Meta", { metaKey: true }],
    ["Alt", { altKey: true }],
    ["Ctrl+Shift", { ctrlKey: true, shiftKey: true }],
    ["Alt+Shift", { altKey: true, shiftKey: true }],
    ["Meta+AltGraph", { metaKey: true, modifierAltGraph: true }],
    ["Meta+Ctrl+Alt", { metaKey: true, ctrlKey: true, altKey: true }],
  ] as [string, KeyboardEventInit][])("ignores %s+/ and leaves it to the browser", (_name, init) => {
    const input = boot(index([PAGE], []));
    const e = slash(init);
    expect(document.activeElement).not.toBe(input);
    expect(e.defaultPrevented).toBe(false);
  });

  it("ignores AltGr with a key that does not produce /", () => {
    const input = boot(index([PAGE], []));
    document.body.dispatchEvent(
      new KeyboardEvent("keydown", { key: "7", ctrlKey: true, altKey: true, bubbles: true, cancelable: true }),
    );
    document.body.dispatchEvent(
      new KeyboardEvent("keydown", { key: "{", modifierAltGraph: true, bubbles: true, cancelable: true }),
    );
    expect(document.activeElement).not.toBe(input);
  });

  it("leaves an AltGr / alone while another field has focus", () => {
    const input = boot(index([PAGE], []));
    const other = document.createElement("input");
    document.body.appendChild(other);
    other.focus();
    key(other, "/", { ctrlKey: true, altKey: true });
    expect(document.activeElement).toBe(other);
    expect(document.activeElement).not.toBe(input);
  });

  it("leaves / alone while another field has focus", () => {
    const input = boot(index([PAGE], []));
    const other = document.createElement("textarea");
    document.body.appendChild(other);
    other.focus();
    key(other, "/");
    expect(document.activeElement).toBe(other);
    expect(document.activeElement).not.toBe(input);
  });

  it("loads the index on first use only, and answers a query typed before it arrives", () => {
    const input = boot();
    expect(indexScripts()).toHaveLength(0);
    type(input, "fork");
    expect(indexScripts()).toHaveLength(1);
    expect(shown().textContent).toBe("Loading the search index\u2026");
    expect(live().textContent).toBe("Loading the search index\u2026");
    expect(document.querySelectorAll('[role="option"]').length).toBe(0);
    type(input, "fork");
    expect(indexScripts()).toHaveLength(1);
    win.HERD_MANUAL_SEARCH_INDEX = index([PAGE], [sec("a", "Fork", "x")]);
    indexScripts()[0].dispatchEvent(new Event("load"));
    expect(shown().textContent).toBe("1 result");
    expect(document.querySelectorAll('[role="option"]').length).toBe(1);
  });

  it.each([
    ["an error event", (s: HTMLScriptElement) => s.dispatchEvent(new Event("error"))],
    ["a load that sets no global", (s: HTMLScriptElement) => s.dispatchEvent(new Event("load"))],
  ])("says the index did not load after %s", (_name, fire) => {
    const input = boot();
    type(input, "fork");
    fire(indexScripts()[0]);
    expect(shown().textContent).toBe("The search index did not load.");
    expect(live().textContent).toBe("The search index did not load.");
  });

  it("does not add the index script when the global is already present", () => {
    const input = boot(index([PAGE], [sec("a", "Fork", "x")]));
    type(input, "fork");
    expect(indexScripts()).toHaveLength(0);
    expect(shown().textContent).toBe("1 result");
  });
});

// Issue #1361: a result's match inside a closed <details>. A result link
// carries its query (?q=); on arrival manual.js reads the page the way the
// index generator reads its HTML (sections), finds each query term's first
// word in the section (locateEach; locate is the first of them), and opens
// every closed <details> that hides one, and the closed one whose summary
// holds one (reveal). These run the real functions on fixture pages and on
// every real manual page.

function manualFile(name: string): string {
  return nodeFs.readFileSync(new URL("../../../../docs/manual/" + name, HERE), "utf-8");
}

const PAGE_NAMES = nodeFs
  .readdirSync(new URL("../../../../docs/manual/", HERE))
  .filter((name) => name.endsWith(".html"))
  .sort();

// Each page's text, read from disk once for every test below.
const PAGE_HTML = new Map(PAGE_NAMES.map((name) => [name, manualFile(name)]));

function parsePage(html: string): Document {
  return new DOMParser().parseFromString(html, "text/html");
}

function collapse(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

function realIndex(): Index {
  const fakeWindow: { HERD_MANUAL_SEARCH_INDEX?: Index } = {};
  new Function("window", searchIndexJs)(fakeWindow);
  return fakeWindow.HERD_MANUAL_SEARCH_INDEX as Index;
}

const REAL = realIndex();

function acc(id: string, summary: string, body: string, open = false): string {
  return (
    `<details class="accordion" id="${id}"${open ? " open" : ""}><summary><span class="lbl">${summary}</span>` +
    `</summary><div class="acc-body"><p>${body}</p></div></details>`
  );
}

const FIX_MAIN =
  '<h1 class="title">Fix</h1><p class="dek">Intro words.</p>' +
  '<h2 class="sec" id="one">One</h2><p class="sectitle">Needle heading</p>' +
  "<p>Visible text.</p>" +
  "<aside>needle in an aside</aside>" +
  '<button data-manual-added="">needle copy button</button>' +
  acc("first", "First question", "The needle answer, and some text.") +
  acc("second", "Second question", "Another needle answer.") +
  acc("already", "Open question", "Already open words.", true) +
  "<p>sp<b>lit</b>word</p>" +
  '<h2 class="sec" id="two">Two</h2>' +
  '<details id="outer"><summary>Outer</summary><div><p>outer words</p>' +
  '<details id="inner"><summary>Inner</summary><p>deep pin</p></details></div></details>' +
  '<details id="wrap"><summary>Wrap</summary><p class="sectitle" id="three">Three</p></details>' +
  "<p>wrapped words</p>";

function fixturePage(main: string = FIX_MAIN): Document {
  return parsePage(
    "<!doctype html><html><head><title>HERD Manual: Fix</title></head><body>" +
      '<header class="manualbar"><nav><a href="index.html">needle nav</a></nav></header>' +
      `<main class="main">${main}<div class="foot">needle foot</div></main>` +
      '<button id="totop">needle top</button></body></html>',
  );
}

function openIds(doc: Document): string[] {
  return Array.from(doc.querySelectorAll("details"))
    .filter((d) => d.open)
    .map((d) => d.id);
}

describe("finding a result's match on its page (issue #1361)", () => {
  it("opens only the details that hide the section's first body match", () => {
    const doc = fixturePage();
    const { match, opened } = S.reveal(doc, "one", "needle");
    // "Needle" in the sectitle is heading text; the aside, the added button,
    // the nav, the footer, and #totop are not indexed, so the first match is
    // the one in #first.
    expect(match?.word).toBe("needle");
    expect(match?.node.parentElement?.closest("details")?.id).toBe("first");
    expect(opened.map((d) => d.id)).toEqual(["first"]);
    expect(S.closedAround(match!.node)).toEqual([]);
    // Later matches stay closed; nothing else changed.
    expect(openIds(doc)).toEqual(["first", "already"]);
  });

  it("opens the entry whose summary holds the match, so its answer shows", () => {
    const doc = fixturePage();
    const { match, opened } = S.reveal(doc, "one", "question");
    expect(match?.node.parentElement?.closest("summary")).not.toBeNull();
    expect(match?.node.parentElement?.closest("details")?.id).toBe("first");
    expect(opened.map((d) => d.id)).toEqual(["first"]);
    // Only that entry: "question" in the later summaries stays closed.
    expect(openIds(doc)).toEqual(["first", "already"]);
  });

  it("opens the outer details too when the matched summary is nested in it", () => {
    const doc = fixturePage();
    const { match, opened } = S.reveal(doc, "two", "inner");
    expect(match?.node.parentElement?.tagName).toBe("SUMMARY");
    expect(opened.map((d) => d.id).sort()).toEqual(["inner", "outer"]);
  });

  it("leaves a matched summary's entry alone when it is already open", () => {
    const doc = fixturePage();
    expect(S.reveal(doc, "one", "open").opened).toEqual([]);
    expect(openIds(doc)).toEqual(["already"]);
  });

  it("opens nothing when the first match is visible, even if a later one is hidden", () => {
    const doc = fixturePage();
    const { match, opened } = S.reveal(doc, "one", "text");
    expect(match?.node.data).toBe("Visible text.");
    expect(opened).toEqual([]);
    expect(openIds(doc)).toEqual(["already"]);
  });

  it("opens every closed details around a match in a nested details", () => {
    const doc = fixturePage();
    const { match, opened } = S.reveal(doc, "two", "pin");
    expect(match?.word).toBe("pin");
    expect(opened.map((d) => d.id).sort()).toEqual(["inner", "outer"]);
    expect(S.closedAround(match!.node)).toEqual([]);
  });

  it("opens only the inner details when the outer one is already open", () => {
    const doc = fixturePage();
    (doc.getElementById("outer") as HTMLDetailsElement).open = true;
    expect(S.reveal(doc, "two", "deep").opened.map((d) => d.id)).toEqual(["inner"]);
  });

  it("opens a details that hides the anchor's own element", () => {
    const doc = fixturePage();
    // The match follows the </details>, so only the anchor rule opens #wrap.
    const { match, opened } = S.reveal(doc, "three", "wrapped");
    expect(match?.word).toBe("wrapped");
    expect(match?.node.parentElement?.closest("details")).toBeNull();
    expect(opened.map((d) => d.id)).toEqual(["wrap"]);
  });

  it("looks only in the anchored section, so a match elsewhere opens nothing", () => {
    const doc = fixturePage();
    expect(S.locate(doc, "one", "pin")).toBeNull();
    expect(S.reveal(doc, "one", "pin").opened).toEqual([]);
    expect(S.locate(doc, "two", "answer")).toBeNull();
    expect(openIds(doc)).toEqual(["already"]);
  });

  it("does not take heading text as the match", () => {
    const doc = fixturePage();
    expect(S.locate(doc, "one", "heading")).toBeNull();
    expect(S.locate(doc, "two", "two")).toBeNull();
  });

  it("reads the intro for the empty anchor, and nothing for an unknown anchor or an empty query", () => {
    const doc = fixturePage();
    expect(S.locate(doc, "", "intro")?.word).toBe("Intro");
    expect(S.reveal(doc, "nope", "needle")).toEqual({ match: null, matches: [], opened: [] });
    expect(S.reveal(doc, "one", " -- ")).toEqual({ match: null, matches: [], opened: [] });
    expect(openIds(doc)).toEqual(["already"]);
  });

  it("matches the last term as a prefix and any term first, as the search does", () => {
    const doc = fixturePage();
    expect(S.locate(doc, "one", "need")?.word).toBe("needle");
    expect(S.locate(doc, "one", "answer needle")?.word).toBe("needle");
    expect(S.locate(doc, "one", "Another")?.node.parentElement?.closest("details")?.id).toBe("second");
  });

  it("reveals the first match of each term, and scrolls to the first in document order", () => {
    for (const query of ["another needle", "needle another"]) {
      const doc = fixturePage();
      const { match, matches, opened } = S.reveal(doc, "one", query);
      expect(matches.map((m) => [m.word, m.node.parentElement?.closest("details")?.id])).toEqual([
        ["needle", "first"],
        ["Another", "second"],
      ]);
      expect(match).toBe(matches[0]);
      expect(opened.map((d) => d.id)).toEqual(["first", "second"]);
      expect(openIds(doc)).toEqual(["first", "second", "already"]);
    }
  });

  it("holds every term but the last to a whole word, as the search does", () => {
    const doc = fixturePage();
    // "need" is not the last term, so it does not match "needle".
    expect(S.locateEach(doc, "one", "need answer").map((m) => m.word)).toEqual(["answer"]);
    expect(S.reveal(doc, "one", "need answer").opened.map((d) => d.id)).toEqual(["first"]);
  });

  it("counts a word two terms match once", () => {
    const doc = fixturePage();
    const { matches, opened } = S.reveal(doc, "one", "needle need");
    expect(matches.map((m) => m.word)).toEqual(["needle"]);
    expect(opened.map((d) => d.id)).toEqual(["first"]);
  });

  it("adds nothing for a term the section's body does not hold", () => {
    const doc = fixturePage();
    const { matches, opened } = S.reveal(doc, "one", "zzz another");
    expect(matches.map((m) => m.word)).toEqual(["Another"]);
    expect(opened.map((d) => d.id)).toEqual(["second"]);
  });

  it("points at the text node a word starts in when inline tags split it", () => {
    const doc = fixturePage();
    const match = S.locate(doc, "one", "splitw");
    expect(match?.word).toBe("splitword");
    expect(match?.node.data).toBe("sp");
    expect([match?.offset, match?.length]).toEqual([0, 2]);
  });

  it("reads sectitle and glossary headings the way the generator does", () => {
    const doc = fixturePage(
      '<div><h2 class="sec" id="a">A</h2></div><p class="sectitle">Wrapped title</p><p>a body</p>' +
        '<h2 class="sec" id="b">B</h2><br><p class="sectitle">After a br</p>' +
        '<p class="sectitle" id="c">Step C</p><p>c body</p>' +
        '<dl class="gloss"><div id="d"><dt>Term</dt><dd>d body</dd></div></dl>',
    );
    expect(S.sections(doc).map((r) => [r.anchor, collapse(r.text)])).toEqual([
      ["", ""],
      ["a", "a body"],
      ["b", "After a br"],
      ["c", "c body"],
      ["d", "d body"],
    ]);
  });
});

describe("the page reader agrees with the index on every real page (issue #1361)", () => {
  it("reads every page of the manual", () => {
    expect(PAGE_NAMES).toEqual(REAL.pages.map((p) => p.file));
  });

  it.each(PAGE_NAMES)("%s: the same records, anchors, and body text as the index", (name) => {
    const doc = parsePage(PAGE_HTML.get(name)!);
    const page = REAL.pages.findIndex((p) => p.file === name);
    const expected = REAL.sections.filter((s) => s.page === page).map((s) => [s.anchor, s.text]);
    const got = S.sections(doc)
      .map((r) => [r.anchor, collapse(r.text)])
      .filter(([anchor, text]) => anchor !== "" || text !== "");
    expect(got).toEqual(expected);
  });
});

// The invariant, enumerated: on every real page that has a <details>, for
// every record, every query of one distinct word of its body, and one
// two-word query per distinct word (the word with the word half the record's
// list away, so every word is a first, whole-word term once and a last,
// prefix term once): after the reveal, each term's match is the term's own
// word and no closed <details> encloses it (neither one that hides it nor one
// whose summary holds it); the matches are at most one per term, in document
// order, the first being the word the result's snippet starts from; the
// reveal opened only details around a match or the anchor's element, so a
// query opens at most one chain of nested accordions per term plus the
// anchor's; and closing what it opened restores the page.
const PAGES_WITH_DETAILS = PAGE_NAMES.filter((name) => /<details[\s>]/.test(PAGE_HTML.get(name)!));

function closedAncestors(node: Node): Element[] {
  const out: Element[] = [];
  for (let el = node.parentElement; el; el = el.parentElement) {
    if (el.tagName === "DETAILS" && !(el as HTMLDetailsElement).open) out.push(el);
  }
  return out;
}

function termOwns(t: { term: string; prefix: boolean }, word: string): boolean {
  const w = word.toLowerCase();
  return t.prefix ? w.startsWith(t.term) : w === t.term;
}

interface Tally {
  single: number;
  singleHidden: number;
  pairs: number;
  pairsTwoChains: number;
}

// Floors that keep the enumeration from passing vacuously. They apply to the
// Troubleshooting page only, whose 35 closed entries are what issue #1361 is
// about; another page that gains an accordion is checked for the invariant
// but held to no count.
const FLOOR_PAGE = "troubleshooting.html";
const FLOORS: Tally = { single: 1000, singleHidden: 900, pairs: 1000, pairsTwoChains: 800 };

// One page: parsed once, read by the page reader once, each record's
// one-record index prepared once, so a query costs one search and one reveal.
function enumeratePage(name: string): { problems: string[]; tally: Tally } {
  const doc = parsePage(PAGE_HTML.get(name)!);
  const records = S.sections(doc);
  const all = Array.from(doc.querySelectorAll("details"));
  const initially = all.map((d) => d.open);
  const page = REAL.pages.findIndex((p) => p.file === name);
  const tally: Tally = { single: 0, singleHidden: 0, pairs: 0, pairsTwoChains: 0 };
  const problems: string[] = [];

  // Returns how many matches the reveal had to open something for.
  function check(one: Index, anchor: string, query: string): number {
    const where = `#${anchor} ${JSON.stringify(query)}`;
    const terms = S.parseQuery(query);
    const [result] = S.search(one, query).results;
    const first = result ? marked(result.snippetParts)[0] : undefined;
    const target = anchor ? doc.getElementById(anchor) : null;
    const hiddenBefore = new Set<Match>();
    const { match, matches, opened } = S.reveal(doc, anchor, query, records);
    if (!match) {
      problems.push(`${where}: no match on the page`);
      return 0;
    }
    if (match !== matches[0]) problems.push(`${where}: match is not the first of matches`);
    if (match.word !== first) problems.push(`${where}: found ${match.word}, snippet ${first}`);
    if (matches.length > terms.length) problems.push(`${where}: ${matches.length} matches`);
    for (const t of terms) {
      if (!matches.some((m) => termOwns(t, m.word))) problems.push(`${where}: no match for ${t.term}`);
    }
    matches.forEach((m, i) => {
      if (i && m.start <= matches[i - 1].start) problems.push(`${where}: matches out of order`);
      if (closedAncestors(m.node).length) problems.push(`${where}: ${m.word} still closed`);
      if (opened.some((d) => d.contains(m.node))) hiddenBefore.add(m);
    });
    const around = (d: Element) => matches.some((m) => d.contains(m.node)) || (!!target && d.contains(target));
    if (!opened.every(around)) problems.push(`${where}: opened another`);
    opened.forEach((d) => {
      d.open = false;
    });
    if (all.some((d, i) => d.open !== initially[i])) problems.push(`${where}: changed others`);
    return hiddenBefore.size;
  }

  for (const record of REAL.sections.filter((s) => s.page === page)) {
    const one = index([REAL.pages[page]], [{ ...record, page: 0 }]);
    (one as Index & { __prepared?: unknown }).__prepared = S.prepare(one);
    const words = S.parseQuery(record.text).map((t) => t.term);
    words.forEach((word, i) => {
      tally.single++;
      if (check(one, record.anchor, word)) tally.singleHidden++;
      if (words.length < 2) return;
      tally.pairs++;
      const partner = words[(i + Math.ceil(words.length / 2)) % words.length];
      if (check(one, record.anchor, `${word} ${partner}`) >= 2) tally.pairsTwoChains++;
    });
  }
  return { problems, tally };
}

describe("every word inside a closed accordion is reachable (issue #1361)", () => {
  it("covers the troubleshooting page", () => {
    expect(PAGES_WITH_DETAILS).toContain(FLOOR_PAGE);
  });

  // The enumeration runs a few thousand real searches and reveals. When it
  // read the whole page again for every query it took about 5.5 s on a
  // shared CI runner, past vitest's 5 s default. It now reads each page once
  // (enumeratePage), and it still carries its own timeout, many times its
  // run time on one pinned core, because a shared runner can be that much
  // slower and a timeout there says nothing about the reveal.
  it.each(PAGES_WITH_DETAILS)(
    "%s",
    (name) => {
      const { problems, tally } = enumeratePage(name);
      expect(problems).toEqual([]);
      if (name !== FLOOR_PAGE) return;
      for (const key of Object.keys(FLOORS) as (keyof Tally)[]) {
        expect(
          tally[key],
          `${FLOOR_PAGE} ${key}: the floor keeps this enumeration from passing on a page whose ` +
            `entries no longer hide anything; if entries were removed on purpose, lower FLOORS ` +
            `in this file`,
        ).toBeGreaterThan(FLOORS[key]);
      }
    },
    60_000,
  );
});

describe("arriving from a result in the browser part (jsdom, issue #1361)", () => {
  const win = window as unknown as { HERD_MANUAL_SEARCH_INDEX?: Index };

  function arrive(url: string, main: string = FIX_MAIN) {
    window.history.replaceState(null, "", url);
    document.head.querySelectorAll("script").forEach((s) => s.remove());
    const fixture = fixturePage(main);
    document.body.replaceChildren(
      ...Array.from(fixture.body.childNodes).map((n) => document.importNode(n, true)),
    );
    new Function("module", manualJs)(undefined);
  }

  afterEach(() => {
    window.history.replaceState(null, "", "/");
    delete win.HERD_MANUAL_SEARCH_INDEX;
    document.body.textContent = "";
  });

  it("opens the accordion that hides the first match when the page loads", () => {
    arrive("/fix.html?q=needle#one");
    expect(openIds(document)).toEqual(["first", "already"]);
  });

  it("opens nothing for a link without a query", () => {
    arrive("/fix.html#one");
    expect(openIds(document)).toEqual(["already"]);
  });

  const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

  // The query stays in the URL, so the page's own in-page links change the
  // hash under it; those must land where they point and open nothing.
  it("reveals nothing on an ordinary hash change, such as an in-page link", async () => {
    arrive("/fix.html?q=pin#one");
    expect(openIds(document)).toEqual(["already"]);
    const link = document.createElement("a");
    link.href = "#two";
    document.body.appendChild(link);
    link.click();
    await tick();
    expect(window.location.hash).toBe("#two");
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    await tick();
    expect(openIds(document)).toEqual(["already"]);
  });

  function searchFor(query: string): { input: HTMLInputElement; option: HTMLAnchorElement } {
    const input = document.getElementById("msearch-input") as HTMLInputElement;
    input.focus();
    input.value = query;
    input.dispatchEvent(new Event("input"));
    return { input, option: document.querySelector('[role="option"]') as HTMLAnchorElement };
  }

  const FOLLOW: [string, (option: HTMLElement, input: HTMLInputElement) => void][] = [
    ["a click", (option) => option.click()],
    ["Enter", (_option, input) =>
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }))],
  ];

  it.each(FOLLOW)("reveals when %s follows a result that differs from the page's URL only in the hash", async (_name, follow) => {
    win.HERD_MANUAL_SEARCH_INDEX = index(
      [{ file: "fix.html", title: "Fix", kind: "page" }],
      [sec("two", "Two", "Outer outer words Inner deep pin")],
    );
    arrive("/fix.html?q=pin#one");
    expect(openIds(document)).toEqual(["already"]);
    const { input, option } = searchFor("pin");
    expect(option.href).toBe(window.location.href.replace("#one", "#two"));
    follow(option, input);
    await tick();
    expect(window.location.hash).toBe("#two");
    expect(openIds(document).sort()).toEqual(["already", "inner", "outer"]);
  });

  it.each(FOLLOW)("reveals when %s follows a result to the URL the page already has", async (_name, follow) => {
    win.HERD_MANUAL_SEARCH_INDEX = index(
      [{ file: "fix.html", title: "Fix", kind: "page" }],
      [sec("one", "Needle heading", "The needle answer.")],
    );
    arrive("/fix.html?q=needle#one");
    const first = document.getElementById("first") as HTMLDetailsElement;
    first.open = false;
    const { input, option } = searchFor("needle");
    expect(option.href).toBe(window.location.href);
    follow(option, input);
    await tick();
    expect(first.open).toBe(true);
  });
});
