// Functional tests for the manual's figure pins and their legend links
// (docs/manual/assets/annotate.js).
//
// The manual is static HTML under docs/manual/, outside this app. These tests read
// annotate.js's exact text from disk, as manualSearch.test.ts does with manual.js, and
// run it inside jsdom over a small figure and legend: each pin with a pictured legend
// item becomes a link named by its number and the item's bold lead; hovering or
// focusing a pin or its item highlights the pair and dims the rest; following a pin
// moves focus to its item; the item's button moves focus back to the pin; a legend
// item with no pin and a pin with no item are left unlinked. jsdom has no layout, so
// where marks sit is not tested here: the engine test
// tests/e2e/test_manual_shots_engine_playwright.py measures that in Chromium against
// scripts/manual_shots.py's geometry, and drives the same keyboard path there.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";

interface NodeFs {
  readFileSync(path: URL, encoding: "utf-8"): string;
}
const nodeFs = (
  globalThis as unknown as {
    process: { getBuiltinModule(id: string): unknown };
  }
).process.getBuiltinModule("node:fs") as NodeFs;

// A variable base keeps Vite from rewriting `new URL(..., import.meta.url)`
// into an asset import, which its fs.allow check would refuse.
const HERE = import.meta.url;
const annotateJs = nodeFs.readFileSync(
  new URL("../../../../docs/manual/assets/annotate.js", HERE),
  "utf-8",
);

// Pins 1 and 2 have pictured items; pin 3's item is not pictured; pin 5 has no item;
// item 4 has no pin. Pin 2 is a bracket, pin 3 a plain pin, pin 1 a ring with the old
// colour attribute, which annotate.js no longer reads.
const FIGURE = `
<figure class="shot"><div class="shot-frame"><div class="shot-stage">
  <div data-anno="1" data-anno-color="blue">a</div>
  <div data-anno="2" data-anno-shape="bracket" data-anno-pin="r">b</div>
  <div data-anno="3" data-anno-noring>c</div>
  <div data-anno="5" data-anno-noring>e</div>
</div></div><p class="shotcap">Caption.</p></figure>
<!-- the legend comes right after the figure -->
<ol class="legend">
  <li><b>Owner</b>: who holds it.</li>
  <li><strong>The activity.</strong> One row per device.</li>
  <li data-not-pictured="admin only"><span class="badge not-pictured">not pictured</span> <b>Classify now</b>: admins.</li>
  <li><b>Unpinned</b>: an item no pin points at.</li>
</ol>
<p>After.</p>`;

function run(): void {
  new Function(annotateJs)();
}

function pin(n: string): HTMLElement {
  const found = document.querySelector<HTMLElement>(
    `.anno-pin[data-anno-n="${n}"]`,
  );
  if (!found) throw new Error(`no pin ${n}`);
  return found;
}

function item(n: number): HTMLLIElement {
  return document.querySelectorAll<HTMLLIElement>("ol.legend > li")[n - 1];
}

function figure(): HTMLElement {
  return document.querySelector("figure") as HTMLElement;
}

// [is the figure dimmed, the active pins, the active marks, the active items]
function state(): [boolean, string[], string[], number[]] {
  const active = (sel: string) =>
    [...document.querySelectorAll(sel)]
      .filter((e) => e.classList.contains("is-active"))
      .map((e) => e.getAttribute("data-anno-n") as string);
  return [
    figure().classList.contains("anno-dim"),
    active(".anno-pin"),
    active(".anno-mark"),
    [...document.querySelectorAll("ol.legend > li")]
      .map((li, i) => (li.classList.contains("is-active") ? i + 1 : 0))
      .filter((i) => i > 0),
  ];
}

const REST: ReturnType<typeof state> = [false, [], [], []];

let scrolls: { el: Element; opts: unknown }[];

