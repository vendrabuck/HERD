import { responseDetail, responseStatus } from "@/lib/errors";
import { codePointLength } from "@/lib/webhooks";
import type { SecretCreate, SecretSummary, SecretType, SecretUpdate } from "@/types/secret.types";

/**
 * The Secrets page's rules (OPS-SECRET-26), the client side of the secrets
 * service's own: `SecretCreate`, `SecretUpdate`, `name_problem`, and
 * `RESERVED_NAME_PREFIXES` in `services/secrets/app/schemas/secret.py` and
 * `services/secrets/app/services/managed.py`, plus the shared body check that
 * refuses a lone surrogate anywhere in a body (OPS-VALID-6). The form refuses
 * exactly what the server refuses, never more, with three recorded kinds of
 * exception: a NUL in the description, which the schema accepts and
 * PostgreSQL refuses; text the page's fields cannot hold as typed (a line
 * break in a key or a description, which a one-line field drops, and a
 * carriage return in a value, which a text field turns into a line feed),
 * which the service accepts and the page leaves to the API rather than send
 * changed; and, by decision, a value of only blank entries (each with an empty
 * key and an empty value), which the service accepts and stores as one entry
 * keyed "" and valued "": the form starts with a blank entry, so Save with
 * nothing typed would otherwise replace a stored credential with it. The API
 * accepts such a value for a caller who means it. A blank entry beside a
 * filled one is never sent (`sentEntries`).
 * Lengths count code points (Python `len`), not UTF-16 units. Nothing is
 * trimmed, case-folded, or normalized: a credential's bytes are the admin's.
 * `frontend/src/test/fixtures/secretFormCases.json` holds the cases both sides
 * are held to.
 *
 * No message here ever carries a typed value or a typed key: a refusal names
 * the field and the entry's number only, since it is shown in a toast.
 */

/** The five types `SecretType` allows, in the schema's order, with the label the page shows. */
export const SECRET_TYPES: readonly { value: SecretType; label: string }[] = [
  { value: "api_key", label: "API key" },
  { value: "ssh_key", label: "SSH key" },
  { value: "password", label: "Password" },
  { value: "token", label: "Token" },
  { value: "generic", label: "Generic" },
];

/** `SecretCreate.type`'s default. */
export const DEFAULT_SECRET_TYPE: SecretType = "generic";

/** `name`'s `max_length` (`NAME_MAX_LENGTH`, the width of the column). */
export const SECRET_NAME_MAX = 255;
/** `description`'s `max_length`. */
export const SECRET_DESCRIPTION_MAX = 1024;

/**
 * `RESERVED_NAME_PREFIXES`: a name that starts with one, exactly and case
 * sensitively, belongs to a secret a service manages, and the admin create
 * refuses it (OPS-SECRET-20).
 */
export const RESERVED_SECRET_NAME_PREFIXES: readonly string[] = ["webhook-signing-key-"];

/** One entry of a secret's `data`: a key and its value, both as typed. */
export interface SecretEntry {
  key: string;
  value: string;
}

/** The create form as typed: the description is "" for none. */
export interface SecretForm {
  name: string;
  type: SecretType;
  description: string;
  entries: SecretEntry[];
}

/**
 * The edit form as typed: the type and description always, and the entries
 * only when `replaceValue` is on; with it off the stored value is kept. The
 * type starts as the secret's own, which may be one the page does not know
 * (a type stored before the five), so it is a string.
 */
export interface SecretEditForm {
  type: string;
  description: string;
  replaceValue: boolean;
  entries: SecretEntry[];
}

/** Whether `type` is one of the five types the service accepts. */
export function isSecretType(type: string): type is SecretType {
  return SECRET_TYPES.some((t) => t.value === type);
}

/** The label of a type the page knows, else the type as the server answered it. */
export function secretTypeLabel(type: string): string {
  return SECRET_TYPES.find((t) => t.value === type)?.label ?? type;
}

/**
 * Whether `text` holds a lone surrogate: a UTF-16 high surrogate not followed
 * by a low one, or a low one not preceded by a high one. The shared body
 * check refuses such a string in any field of any body (OPS-VALID-6).
 */
