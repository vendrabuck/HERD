import { describe, it, expect } from "vitest";
import {
  CARRIAGE_RETURN_NOTICE,
  LINE_BREAK_NOTICE,
  NO_FILLED_ENTRY_TEXT,
  ONE_LINE_FIELD_NOTICE,
  RESERVED_SECRET_NAME_PREFIXES,
  SECRET_TYPES,
  adminSecrets,
  holdsLoneSurrogate,
  holdsRefusedNameCharacter,
  isBlankEntry,
  oneLinePasteRefusal,
  pasteRefusal,
  secretCreateBody,
  secretEditProblem,
  secretFormProblem,
  secretInUseHypervisors,
  secretTypeLabel,
  secretUpdateBody,
  type SecretEditForm,
  type SecretForm,
} from "@/lib/secrets";
import type { SecretSummary } from "@/types/secret.types";
import formCases from "../fixtures/secretFormCases.json";

// Each case's `accepted` is what the secrets service answers the body, and
// services/secrets/tests/test_secret_form_parity.py sends every body to the
// running app and holds it to that, so the form below is judged against the
// service. A case marked `known_disagreement` is one the form refuses although
// the app on SQLite accepts it: PostgreSQL refuses it (`accepted` false), or the
// service accepts it and the form refuses it by decision (`accepted` true, a
// value of only blank entries); a case marked
// `page_cannot_send` is one the service accepts but the page's fields cannot
// hold as typed, so the form refuses it rather than send it changed. The form
// is never laxer than the service, and stricter only in the marked cases.
type CreateCase = {
  case: string;
  form: SecretForm;
  body: Record<string, unknown>;
  accepted: boolean;
  known_disagreement?: string;
  page_cannot_send?: string;
};
type EditCase = Omit<CreateCase, "form"> & { form: SecretEditForm };
const CREATE_CASES = formCases.cases as CreateCase[];
const EDIT_CASES = formCases.edit_cases as EditCase[];
const CURRENT = formCases.edit_current as Pick<SecretSummary, "type" | "description">;

