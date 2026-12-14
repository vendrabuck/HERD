// Functional tests for the manual's figure pins and their legend links
// (docs/manual/assets/annotate.js).
//
// The manual is static HTML under docs/manual/, outside this app. These tests read
// annotate.js's exact text from disk, as manualSearch.test.ts does with manual.js, and
// run it inside jsdom over a small figure and legend: each pin with a pictured legend
// item becomes a link named by its number and the item's bold lead; hovering or
// focusing a pin or its item highlights the pair and dims the rest, and a mouse press
// in an item does not hold it; following a pin moves focus to its item; the item's
// button moves focus back to the pin; a legend item with no pin and a pin with no item
// are left unlinked; the pins and the legend's buttons are one tab stop each, in pin
// order, with arrow keys, Home, and End inside; and every real manual page keeps that
// order and one stop per group. The dimmed marks' opacity is read from manual.css and
// held to 3:1 against white. jsdom has no layout, so
// where marks sit is not tested here: the engine test
// tests/e2e/test_manual_shots_engine_playwright.py measures that in Chromium against
// scripts/manual_shots.py's geometry, and drives the same keyboard path there.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";

interface NodeFs {
  readFileSync(path: URL, encoding: "utf-8"): string;
}
interface NodeFsDir {
  readdirSync(path: URL): string[];
}
const nodeFs = (
  globalThis as unknown as {
    process: { getBuiltinModule(id: string): unknown };
  }
).process.getBuiltinModule("node:fs") as NodeFs & NodeFsDir;

