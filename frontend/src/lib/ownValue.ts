/**
 * The value a plain object holds under `key` as its OWN entry, or `undefined`
 * when it holds none (issue #1772).
 *
 * A bracket read (`record[key]`) also answers from the object's prototype, so
 * a key the data does not hold but that names a member every object inherits
 * (`constructor`, `toString`, `valueOf`, `hasOwnProperty`, `__proto__`, and the
 * rest of `Object.prototype`) reads as that member: a function, or for
 * `__proto__` the prototype itself, and skips a `??` fallback. Wherever the key
 * was chosen by a user (a template field key, a topology template role, an
 * admin-configured category) or arrives in canvas data, a stored row, or a
 * server response (a layer, a status, a reason), read it through this helper
 * so a missing value is missing whatever the key is named
 * (docs/specs/CONVENTIONS.md, Frontend).
 *
 * The check is `Object.prototype.hasOwnProperty.call`, never the object's own
 * `hasOwnProperty`, which the data may itself hold as an entry. A key the
 * object does hold is answered as stored, whatever its name.
 *
 * Writes need no helper: a computed key in an object literal
 * (`{ ...record, [key]: value }`) defines an own entry, `__proto__` included,
 * and a spread copies own entries only. Assignment (`record[key] = value`) is
 * the form to avoid, since assigning `__proto__` sets the prototype instead.
 */
export function ownValue<T>(record: Readonly<Record<string, T>>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(record, key) ? record[key] : undefined;
}