describe("the create and edit forms mirror the service (OPS-SECRET-26)", () => {
  it("offers exactly the service's types and reserved prefixes", () => {
    expect(SECRET_TYPES.map((t) => t.value)).toEqual(formCases.types);
    expect([...RESERVED_SECRET_NAME_PREFIXES]).toEqual(formCases.reserved_prefixes);
  });

  it("covers both outcomes, so a check too strict or too lax fails a case", () => {
    expect(new Set(CREATE_CASES.map((c) => c.accepted))).toEqual(new Set([true, false]));
    expect(new Set(EDIT_CASES.map((c) => c.accepted))).toEqual(new Set([true, false]));
  });

  it.each(CREATE_CASES.map((c) => [c.case, c] as const))(
    "create, %s: refused by the form exactly when the service refuses it, the page cannot send it, or it is a known disagreement",
    (_name, c) => {
      expect(secretFormProblem(c.form) === null).toBe(c.accepted && !c.page_cannot_send && !c.known_disagreement);
    },
  );

  it.each(CREATE_CASES.map((c) => [c.case, c] as const))("create, %s: sends the body the service judged", (_name, c) => {
    expect(secretCreateBody(c.form)).toEqual(c.body);
    // As JSON text too, in the order the body holds its keys: every entry, a key
    // named __proto__ included, is an own key of the built body. The HTTP client
    // sends a body as this text (src/api/sendAsBuilt.ts; src/test/api/sendAsBuilt.test.tsx
    // and the Secrets page tests read what the server receives).
    expect(JSON.stringify(secretCreateBody(c.form))).toBe(JSON.stringify(c.body));
  });

  it.each(EDIT_CASES.map((c) => [c.case, c] as const))(
    "edit, %s: refused by the form exactly when the service refuses it, the page cannot send it, or it is a known disagreement",
    (_name, c) => {
      expect(secretEditProblem(c.form, CURRENT) === null).toBe(c.accepted && !c.page_cannot_send && !c.known_disagreement);
    },
  );

  it.each(EDIT_CASES.map((c) => [c.case, c] as const))("edit, %s: sends the body the service judged", (_name, c) => {
    expect(JSON.stringify(secretUpdateBody(c.form, CURRENT))).toBe(JSON.stringify(c.body));
  });

  it("the only cases the form refuses although the app on SQLite accepts them are a NUL in the description and a value of only blank entries", () => {
    const marked = [...CREATE_CASES, ...EDIT_CASES].filter((c) => c.known_disagreement);
    expect(marked.map((c) => [c.case, c.accepted])).toEqual([
      ["a description holding NUL", false],
      ["an entry with an empty key and an empty value", true],
      ["a description holding NUL", false],
      ["a replaced value with an empty key and value", true],
    ]);
    // The blank-value disagreement is refused with its own message, which points to the API.
    for (const c of marked.filter((m) => m.accepted)) {
      const problem = "name" in c.form ? secretFormProblem(c.form as SecretForm) : secretEditProblem(c.form, CURRENT);
      expect(problem).toBe(NO_FILLED_ENTRY_TEXT);
      expect(c.form.entries.every(isBlankEntry)).toBe(true);
    }
  });

  it("a blank entry is never sent or judged, whatever its place, and only a value of nothing but blank entries is refused", () => {
    const form = (entries: SecretForm["entries"]): SecretForm => ({ name: "x", type: "generic", description: "", entries });
    const blank = { key: "", value: "" };
    // Trailing, leading, between, and more than one: each left out of the body.
    for (const entries of [
      [{ key: "user", value: "root" }, blank],
      [blank, { key: "user", value: "root" }],
      [{ key: "user", value: "root" }, blank, { key: "pass", value: "pw" }],
      [blank, blank, { key: "user", value: "root" }, blank],
    ]) {
      expect(secretFormProblem(form(entries))).toBe(null);
      expect(JSON.stringify(secretCreateBody(form(entries)).data)).toBe(
        JSON.stringify(Object.fromEntries(entries.filter((e) => e !== blank).map((e) => [e.key, e.value]))),
      );
      const edit: SecretEditForm = { type: "generic", description: "", replaceValue: true, entries };
      expect(secretEditProblem(edit, CURRENT)).toBe(null);
      expect(Object.keys(secretUpdateBody(edit, CURRENT).data ?? {})).not.toContain("");
    }
    // An entry with only a key, or only a value, is filled: it is sent, an empty key included.
    expect(secretCreateBody(form([{ key: "user", value: "" }, blank])).data).toEqual({ user: "" });
    expect(secretCreateBody(form([blank, { key: "", value: "v" }])).data).toEqual({ "": "v" });
    // Two blank entries never count as two entries with the same key; two filled ones with an empty key do.
    expect(secretFormProblem(form([blank, { key: "", value: "a" }, blank]))).toBe(null);
    expect(secretFormProblem(form([{ key: "", value: "a" }, blank, { key: "", value: "b" }]))).toBe(
      "Entries 1 and 3 have the same key",
    );
    // Only blank entries, however many, on create and on a replacement: refused.
    for (const entries of [[blank], [blank, blank], [blank, blank, blank]]) {
      expect(secretFormProblem(form(entries))).toBe(NO_FILLED_ENTRY_TEXT);
      expect(secretEditProblem({ type: "generic", description: "", replaceValue: true, entries }, CURRENT)).toBe(
        NO_FILLED_ENTRY_TEXT,
      );
    }
    // Turned off, the entries are not sent, so blank ones are not judged either.
    expect(secretEditProblem({ type: "generic", description: "", replaceValue: false, entries: [blank] }, CURRENT)).toBe(null);
  });

  it("the only cases the page cannot send, though the service accepts them, are line breaks in a one-line field and a carriage return in a value", () => {
    const cannot = [...CREATE_CASES, ...EDIT_CASES].filter((c) => c.page_cannot_send);
    expect(cannot.map((c) => [c.case, c.accepted])).toEqual([
      ["a description holding a line feed", true],
      ["a multi-line value with CRLF line endings", true],
      ["a key holding spaces and a line feed", true],
      ["a new description holding a line feed", true],
      ["a replaced value with CRLF line endings", true],
    ]);
    // Each is refused with a message that names the field, sends nothing, and points to the API.
    for (const c of cannot) {
      const problem = "name" in c.form ? secretFormProblem(c.form as SecretForm) : secretEditProblem(c.form, CURRENT);
      expect(problem).toMatch(/cannot be entered on this page; (store|set) it through the API$/);
    }
  });

  it("the body builder keeps a multi-line value byte for byte: every line feed, carriage return, and trailing space", () => {
    const value = "-----BEGIN CERTIFICATE-----\r\nMIIB\r\n-----END CERTIFICATE-----\r\n  ";
    const body = secretCreateBody({ name: "c", type: "generic", description: "", entries: [{ key: "k", value }] });
    expect(JSON.parse(JSON.stringify(body)).data.k).toBe(value);
  });

  it("two entries with the same key are refused, naming the entries and never the key or a value", () => {
    const form: SecretForm = {
      name: "x",
      type: "generic",
      description: "",
      entries: [
        { key: "pw-key", value: "first-value" },
        { key: "other", value: "v" },
        { key: "pw-key", value: "second-value" },
      ],
    };
    expect(secretFormProblem(form)).toBe("Entries 1 and 3 have the same key");
    expect(secretEditProblem({ type: "generic", description: "", replaceValue: true, entries: form.entries }, CURRENT)).toBe(
      "Entries 1 and 3 have the same key",
    );
    // Turned off, the entries are not sent, so they are not judged.
    expect(secretEditProblem({ type: "generic", description: "", replaceValue: false, entries: form.entries }, CURRENT)).toBe(
      null,
    );
  });

  it("an untouched field is neither sent nor judged, a type the page does not know included", () => {
    const stored = { type: "some_old_type", description: "x".repeat(1100) };
    const untouched: SecretEditForm = {
      type: stored.type,
      description: stored.description,
      replaceValue: false,
      entries: [{ key: "", value: "" }],
    };
    expect(secretUpdateBody(untouched, stored)).toEqual({});
    expect(secretEditProblem(untouched, stored)).toBe(null);
  });

  it("each changed field alone is the only field in the body", () => {
    const stored = { type: "some_old_type", description: "old" };
    const untouched: SecretEditForm = { type: stored.type, description: "old", replaceValue: false, entries: [] };
    expect(secretUpdateBody({ ...untouched, type: "token" }, stored)).toEqual({ type: "token" });
    expect(secretUpdateBody({ ...untouched, description: "new" }, stored)).toEqual({ description: "new" });
    expect(secretUpdateBody({ ...untouched, description: "" }, stored)).toEqual({ description: "" });
    const entries = [{ key: "password", value: "v" }];
    expect(secretUpdateBody({ ...untouched, replaceValue: true, entries }, stored)).toEqual({ data: { password: "v" } });
    // A type the service does not accept is never sent, and refused when it is not the stored one.
    expect(secretUpdateBody({ ...untouched, type: "other_old_type" }, stored)).toEqual({});
    expect(secretEditProblem({ ...untouched, type: "other_old_type" }, stored)).toBe("Pick one of the listed types");
    // Changed to a description the service refuses: judged, since it would be sent.
    expect(secretEditProblem({ ...untouched, description: "x".repeat(1025) }, stored)).toBe(
      "Description is at most 1024 characters",
    );
  });

  it("keys that differ only in case or in spaces are different keys", () => {
    const entries = [
      { key: "Password", value: "a" },
      { key: "password", value: "b" },
      { key: "password ", value: "c" },
    ];
    expect(secretFormProblem({ name: "x", type: "generic", description: "", entries })).toBe(null);
  });

  it("no refusal ever carries a typed name, key, value, or description", () => {
    const typed = "TYPED-\ud835-TEXT";
    const forms: SecretForm[] = [
      { name: typed, type: "generic", description: "", entries: [{ key: "k", value: "v" }] },
      { name: "x", type: "generic", description: typed, entries: [{ key: "k", value: "v" }] },
      { name: "x", type: "generic", description: "", entries: [{ key: typed, value: "v" }] },
      { name: "x", type: "generic", description: "", entries: [{ key: "k", value: typed }] },
    ];
    for (const form of forms) {
      const problem = secretFormProblem(form);
      expect(problem).not.toBe(null);
      expect(problem).not.toContain("TYPED");
    }
  });
});