beforeEach(() => {
  scrolls = [];
  Element.prototype.scrollIntoView = vi.fn(function (
    this: Element,
    opts?: unknown,
  ) {
    scrolls.push({ el: this, opts });
  }) as unknown as Element["scrollIntoView"];
  document.body.innerHTML = FIGURE;
  run();
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("annotate.js draws every pin and mark in one colour", () => {
  it("draws a pin per data-anno, a ring, a bracket, and no colour but --anno's", () => {
    expect(
      [...document.querySelectorAll(".anno-pin")].map((p) => p.textContent),
    ).toEqual(["1", "2", "3", "5"]);
    const svg = document.querySelector("svg.anno-layer") as SVGElement;
    expect(svg.getAttribute("aria-hidden")).toBe("true");
    expect(svg.querySelectorAll("rect.anno-ring")).toHaveLength(1);
    expect(svg.querySelectorAll("polyline.anno-bracket")).toHaveLength(1);
    expect(svg.querySelectorAll(".anno-mark")).toHaveLength(4);
    const strokes = new Set(
      [...svg.querySelectorAll("[stroke]")].map((e) =>
        e.getAttribute("stroke"),
      ),
    );
    expect([...strokes]).toEqual(["#dc2626"]);
    expect(document.body.innerHTML).not.toContain("#2563eb");
  });
});

describe("a pin with a pictured legend item is a link to it", () => {
  it("names each linked pin by its number and its item's bold lead", () => {
    expect(pin("1").tagName).toBe("A");
    expect(pin("1").getAttribute("aria-label")).toBe(
      "Pin 1: Owner, go to its legend item",
    );
    // the lead's trailing full stop is dropped
    expect(pin("2").getAttribute("aria-label")).toBe(
      "Pin 2: The activity, go to its legend item",
    );
    expect(pin("1").getAttribute("href")).toBe("#" + item(1).id);
    expect(item(1).id).toBe("legend-1-1");
    expect(item(1).getAttribute("tabindex")).toBe("-1");
  });

  it("keeps an item's own id", () => {
    document.body.innerHTML = FIGURE.replace(
      "<li><b>Owner</b>",
      '<li id="owner"><b>Owner</b>',
    );
    run();
    expect(pin("1").getAttribute("href")).toBe("#owner");
  });

  it("gives each linked item a button named for its pin", () => {
    const chips = [
      ...document.querySelectorAll<HTMLButtonElement>("button.anno-chip"),
    ];
    expect(chips.map((c) => c.getAttribute("aria-label"))).toEqual([
      "Show pin 1, Owner, in the figure",
      "Show pin 2, The activity, in the figure",
    ]);
    expect(chips.map((c) => c.parentElement)).toEqual([item(1), item(2)]);
    expect(chips.every((c) => c.type === "button")).toBe(true);
  });
});

describe("pins and items that do not pair are drawn but not linked", () => {
  it("leaves a pin with no legend item as a hidden, unfocusable number", () => {
    expect(pin("5").tagName).toBe("SPAN");
    expect(pin("5").getAttribute("aria-hidden")).toBe("true");
    expect(pin("5").hasAttribute("href")).toBe(false);
  });

  it("does not link a pin to a not-pictured item", () => {
    expect(pin("3").tagName).toBe("SPAN");
    expect(item(3).querySelector("button")).toBeNull();
    expect(item(3).hasAttribute("tabindex")).toBe(false);
  });

  it("leaves a legend item with no pin alone, and hovering it changes nothing", () => {
    expect(item(4).querySelector("button")).toBeNull();
    expect(item(4).hasAttribute("data-anno-n")).toBe(false);
    item(4).dispatchEvent(new MouseEvent("mouseenter"));
    expect(state()).toEqual(REST);
  });

  it("links nothing when the figure has no legend after it", () => {
    document.body.innerHTML = FIGURE.replace(
      /<ol class="legend">[\s\S]*<\/ol>/,
      "",
    );
    run();
    expect(document.querySelectorAll("a.anno-pin")).toHaveLength(0);
    expect(document.querySelectorAll(".anno-pin")).toHaveLength(4);
  });

  it("links nothing when something other than the legend comes first", () => {
    document.body.innerHTML = FIGURE.replace(
      "<!-- the legend",
      "<p>between</p><!-- the legend",
    );
    run();
    expect(document.querySelectorAll("a.anno-pin")).toHaveLength(0);
    expect(document.querySelectorAll("button.anno-chip")).toHaveLength(0);
  });
});

describe("hover and focus highlight the pair and dim the rest", () => {
  it("highlights pin, mark, and item on hovering a pin, and clears on leaving", () => {
    expect(state()).toEqual(REST);
    pin("1").dispatchEvent(new MouseEvent("mouseenter"));
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
    pin("1").dispatchEvent(new MouseEvent("mouseleave"));
    expect(state()).toEqual(REST);
  });

  it("highlights the pin on hovering its legend item", () => {
    item(2).dispatchEvent(new MouseEvent("mouseenter"));
    expect(state()).toEqual([true, ["2"], ["2"], [2]]);
    item(2).dispatchEvent(new MouseEvent("mouseleave"));
    expect(state()).toEqual(REST);
  });

  it("highlights on focus of a pin or of the item's button, and clears on blur", () => {
    pin("2").focus();
    expect(document.activeElement).toBe(pin("2"));
    expect(state()).toEqual([true, ["2"], ["2"], [2]]);
    (item(1).querySelector("button") as HTMLButtonElement).focus();
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
    (document.activeElement as HTMLElement).blur();
    expect(state()).toEqual(REST);
  });

  it("lets the mouse preview another pair while focus stays, then returns to it", () => {
    pin("1").focus();
    item(2).dispatchEvent(new MouseEvent("mouseenter"));
    expect(state()).toEqual([true, ["2"], ["2"], [2]]);
    item(2).dispatchEvent(new MouseEvent("mouseleave"));
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
  });
});

describe("following a pin and its item's button", () => {
  it("moves focus to the item on a click, scrolling smoothly, without changing the URL", () => {
    const click = new MouseEvent("click", { bubbles: true, cancelable: true });
    pin("1").dispatchEvent(click);
    expect(click.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(item(1));
    expect(scrolls).toEqual([
      { el: item(1), opts: { block: "center", behavior: "smooth" } },
    ]);
    expect(window.location.hash).toBe("");
    // focus inside the item keeps the pair highlighted
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
  });

  it("scrolls without animation when the reader asks for reduced motion", () => {
    vi.stubGlobal("matchMedia", (q: string) => ({
      matches: q.includes("reduce"),
      media: q,
    }));
    pin("2").dispatchEvent(
      new MouseEvent("click", { bubbles: true, cancelable: true }),
    );
    expect(scrolls).toEqual([
      { el: item(2), opts: { block: "center", behavior: "auto" } },
    ]);
  });

  it("follows a pin with Enter from the keyboard", async () => {
    const user = userEvent.setup();
    pin("2").focus();
    await user.keyboard("{Enter}");
    expect(document.activeElement).toBe(item(2));
  });

  it("reaches the pins by Tab, in order, then the items' buttons", async () => {
    const user = userEvent.setup();
    const seen: string[] = [];
    for (let i = 0; i < 4; i++) {
      await user.tab();
      seen.push(
        (document.activeElement as HTMLElement).getAttribute(
          "aria-label",
        ) as string,
      );
    }
    expect(seen).toEqual([
      "Pin 1: Owner, go to its legend item",
      "Pin 2: The activity, go to its legend item",
      "Show pin 1, Owner, in the figure",
      "Show pin 2, The activity, in the figure",
    ]);
  });

  it("moves focus from an item's button back to its pin, with Enter or Space", async () => {
    const user = userEvent.setup();
    const chip = item(2).querySelector("button") as HTMLButtonElement;
    chip.focus();
    await user.keyboard("{Enter}");
    expect(document.activeElement).toBe(pin("2"));
    expect(scrolls[scrolls.length - 1]).toEqual({
      el: pin("2"),
      opts: { block: "center", behavior: "smooth" },
    });
    chip.focus();
    await user.keyboard(" ");
    expect(document.activeElement).toBe(pin("2"));
  });
});

describe("a redraw keeps the pins", () => {
  it("keeps the same focused pin, one button per item, and the highlight", () => {
    const before = pin("1");
    before.focus();
    (window as unknown as { HERDannotate: () => void }).HERDannotate();
    expect(pin("1")).toBe(before);
    expect(document.activeElement).toBe(before);
    expect(document.querySelectorAll(".anno-pin")).toHaveLength(4);
    expect(document.querySelectorAll("button.anno-chip")).toHaveLength(2);
    expect(document.querySelectorAll("svg.anno-layer")).toHaveLength(1);
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
  });

  it("drops the pin of an element that lost its data-anno", () => {
    document.querySelector('[data-anno="5"]')?.removeAttribute("data-anno");
    (window as unknown as { HERDannotate: () => void }).HERDannotate();
    expect(
      [...document.querySelectorAll(".anno-pin")].map((p) => p.textContent),
    ).toEqual(["1", "2", "3"]);
  });
});
