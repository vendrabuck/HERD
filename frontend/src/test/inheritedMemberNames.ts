/**
 * Every name a plain object inherits from `Object.prototype` (issue #1772),
 * read from the running engine rather than typed out, so a test that loops
 * over it covers the whole class: `constructor`, `toString`, `valueOf`,
 * `hasOwnProperty`, `__proto__`, and the rest. Each one fits the inventory
 * template field key character set (letters, digits, underscores), so a
 * template can carry any of them as a field key.
 */
export const INHERITED_MEMBER_NAMES: readonly string[] = Object.getOwnPropertyNames(Object.prototype);

/**
 * A plain object holding `valueFor(name)` as an OWN entry under each name,
 * built with `JSON.parse` the way a response body is read, since assigning
 * `__proto__` would set the prototype instead of adding an entry.
 */
export function ownEntries<T>(names: readonly string[], valueFor: (name: string) => T): Record<string, T> {
  return JSON.parse(
    `{${names.map((name) => `${JSON.stringify(name)}:${JSON.stringify(valueFor(name))}`).join(",")}}`,
  ) as Record<string, T>;
}