describe("the character rules", () => {
  it("finds a lone surrogate anywhere and accepts every well-formed pair", () => {
    expect(holdsLoneSurrogate("")).toBe(false);
    expect(holdsLoneSurrogate("\u{1D400}")).toBe(false);
    expect(holdsLoneSurrogate("a\u{10FFFF}b")).toBe(false);
    expect(holdsLoneSurrogate("\ud800")).toBe(true);
    expect(holdsLoneSurrogate("\udbff")).toBe(true);
    expect(holdsLoneSurrogate("\udc00")).toBe(true);
    expect(holdsLoneSurrogate("\udfff")).toBe(true);
    expect(holdsLoneSurrogate("a\ud835")).toBe(true);
    expect(holdsLoneSurrogate("\udc00\ud835")).toBe(true);
    expect(holdsLoneSurrogate("\ud835\u{1D400}")).toBe(true);
    expect(holdsLoneSurrogate("\u{1D400}\udc00")).toBe(true);
  });

  it("refuses in a name exactly Cc and the two separators, at the edges of each run", () => {
    const refused = [0x00, 0x1f, 0x7f, 0x80, 0x9f, 0x2028, 0x2029];
    const allowed = [0x20, 0x7e, 0xa0, 0x2027, 0x202a, 0x200b, 0xfeff, 0x1d400];
    for (const point of refused) expect(holdsRefusedNameCharacter(`a${String.fromCodePoint(point)}`)).toBe(true);
    for (const point of allowed) expect(holdsRefusedNameCharacter(`a${String.fromCodePoint(point)}`)).toBe(false);
  });
});