export function holdsLoneSurrogate(text: string): boolean {
  for (let i = 0; i < text.length; i++) {
    const unit = text.charCodeAt(i);
    if (unit >= 0xd800 && unit <= 0xdbff) {
      const next = i + 1 < text.length ? text.charCodeAt(i + 1) : 0;
      if (next >= 0xdc00 && next <= 0xdfff) {
        i++;
        continue;
      }
      return true;
    }
    if (unit >= 0xdc00 && unit <= 0xdfff) return true;
  }
  return false;
}

/**
 * Whether `name` holds a character `name_problem` refuses: Unicode category
 * Cc (U+0000 to U+001F, U+007F to U+009F) or the line and paragraph
 * separators U+2028 and U+2029. Format characters (Cf) and every other
 * character are allowed, as on the server.
 */
export function holdsRefusedNameCharacter(name: string): boolean {
  for (const character of name) {
    const point = character.codePointAt(0) ?? 0;
    if (point <= 0x1f || (point >= 0x7f && point <= 0x9f) || point === 0x2028 || point === 0x2029) {
      return true;
    }
  }
  return false;
}

/**
 * Whether an entry is blank: its key and its value are both empty, as a new
 * entry starts. A blank entry is never sent (`sentEntries`).
 */
export function isBlankEntry(entry: SecretEntry): boolean {
  return entry.key === "" && entry.value === "";
}

/** The refusal of a value whose every entry is blank (the form's one decided exception, OPS-SECRET-26). */
export const NO_FILLED_ENTRY_TEXT =
  "A value needs at least one entry with a key or a value; an entry with both empty can be stored through the API";

/**
 * The first reason the entries cannot be sent, or null. At least one entry
 * (`data`'s `min_length=1`), and at least one that is not blank: a value of
 * only blank entries is refused although the server accepts it (see the
 * module's note). Then, for each entry that is not blank (a blank one is not
 * sent, so it is not judged): no lone surrogate in a key or a value (the
 * shared body check); no two entries with the same key, since an object holds
 * a key once and the later entry would silently replace the earlier. And what
 * the page's fields cannot hold as typed, which the server accepts: a line
 * break in a key (a one-line field) or a carriage return in a value (a text
 * field turns it into a line feed). An empty key with a value, and a key with
 * an empty value, are accepted, as the server accepts them, and so is every
 * other character: a NUL, a control character, a line feed in a value,
 * leading or trailing spaces. Entries are numbered as the form shows them,
 * blank ones counted.
 */
export function secretEntriesProblem(entries: readonly SecretEntry[]): string | null {
  if (entries.length === 0) return "Add at least one entry";
  if (entries.every(isBlankEntry)) return NO_FILLED_ENTRY_TEXT;
  const firstWithKey = new Map<string, number>();
  for (const [index, entry] of entries.entries()) {
    if (isBlankEntry(entry)) continue;
    const number = index + 1;
    if (holdsLoneSurrogate(entry.key)) return `Entry ${number}: the key holds a character that cannot be stored`;
    if (holdsLoneSurrogate(entry.value)) return `Entry ${number}: the value holds a character that cannot be stored`;
    if (holdsLineBreak(entry.key)) {
      return `Entry ${number}: a key with a line break cannot be entered on this page; store it through the API`;
    }
    if (entry.value.includes("\r")) {
      return `Entry ${number}: a value with a carriage return cannot be entered on this page; store it through the API`;
    }
    const earlier = firstWithKey.get(entry.key);
    if (earlier !== undefined) return `Entries ${earlier} and ${number} have the same key`;
    firstWithKey.set(entry.key, number);
  }
  return null;
}

/**
 * The first reason the description cannot be sent, or null: over 1024 code
 * points, a lone surrogate, a NUL, or a line break. The service refuses a NUL
 * with a 422 (`text_holds_nul`, since PostgreSQL stores none in a text column),
 * so the form refuses it first; the schema accepts a line break, but the
 * one-line field cannot hold one, so the page leaves such a description to the
 * API.
 */
