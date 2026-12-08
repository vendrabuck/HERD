import { describe, expect, it } from "vitest";
import { containedText, isolated } from "@/lib/operatorText";

// Every character below is written out with escapes, never through the
// product's helper. The classes are UAX #9's.
const LRI = "\u2066";
const RLI = "\u2067";
const FSI = "\u2068";
const PDI = "\u2069";
const RLO = "\u202E";
const ALEF = "\u05D0";
const OPENERS = [LRI, RLI, FSI];
// Marks and embedding or override controls: contained by an isolate as they are.
const INNER_CONTROLS = ["\u061C", "\u200E", "\u200F", "\u202A", "\u202B", "\u202C", "\u202D", "\u202E"];
// Bidi class B (paragraph separator), then class S (segment separator).
const PARAGRAPH_SEPARATORS = ["\u000A", "\u000D", "\u001C", "\u001D", "\u001E", "\u0085", "\u2029"];
const SEGMENT_SEPARATORS = ["\u0009", "\u000B", "\u001F"];
const SEPARATORS = [...PARAGRAPH_SEPARATORS, ...SEGMENT_SEPARATORS];
const CLASS = [...INNER_CONTROLS, ...OPENERS, PDI, ...SEPARATORS];

const hex = (text: string) =>
  Array.from(text)
    .map((c) => `U+${c.codePointAt(0)!.toString(16).toUpperCase().padStart(4, "0")}`)
    .join(" ");

/**
 * The index of the U+2069 that matches the isolate initiator at index 0 (UAX #9
 * BD9: the first U+2069 after it with as many initiators as U+2069s between),
 * or -1 when a paragraph separator ends the paragraph first or none matches.
 */
function matchOfLeadingIsolate(text: string): number {
  const points = Array.from(text);
  let open = 0;
  for (let i = 0; i < points.length; i++) {
    const point = points[i];
    if (PARAGRAPH_SEPARATORS.includes(point)) return -1;
    if (OPENERS.includes(point)) open++;
    else if (point === PDI && open > 0) {
      open--;
      if (open === 0) return i;
    }
  }
  return -1;
}

/** True when every isolate `text` opens is closed and no U+2069 closes nothing, paired as BD9 pairs them. */
function balanced(text: string): boolean {
  let open = 0;
  for (const point of text) {
    if (OPENERS.includes(point)) open++;
    else if (point === PDI) {
      if (open === 0) return false;
      open--;
    }
  }
  return open === 0;
}

/** The invariant, checked on the output alone: one isolate, closed by its last character, no separator. */
function expectContained(input: string) {
  const out = isolated(input);
  const points = Array.from(out);
  expect(points[0], hex(input)).toBe(FSI);
  expect(matchOfLeadingIsolate(out), hex(input)).toBe(points.length - 1);
  expect(
    points.filter((c) => SEPARATORS.includes(c)),
    hex(input),
  ).toEqual([]);
  // Every character but the isolate controls is kept, in order; separators read as spaces.
  const plain = (text: string) =>
    Array.from(text)
      .filter((c) => c !== PDI && !OPENERS.includes(c))
      .map((c) => (SEPARATORS.includes(c) ? " " : c))
      .join("");
  expect(plain(out), hex(input)).toBe(plain(input));
  // No isolate initiator is dropped.
  expect(
    points.filter((c) => OPENERS.includes(c)).length - 1,
    hex(input),
  ).toBe(Array.from(input).filter((c) => OPENERS.includes(c)).length);
  return out;
}