// A variable base keeps Vite from rewriting `new URL(..., import.meta.url)`
// into an asset import, which its fs.allow check would refuse.
const HERE = import.meta.url;
const MANUAL = new URL("../../../../docs/manual/", HERE);
const annotateJs = nodeFs.readFileSync(
  new URL("assets/annotate.js", MANUAL),
  "utf-8",
);
const manualCss = nodeFs.readFileSync(
  new URL("assets/manual.css", MANUAL),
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
  <li><b>Owner</b>: who holds it, as <a href="#after">the list</a> shows.</li>
  <li><strong>The activity.</strong> One row per device.</li>
  <li data-not-pictured="admin only"><span class="badge not-pictured">not pictured</span> <b>Classify now</b>: admins.</li>
  <li><b>Unpinned</b>: an item no pin points at.</li>
</ol>
<p id="after">After.</p>`;

// Three pictured items whose annotated elements come in DOM order 3, 1, 2.
const OUT_OF_ORDER = `
<figure class="shot"><div class="shot-frame"><div class="shot-stage">
  <div data-anno="3" data-anno-noring>c</div>
  <div data-anno="1" data-anno-noring>a</div>
  <div data-anno="2" data-anno-noring>b</div>
</div></div></figure>
<ol class="legend">
  <li><b>First</b>: one.</li>
  <li><b>Second</b>: two.</li>
  <li><b>Third</b>: three.</li>
</ol>
<p id="after">After, with <a href="#top">a link</a>.</p>`;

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
  window.history.replaceState(null, "", window.location.pathname);
  vi.unstubAllGlobals();
});

function label(): string {
  const el = document.activeElement as HTMLElement;
  return el.getAttribute("aria-label") ?? el.tagName;
}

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
    // An item is focusable only while a pin has sent focus to it.
    expect(item(1).hasAttribute("tabindex")).toBe(false);
  });

  it("names a pin by the text before the first colon when its item has no bold lead", () => {
    document.body.innerHTML = FIGURE.replace(
      "<li><b>Owner</b>: who holds it,",
      "<li>Owner field: who holds it,",
    );
    run();
    expect(pin("1").getAttribute("aria-label")).toBe(
      "Pin 1: Owner field, go to its legend item",
    );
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

  it("hands the highlight back to keyboard focus on a key press, over a resting mouse", async () => {
    const user = userEvent.setup();
    item(2).dispatchEvent(new MouseEvent("mouseenter"));
    expect(state()).toEqual([true, ["2"], ["2"], [2]]);
    await user.tab();
    expect(label()).toBe("Pin 1: Owner, go to its legend item");
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
    // the mouse still rests on item 2, and a key that moves nothing still hands over
    pin("1").focus();
    item(2).dispatchEvent(new MouseEvent("mouseenter"));
    await user.keyboard("{Shift}");
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
  });
});

describe("each figure's pin group is named by its caption's bold lead", () => {
  it("gives two figures on one page two names", () => {
    document.body.innerHTML =
      FIGURE.replace(
        '<p class="shotcap">Caption.</p>',
        '<p class="shotcap"><b>The reservations list.</b> Everyone\'s bookings.</p>',
      ) +
      OUT_OF_ORDER.replace(
        "</div></div></figure>",
        '</div></div><p class="shotcap"><strong>The detail modal:</strong> one row.</p></figure>',
      );
    run();
    expect(
      [...document.querySelectorAll(".anno-pins")].map((g) =>
        g.getAttribute("aria-label"),
      ),
    ).toEqual(["Pins: The reservations list", "Pins: The detail modal"]);
  });
});

describe("a mouse press in a legend item does not hold the highlight", () => {
  it("lets keyboard focus highlight the item again after a mouse press in it", async () => {
    const user = userEvent.setup();
    await user.click(item(1));
    await user.hover(document.getElementById("after") as HTMLElement);
    expect(state()).toEqual(REST);
    // the press is over: keyboard focus reaching inside item 1 highlights pair 1
    (item(1).querySelector("button") as HTMLButtonElement).focus();
    await user.tab();
    expect(document.activeElement).toBe(item(1).querySelector("a"));
    expect(state()).toEqual([true, ["1"], ["1"], [1]]);
  });

  it("leaves nothing dimmed after a click in an item's text and the pointer leaving", async () => {
    const user = userEvent.setup();
    await user.click(item(2));
    expect(document.activeElement).not.toBe(item(2));
    await user.hover(document.getElementById("after") as HTMLElement);
    expect(state()).toEqual(REST);
  });

  it("leaves nothing dimmed after a click on a link inside an item", async () => {
    const user = userEvent.setup();
    const link = item(1).querySelector("a") as HTMLAnchorElement;
    await user.click(link);
    expect(document.activeElement).toBe(link);
    await user.hover(document.getElementById("after") as HTMLElement);
    expect(state()).toEqual(REST);
  });

  it("still lets the reader select an item's text", async () => {
    const user = userEvent.setup();
    const text = item(2).lastChild as Text;
    await user.pointer([
      { keys: "[MouseLeft>]", target: item(2), node: text, offset: 1 },
      { node: text, offset: 13 },
      { keys: "[/MouseLeft]" },
    ]);
    expect(window.getSelection()?.toString()).toBe("One row per ");
    await user.hover(document.getElementById("after") as HTMLElement);
    expect(state()).toEqual(REST);
  });

  it("still highlights when focus reaches inside the item from the keyboard", async () => {
    const user = userEvent.setup();
    const link = item(1).querySelector("a") as HTMLAnchorElement;
    (item(1).querySelector("button") as HTMLButtonElement).focus();
    await user.tab();
    expect(document.activeElement).toBe(link);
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
    expect(item(1).getAttribute("tabindex")).toBe("-1");
    // leaving the item makes it unfocusable again
    (item(1).querySelector("button") as HTMLButtonElement).focus();
    expect(item(1).hasAttribute("tabindex")).toBe(false);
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

  it("makes the pins one tab stop and the legend's buttons another", async () => {
    const user = userEvent.setup();
    const seen: string[] = [];
    for (let i = 0; i < 4; i++) {
      await user.tab();
      seen.push(label());
    }
    // the pins' stop, the buttons' stop, then the link in item 1, then out of the page
    expect(seen).toEqual([
      "Pin 1: Owner, go to its legend item",
      "Show pin 1, Owner, in the figure",
      "A",
      "BODY",
    ]);
    const group = document.querySelector(".anno-pins") as HTMLElement;
    expect(group.getAttribute("role")).toBe("toolbar");
    // this caption has no bold lead, so the group gets the fallback name
    expect(group.getAttribute("aria-label")).toBe("Figure pins");
    expect(
      [...document.querySelectorAll("a.anno-pin")].map((p) =>
        p.getAttribute("tabindex"),
      ),
    ).toEqual(["0", "-1"]);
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

describe("pins in pin order, one tab stop, arrow keys inside", () => {
  beforeEach(() => {
    document.body.innerHTML = OUT_OF_ORDER;
    run();
  });

  it("puts the pins in pin order whatever the order of the elements", async () => {
    expect(
      [...document.querySelectorAll(".anno-pins > .anno-pin")].map(
        (p) => p.textContent,
      ),
    ).toEqual(["1", "2", "3"]);
    const user = userEvent.setup();
    await user.tab();
    expect(label()).toBe("Pin 1: First, go to its legend item");
  });

  it("moves among the pins with the arrows, wrapping, and Home and End", async () => {
    const user = userEvent.setup();
    await user.tab();
    const seen: string[] = [];
    for (const key of [
      "{ArrowRight}",
      "{ArrowRight}",
      "{ArrowRight}",
      "{ArrowLeft}",
      "{Home}",
      "{End}",
      "{ArrowDown}",
      "{ArrowUp}",
    ]) {
      await user.keyboard(key);
      seen.push((document.activeElement as HTMLElement).textContent as string);
    }
    expect(seen).toEqual(["2", "3", "1", "3", "1", "3", "1", "3"]);
    // the pin last reached is the group's one stop
    expect(
      [...document.querySelectorAll("a.anno-pin")].map((p) =>
        p.getAttribute("tabindex"),
      ),
    ).toEqual(["-1", "-1", "0"]);
    await user.tab();
    expect(label()).toBe("Show pin 1, First, in the figure");
    await user.tab({ shift: true });
    expect(label()).toBe("Pin 3: Third, go to its legend item");
  });

  it("leaves an arrow with a modifier to the browser", async () => {
    const user = userEvent.setup();
    await user.tab();
    await user.keyboard("{Shift>}{ArrowRight}{/Shift}");
    expect(label()).toBe("Pin 1: First, go to its legend item");
  });

  it("moves among the legend's buttons the same way, and the way back works", async () => {
    const user = userEvent.setup();
    await user.tab();
    await user.tab();
    expect(label()).toBe("Show pin 1, First, in the figure");
    await user.keyboard("{ArrowDown}");
    expect(label()).toBe("Show pin 2, Second, in the figure");
    await user.keyboard("{End}");
    expect(label()).toBe("Show pin 3, Third, in the figure");
    await user.keyboard("{ArrowRight}");
    expect(label()).toBe("Show pin 1, First, in the figure");
    await user.keyboard("{End}{Enter}");
    // the button sends focus to its pin, which becomes the pins' stop
    expect(label()).toBe("Pin 3: Third, go to its legend item");
    // Enter on pin 3 lands on item 3; Tab from there reaches item 3's button
    await user.keyboard("{Home}{ArrowRight}{Enter}");
    expect(document.activeElement).toBe(item(2));
    await user.tab();
    expect(label()).toBe("Show pin 2, Second, in the figure");
    await user.keyboard("{Enter}");
    expect(label()).toBe("Pin 2: Second, go to its legend item");
    // one stop each still: the pins, the buttons, the page's link
    (document.activeElement as HTMLElement).blur();
    const seen: string[] = [];
    for (let i = 0; i < 3; i++) {
      await user.tab();
      seen.push(label());
    }
    expect(seen).toEqual([
      "Pin 2: Second, go to its legend item",
      "Show pin 2, Second, in the figure",
      "A",
    ]);
  });
});

describe("every real manual page keeps its pins in order, one stop and one name per group", () => {
  const pages = nodeFs
    .readdirSync(MANUAL)
    .filter((f) => f.endsWith(".html") && !f.startsWith("release-"))
    .sort();

  it("finds the pages with pins", () => {
    expect(pages.length).toBeGreaterThan(10);
  });

  it.each(pages)("%s", async (file) => {
    const html = nodeFs.readFileSync(new URL(file, MANUAL), "utf-8");
    // Parse the page and move its body over without the scripts; annotate.js is run by hand below.
    const page = new DOMParser().parseFromString(html, "text/html");
    page.querySelectorAll("script").forEach((s) => s.remove());
    document.body.replaceChildren(
      ...[...page.body.childNodes].map((node) => document.importNode(node, true)),
    );
    run();
    const user = userEvent.setup();
    for (const group of document.querySelectorAll<HTMLElement>(".anno-pins")) {
      const all = [...group.children].map((p) => Number(p.textContent));
      expect(all).toEqual([...all].sort((a, b) => a - b));
      const links = [...group.querySelectorAll<HTMLElement>("a.anno-pin")];
      if (!links.length) continue;
      expect(links.map((p) => p.getAttribute("tabindex"))).toEqual(
        links.map((_, i) => (i === 0 ? "0" : "-1")),
      );
      // the arrows walk the linked pins in pin order and wrap
      links[0].focus();
      const walked: string[] = [];
      for (let i = 0; i < links.length; i++) {
        await user.keyboard("{ArrowRight}");
        walked.push((document.activeElement as HTMLElement).textContent as string);
      }
      expect(walked).toEqual([
        ...links.slice(1).map((p) => p.textContent as string),
        links[0].textContent as string,
      ]);
    }
    // every pin group on the page has its own name
    const names = [...document.querySelectorAll(".anno-pins[role=toolbar]")].map(
      (g) => g.getAttribute("aria-label"),
    );
    expect(new Set(names).size).toBe(names.length);
    // and every one comes from its caption: no real figure falls back to "Figure pins"
    expect(names.filter((n) => !(n as string).startsWith("Pins: "))).toEqual([]);
    for (const legend of document.querySelectorAll("ol.legend")) {
      const chips = [...legend.querySelectorAll("button.anno-chip")];
      if (!chips.length) continue;
      expect(chips.filter((c) => c.getAttribute("tabindex") === "0")).toEqual([
        chips[0],
      ]);
    }
  });
});

describe("a dimmed mark keeps 3:1 against white", () => {
  // sRGB relative luminance of 0 to 255 channels, and the contrast ratio, WCAG 2.1
  const lum = (rgb: number[]): number => {
    const l = rgb.map((c) => {
      const v = c / 255;
      return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2];
  };
  const ratio = (a: number, b: number) =>
    (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);

  it("fades a dimmed ring or bracket to .7, whose blend on white is at least 3:1", () => {
    const rule = /\.anno-dim \.anno-mark\{opacity:([0-9.]+);\}/.exec(manualCss);
    expect(rule).not.toBeNull();
    const opacity = Number((rule as RegExpExecArray)[1]);
    expect(opacity).toBe(0.7);
    const anno = (/--anno:(#[0-9a-f]{6});/.exec(manualCss) as RegExpExecArray)[1];
    const blend = [1, 3, 5].map(
      (i) => parseInt(anno.slice(i, i + 2), 16) * opacity + 255 * (1 - opacity),
    );
    const white = lum([255, 255, 255]);
    expect(ratio(lum(blend), white)).toBeGreaterThanOrEqual(3);
    // gray-50, the dialog's row tint, too
    expect(ratio(lum(blend), lum([249, 250, 251]))).toBeGreaterThanOrEqual(3);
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