export function secretDescriptionProblem(description: string): string | null {
  if (codePointLength(description) > SECRET_DESCRIPTION_MAX) {
    return `Description is at most ${SECRET_DESCRIPTION_MAX} characters`;
  }
  if (holdsLoneSurrogate(description)) return "Description holds a character that cannot be stored";
  if (description.includes("\u0000")) return "Description must not contain a NUL character";
  if (holdsLineBreak(description)) {
    return "A description with a line break cannot be entered on this page; set it through the API";
  }
  return null;
}

/**
 * The first reason the server would refuse the create form, or null when it
 * would accept it. The name: 1 to 255 code points, no lone surrogate, no
 * character `name_problem` refuses, and no reserved prefix (case-sensitive,
 * as `str.startswith` is). Then the description and the entries. A name of
 * spaces, one with leading or trailing spaces, and one holding a format
 * character are sent as typed.
 */
export function secretFormProblem(form: SecretForm): string | null {
  if (form.name === "") return "Name is required";
  if (codePointLength(form.name) > SECRET_NAME_MAX) return `Name is at most ${SECRET_NAME_MAX} characters`;
  if (holdsLoneSurrogate(form.name)) return "Name holds a character that cannot be stored";
  if (holdsRefusedNameCharacter(form.name)) return "Name must not contain a control character or a line break";
  if (RESERVED_SECRET_NAME_PREFIXES.some((prefix) => form.name.startsWith(prefix))) {
    return "Name starts with a prefix reserved for secrets a service manages";
  }
  return secretDescriptionProblem(form.description) ?? secretEntriesProblem(form.entries);
}

/**
 * The first reason the server would refuse the edit form's body, or null. A
 * field is judged only when it is sent, which is when the admin changed it
 * (`secretUpdateBody`): an untouched type or description is never refused.
 */
export function secretEditProblem(
  form: SecretEditForm,
  current: Pick<SecretSummary, "type" | "description">,
): string | null {
  if (form.type !== current.type && !isSecretType(form.type)) return "Pick one of the listed types";
  if (form.description !== (current.description ?? "")) {
    const problem = secretDescriptionProblem(form.description);
    if (problem) return problem;
  }
  return form.replaceValue ? secretEntriesProblem(form.entries) : null;
}

/**
 * The entries the page sends, in the form's order: every entry that is not
 * blank, so an entry the admin added and left empty is never stored. A form of
 * only blank entries is refused (`secretEntriesProblem`) and never sent; for
 * it the entries are returned as they are, so the body built for it is the
 * one the API would take (`secretFormCases.json` judges that body).
 */
export function sentEntries<E extends SecretEntry>(entries: readonly E[]): readonly E[] {
  const filled = entries.filter((entry) => !isBlankEntry(entry));
  return filled.length > 0 ? filled : entries;
}

/**
 * Every entry `sentEntries` keeps, as an own property, defined rather than
 * assigned, so a key named `__proto__` is a key like any other instead of
 * setting the object's prototype (an assignment would drop it from the body
 * without a word).
 */
function entriesData(entries: readonly SecretEntry[]): Record<string, string> {
  const data: Record<string, string> = {};
  for (const entry of sentEntries(entries)) {
    Object.defineProperty(data, entry.key, { value: entry.value, enumerable: true, writable: true, configurable: true });
  }
  return data;
}

/**
 * The body the create form sends: the name, the type, and every key and value
 * exactly as typed (a blank entry left out, `sentEntries`), and no `description` key when the field is empty (the
 * server stores null).
 */
export function secretCreateBody(form: SecretForm): SecretCreate {
  const body: SecretCreate = { name: form.name, type: form.type, data: entriesData(form.entries) };
  if (form.description !== "") body.description = form.description;
  return body;
}