describe("isolated keeps operator text inside its isolate (issue #1841)", () => {
  it("wraps text between U+2068 and U+2069, and leaves a plain or right-to-left name as it is", () => {
    expect(isolated("pve-01")).toBe("\u2068pve-01\u2069");
    expect(isolated("")).toBe("\u2068\u2069");
    expect(isolated(`${ALEF}\u05D1-01`)).toBe(`\u2068${ALEF}\u05D1-01\u2069`);
    expect(isolated("a b\u00A0c")).toBe("\u2068a b\u00A0c\u2069");
    // An astral character (two UTF-16 units) and a lone surrogate of either half come back as they are.
    expect(isolated("clef-\u{1D11E}-1")).toBe("\u2068clef-\u{1D11E}-1\u2069");
    expect(isolated("\u{1D11E}")).toBe("\u2068\uD834\uDD1E\u2069");
    expect(isolated("a\uD834b")).toBe("\u2068a\uD834b\u2069");
    expect(isolated("a\uDD1Eb")).toBe("\u2068a\uDD1Eb\u2069");
    expect(isolated("\uD834")).toBe("\u2068\uD834\u2069");
  });

  it.each(INNER_CONTROLS.map((c) => [hex(c), c]))(
    "keeps %s where it is: the closing U+2069 ends it, at the start, middle, or end, beside a right-to-left letter",
    (_name, c) => {
      for (const text of [`${c}ab`, `a${c}b`, `ab${c}`, `${c}${ALEF}x`, `${ALEF}${c}x`, `x${ALEF}${c}`]) {
        expect(isolated(text), hex(text)).toBe(`${FSI}${text}${PDI}`);
        expectContained(text);
      }
    },
  );

  it.each(OPENERS.map((c) => [hex(c), c]))(
    "closes an unmatched %s at the end of the text, at the start, middle, or end, beside a right-to-left letter",
    (_name, o) => {
      expect(isolated(`${o}ab`)).toBe(`${FSI}${o}ab${PDI}${PDI}`);
      expect(isolated(`a${o}b`)).toBe(`${FSI}a${o}b${PDI}${PDI}`);
      expect(isolated(`ab${o}`)).toBe(`${FSI}ab${o}${PDI}${PDI}`);
      expect(isolated(`${ALEF}${o}x`)).toBe(`${FSI}${ALEF}${o}x${PDI}${PDI}`);
      expect(isolated(`${o}${ALEF}x`)).toBe(`${FSI}${o}${ALEF}x${PDI}${PDI}`);
      expect(containedText(`${o}`)).toBe(`${o}${PDI}`);
    },
  );

  it("drops a U+2069 that closes nothing the text opened, at the start, middle, or end, beside a right-to-left letter", () => {
    expect(isolated(`${PDI}ab`)).toBe(`${FSI}ab${PDI}`);
    expect(isolated(`a${PDI}b`)).toBe(`${FSI}ab${PDI}`);
    expect(isolated(`ab${PDI}`)).toBe(`${FSI}ab${PDI}`);
    expect(isolated(`${ALEF}${PDI}x`)).toBe(`${FSI}${ALEF}x${PDI}`);
    expect(isolated(`x${PDI}${ALEF}`)).toBe(`${FSI}x${ALEF}${PDI}`);
    expect(containedText(PDI)).toBe("");
  });

  it.each(SEPARATORS.map((c) => [hex(c), c]))(
    "turns the separator %s into a space, at the start, middle, or end, beside a right-to-left letter",
    (_name, s) => {
      expect(isolated(`${s}ab`)).toBe(`${FSI} ab${PDI}`);
      expect(isolated(`a${s}b`)).toBe(`${FSI}a b${PDI}`);
      expect(isolated(`ab${s}`)).toBe(`${FSI}ab ${PDI}`);
      expect(isolated(`${ALEF}${s}x`)).toBe(`${FSI}${ALEF} x${PDI}`);
      expect(isolated(`${s}${s}`)).toBe(`${FSI}  ${PDI}`);
    },
  );

  it("the two reported shapes stay inside: db, U+2069, U+202E, -root; and U+05D0, U+2067, x", () => {
    expect(isolated(`db${PDI}${RLO}-root`)).toBe(`${FSI}db${RLO}-root${PDI}`);
    expect(isolated(`${ALEF}${RLI}x`)).toBe(`${FSI}${ALEF}${RLI}x${PDI}${PDI}`);
    expect(isolated(`${ALEF}${LRI}x`)).toBe(`${FSI}${ALEF}${LRI}x${PDI}${PDI}`);
    expect(isolated(`${ALEF}${FSI}x`)).toBe(`${FSI}${ALEF}${FSI}x${PDI}${PDI}`);
    expect(isolated(`db\u2029${RLO}-root`)).toBe(`${FSI}db ${RLO}-root${PDI}`);
    expect(isolated(`db\n${RLO}-root`)).toBe(`${FSI}db ${RLO}-root${PDI}`);
  });

  it("keeps every nested balanced pair of isolates exactly as written", () => {
    for (const outer of OPENERS) {
      for (const inner of OPENERS) {
        const text = `${outer}a${inner}${ALEF}${RLO}b${PDI}c${PDI}d`;
        expect(isolated(text), hex(text)).toBe(`${FSI}${text}${PDI}`);
        const siblings = `${outer}${ALEF}${PDI}x${inner}y${PDI}`;
        expect(isolated(siblings), hex(siblings)).toBe(`${FSI}${siblings}${PDI}`);
      }
    }
  });

  it("treats an unmatched opener, an extra closer, a nested pair, and a separator together, each by its own rule", () => {
    for (const o of OPENERS) {
      for (const s of SEPARATORS) {
        // An extra closer before an opener: the closer goes, the opener is closed at the end.
        expect(isolated(`${PDI}${o}x${s}${ALEF}`)).toBe(`${FSI}${o}x ${ALEF}${PDI}${PDI}`);
        // An opener closed once, then a second closer: the second goes.
        expect(isolated(`${o}a${PDI}${PDI}${RLO}b${s}`)).toBe(`${FSI}${o}a${PDI}${RLO}b ${PDI}`);
        // A nested pair inside an unmatched opener, a separator inside the pair.
        expect(isolated(`${o}a${o}${ALEF}${s}${PDI}b`)).toBe(`${FSI}${o}a${o}${ALEF} ${PDI}b${PDI}${PDI}`);
        // Two unmatched openers: two closers, innermost first.
        expect(isolated(`${o}${ALEF}${o}x`)).toBe(`${FSI}${o}${ALEF}${o}x${PDI}${PDI}${PDI}`);
      }
    }
  });

  it("holds the invariant for every one, ordered pair, and ordered triple of the class, between ordinary and right-to-left letters", () => {
    let checked = 0;
    const check = (sequence: string) => {
      for (const text of [sequence, `a${sequence}${ALEF}`, `${ALEF}${sequence}b`]) {
        const out = expectContained(text);
        // Text that is already balanced and holds no separator comes back unchanged.
        if (balanced(text) && !Array.from(text).some((c) => SEPARATORS.includes(c))) {
          expect(out, hex(text)).toBe(`${FSI}${text}${PDI}`);
        }
        checked++;
      }
    };
    for (const a of CLASS) {
      check(a);
      for (const b of CLASS) {
        check(a + b);
        for (const c of CLASS) check(a + b + c);
      }
    }
    const n = CLASS.length;
    expect(checked).toBe(3 * (n + n * n + n * n * n));
  });
});