describe("the paste guard (OPS-SECRET-26)", () => {
  it.each([
    ["a line feed into a one-line field", "a\nb", false, LINE_BREAK_NOTICE],
    ["a carriage return into a one-line field", "a\rb", false, LINE_BREAK_NOTICE],
    ["a trailing line feed into a one-line field", "secret\n", false, LINE_BREAK_NOTICE],
    ["plain text into a one-line field", "  a b\t ", false, null],
    ["a line feed into the name, the description, or a key", "a\nb", "one-line", ONE_LINE_FIELD_NOTICE],
    ["a carriage return into the name, the description, or a key", "a\rb", "one-line", ONE_LINE_FIELD_NOTICE],
    ["a trailing CRLF into the name, the description, or a key", "user\r\n", "one-line", ONE_LINE_FIELD_NOTICE],
    ["spaces and a tab into the name, the description, or a key", " a\tb ", "one-line", null],
    ["a line feed into a multi-line field", "a\nb\n", true, null],
    ["a CRLF into a multi-line field", "a\r\nb", true, CARRIAGE_RETURN_NOTICE],
    ["a lone carriage return into a multi-line field", "a\rb", true, CARRIAGE_RETURN_NOTICE],
  ])("%s", (_name, text, field, notice) => {
    expect(typeof field === "boolean" ? pasteRefusal(text, field) : oneLinePasteRefusal(text)).toBe(notice);
  });
});

describe("the page's reading of the routes", () => {
  const row = (overrides: Partial<SecretSummary>): SecretSummary => ({
    id: "s",
    name: "n",
    type: "generic",
    description: null,
    managed_by: null,
    key_version: 1,
    created_by: null,
    updated_by: null,
    created_at: "2030-01-01T00:00:00Z",
    updated_at: "2030-01-01T00:00:00Z",
    ...overrides,
  });

  it("lists every secret no service manages, in the route's order", () => {
    const rows = [
      row({ id: "a" }),
      row({ id: "m", managed_by: "integration" }),
      row({ id: "b" }),
      row({ id: "u", managed_by: "another-service" }),
    ];
    expect(adminSecrets(rows).map((r) => r.id)).toEqual(["a", "b"]);
  });

  it("labels the five types and shows any other type as the server answered it", () => {
    expect(SECRET_TYPES.map((t) => secretTypeLabel(t.value))).toEqual([
      "API key",
      "SSH key",
      "Password",
      "Token",
      "Generic",
    ]);
    expect(secretTypeLabel("legacy")).toBe("legacy");
  });

  const failure = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

  it("reads the hypervisors of an in-use refusal, and nothing else as one", () => {
    const inUse = { error: "secret_in_use", hypervisor_ids: ["h1", "h2"], hypervisor_names: ["pve-01", "pve-02"] };
    expect(secretInUseHypervisors(failure(409, inUse))).toEqual(["pve-01", "pve-02"]);
    expect(secretInUseHypervisors(failure(503, inUse))).toBe(null);
    expect(secretInUseHypervisors(failure(409, "A secret with this name already exists"))).toBe(null);
    expect(secretInUseHypervisors(failure(409, { ...inUse, error: "other" }))).toBe(null);
    expect(secretInUseHypervisors(failure(409, { ...inUse, hypervisor_names: [1] }))).toBe(null);
    expect(secretInUseHypervisors(failure(409, { error: "secret_in_use" }))).toBe(null);
    expect(secretInUseHypervisors(failure(409, [inUse]))).toBe(null);
    expect(secretInUseHypervisors(new Error("network"))).toBe(null);
  });
});