/**
 * The body the edit form sends: the type and the description only when they
 * differ from the secret's current ones (the route keeps a field it is not
 * given, and cannot set the description back to null, so an untouched empty
 * description is left out rather than stored as ""), and `data` only when
 * the value is replaced, so without it the stored ciphertext is untouched
 * (OPS-SECRET-11). A type the page does not know is sent only if the admin
 * picked another one, so it is never replaced by a default. With nothing
 * changed the body is empty; the page then sends no request (`EditSecretFlow`),
 * since the route would still set `updated_by` and `updated_at`.
 */
export function secretUpdateBody(
  form: SecretEditForm,
  current: Pick<SecretSummary, "type" | "description">,
): SecretUpdate {
  const body: SecretUpdate = {};
  if (form.type !== current.type && isSecretType(form.type)) body.type = form.type;
  if (form.description !== (current.description ?? "")) body.description = form.description;
  if (form.replaceValue) body.data = entriesData(form.entries);
  return body;
}

/** The secrets the page lists: every one no service manages (OPS-SECRET-25). */
export function adminSecrets(secrets: readonly SecretSummary[]): SecretSummary[] {
  return secrets.filter((s) => !s.managed_by);
}

/** Whether a string holds a carriage return or a line feed. */
export function holdsLineBreak(text: string): boolean {
  return text.includes("\n") || text.includes("\r");
}

/**
 * The hypervisors named by a delete refused because the secret is in use
 * (OPS-SECRET-13: 409 `{"error": "secret_in_use", "hypervisor_ids",
 * "hypervisor_names"}`), or null for any other failure. A structured narrower
 * of the answer's `detail`: anything but that exact shape is null.
 */
export function secretInUseHypervisors(err: unknown): string[] | null {
  if (responseStatus(err) !== 409) return null;
  const detail = responseDetail(err);
  if (!detail || typeof detail !== "object" || Array.isArray(detail)) return null;
  const { error, hypervisor_names: names } = detail as { error?: unknown; hypervisor_names?: unknown };
  if (error !== "secret_in_use" || !Array.isArray(names) || !names.every((n) => typeof n === "string")) {
    return null;
  }
  return names as string[];
}

/** One entry as the form holds it: the key, the value, and whether the value field is multi-line. */
export interface SecretEntryDraft extends SecretEntry {
  multiline: boolean;
  /** Why the last paste or drop into the value was refused, or null. */
  notice: string | null;
  /** Why the last paste or drop into the key was refused, or null. */
  keyNotice: string | null;
}

export function emptyEntry(): SecretEntryDraft {
  return { key: "", value: "", multiline: false, notice: null, keyNotice: null };
}

/** The notice for a line break pasted into a one-line value, which would drop it. */
export const LINE_BREAK_NOTICE =
  "The pasted text has a line break, which a one-line field drops. Turn on Multi-line value and paste it again.";

/** The notice for a carriage return pasted into a multi-line value, which would turn it into a line feed. */
export const CARRIAGE_RETURN_NOTICE =
  "The pasted text has a carriage return (Windows line endings), which a browser text field turns into a line feed. Convert it to LF line endings and paste it again, or store it through the API.";

/** The notice for a line break pasted into a one-line name, description, or key field, which would drop it. */
export const ONE_LINE_FIELD_NOTICE =
  "The pasted text has a line break, which this one-line field would drop, so it was not pasted. Paste it without the line break.";

/**
 * Why a paste or a drop of `text` into the name, the description, or an
 * entry's key must be refused, or null: each is a one-line field, which
 * drops every line feed and carriage return.
 */
export function oneLinePasteRefusal(text: string): string | null {
  return holdsLineBreak(text) ? ONE_LINE_FIELD_NOTICE : null;
}

/**
 * Why a paste or a drop of `text` into a value field must be refused, or
 * null: a browser changes some characters on the way into a field, and a
 * credential must arrive as it was. A one-line (password) field drops every
 * line feed and carriage return; a textarea turns each carriage return, alone
 * or before a line feed, into a line feed.
 */
export function pasteRefusal(text: string, multiline: boolean): string | null {
  if (multiline) return text.includes("\r") ? CARRIAGE_RETURN_NOTICE : null;
  return holdsLineBreak(text) ? LINE_BREAK_NOTICE : null;
}
