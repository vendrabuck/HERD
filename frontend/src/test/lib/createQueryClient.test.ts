// Issue #1778: the query cache keeps data the server returned under a key a
// user chose exactly as returned, after any number of refetches, whatever the
// key is named. The client's structural sharing (`shareUnchangedOwnEntries`)
// is the library's `replaceEqualDeep` except where an entry is written and
// where the previous data is read, so this file pins three things:
// - on ordinary data the two agree, result for result and identity for
//   identity (a seeded sweep plus named cases), so an unchanged subtree still
//   keeps its identity across a refetch;
// - on keys named like inherited members the library loses data and this
//   function keeps it;
// - every QueryClient under src is made by `createQueryClient`, which always
//   installs it (a source scan), and the real client keeps such an entry
//   through a refetch and a `setQueryData`.
import { describe, expect, it } from "vitest";
import { MutationCache, QueryCache, QueryClient, replaceEqualDeep } from "@tanstack/react-query";
import { createQueryClient, shareUnchangedOwnEntries } from "@/lib/createQueryClient";
import { queryClient as appQueryClient } from "@/queryClient";
import { INHERITED_MEMBER_NAMES, ownEntries } from "../inheritedMemberNames";

const hasOwn = (o: object, key: PropertyKey) => Object.prototype.hasOwnProperty.call(o, key);
const own = (o: unknown, key: PropertyKey): unknown =>
  o !== null && typeof o === "object" && hasOwn(o, key) ? (o as Record<PropertyKey, unknown>)[key] : undefined;

/** The flags of an own entry: what an assigned entry and a defined one could differ in. */
function flags(o: object, key: PropertyKey) {
  const d = Object.getOwnPropertyDescriptor(o, key);
  return d && { writable: d.writable, enumerable: d.enumerable, configurable: d.configurable, accessor: "get" in d || "set" in d };
}

/**
 * Whether two results of sharing `prev` into `next` are the same: equal
 * values, the same own keys in the same order with the same property flags
 * (writable, enumerable, configurable, data or accessor), the same
 * prototypes, and at every position the same answer to "is this `prev`'s
 * node, `next`'s node, or a new one".
 */
function sameSharing(x: unknown, y: unknown, prev: unknown, next: unknown): boolean {
  if (x === prev || y === prev) return x === y;
  if (x === next || y === next) return x === y;
  if (x === null || y === null || typeof x !== "object" || typeof y !== "object") return Object.is(x, y);
  if (Array.isArray(x) !== Array.isArray(y)) return false;
  if (Object.getPrototypeOf(x) !== Object.getPrototypeOf(y)) return false;
  const xKeys = Reflect.ownKeys(x);
  const yKeys = Reflect.ownKeys(y);
  if (xKeys.length !== yKeys.length || xKeys.some((k, i) => k !== yKeys[i])) return false;
  if (xKeys.some((k) => JSON.stringify(flags(x, k)) !== JSON.stringify(flags(y, k)))) return false;
  if (Array.isArray(x) && (x as unknown[]).length !== (y as unknown[]).length) return false;
  return xKeys.every((k) =>
    k === "length" && Array.isArray(x)
      ? true
      : sameSharing(own(x, k), own(y, k), own(prev, k), own(next, k)),
  );
}

// A small seeded generator, so the sweep is the same on every run.
function mulberry32(seed: number) {
  let a = seed;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

class Instance {
  constructor(public value: number) {}
}

const ORDINARY_KEYS = ["a", "b", "c", "hostname", "mgmt_ip", "0", "1", "x y", ""];

function generator(seed: number) {
  const random = mulberry32(seed);
  const pick = <T>(items: readonly T[]): T => items[Math.floor(random() * items.length)];

  function value(depth: number): unknown {
    const roll = random();
    if (depth >= 4 || roll < 0.35) {
      return pick<unknown>([0, 1, -1, 2.5, "", "s", "t", true, false, null, undefined, NaN]);
    }
    if (roll < 0.6) return Array.from({ length: Math.floor(random() * 4) }, () => value(depth + 1));
    if (roll < 0.85) {
      const o: Record<string, unknown> = {};
      for (let i = Math.floor(random() * 4); i > 0; i--) o[pick(ORDINARY_KEYS)] = value(depth + 1);
      return o;
    }
    if (roll < 0.9) {
      const o = Object.create(null) as Record<string, unknown>;
      o[pick(ORDINARY_KEYS)] = value(depth + 1);
      return o;
    }
    if (roll < 0.93) {
      const holes: unknown[] = [];
      holes[2] = value(depth + 1);
      return holes;
    }
    if (roll < 0.96) return new Date(Math.floor(random() * 1000));
    if (roll < 0.98) return new Instance(Math.floor(random() * 3));
    return new Map([["k", 1]]);
  }

  function clone(v: unknown): unknown {
    if (Array.isArray(v)) {
      const out = new Array(v.length);
      v.forEach((item, i) => {
        out[i] = clone(item);
      });
      return out;
    }
    if (v !== null && typeof v === "object" && (Object.getPrototypeOf(v) === Object.prototype || Object.getPrototypeOf(v) === null)) {
      const out = Object.create(Object.getPrototypeOf(v)) as Record<string, unknown>;
      for (const k of Object.keys(v)) out[k] = clone((v as Record<string, unknown>)[k]);
      return out;
    }
    return v;
  }

  // The next response: the previous one re-read (equal, new identity), with
  // some parts kept by reference, some changed, some keys added, dropped, or
  // reordered.
  function variant(v: unknown, depth: number): unknown {
    const roll = random();
    if (roll < 0.15) return v;
    if (roll < 0.25) return value(depth);
    if (Array.isArray(v)) {
      const out = v.map((item) => variant(item, depth + 1));
      if (random() < 0.2) out.push(value(depth + 1));
      if (random() < 0.2) out.pop();
      return out;
    }
    if (v !== null && typeof v === "object" && Object.getPrototypeOf(v) === Object.prototype) {
      const keys = Object.keys(v);
      if (random() < 0.2) keys.reverse();
      const out: Record<string, unknown> = {};
      for (const k of keys) {
        if (random() < 0.1) continue;
        out[k] = variant((v as Record<string, unknown>)[k], depth + 1);
      }
      if (random() < 0.2) out[pick(ORDINARY_KEYS)] = value(depth + 1);
      return out;
    }
    return clone(v);
  }

  return { value, clone, variant };
}

/** `[<hole>, 1]`: an array the library does not treat as plain. */
function holey(): unknown[] {
  const out: unknown[] = [];
  out[1] = 1;
  return out;
}

describe("shareUnchangedOwnEntries agrees with the library on ordinary data", () => {
  const nested = { meta: { total: 2 }, items: [{ id: 1, tags: ["a"] }, { id: 2, tags: ["b"] }] };
  const named: Array<[string, unknown, unknown]> = [
    ["equal primitives", 1, 1],
    ["different primitives", 1, 2],
    ["the same reference", nested, nested],
    ["an equal copy", nested, structuredClone(nested)],
    ["one leaf changed", nested, { ...structuredClone(nested), meta: { total: 3 } }],
    ["an item added", [1, 2], [1, 2, 3]],
    ["an item removed", [1, 2, 3], [1, 2]],
    ["a key added", { a: 1 }, { a: 1, b: 2 }],
    ["a key removed", { a: 1, b: 2 }, { a: 1 }],
    ["keys reordered", { a: 1, b: 2 }, { b: 2, a: 1 }],
    ["one key swapped for another", { a: 1 }, { b: 1 }],
    ["one key swapped for one holding undefined", { a: 1 }, { b: undefined }],
    ["an array against an object", [1], { 0: 1 }],
    ["an object against null", { a: 1 }, null],
    ["undefined values", { a: undefined }, { a: undefined, b: undefined }],
    ["null-prototype objects", Object.assign(Object.create(null), { a: { b: 1 } }), Object.assign(Object.create(null), { a: { b: 1 } })],
    ["dates", { d: new Date(1) }, { d: new Date(1) }],
    ["class instances", { i: new Instance(1) }, { i: new Instance(1) }],
    // Inherits Object's constructor through an arbitrary prototype: only the
    // prototype check tells it from a plain object.
    ["objects with an arbitrary prototype", Object.assign(Object.create({}), { a: 1 }), Object.assign(Object.create({}), { a: 1 })],
    ["nested objects with an arbitrary prototype", { o: Object.assign(Object.create({}), { a: 1 }) }, { o: Object.assign(Object.create({}), { a: 1 }) }],
    ["arrays with holes", { h: holey() }, { h: holey() }],
    ["nested arrays", [[1, [2]], [3]], [[1, [2]], [4]]],
  ];

  it.each(named)("%s", (_name, prev, next) => {
    const library = replaceEqualDeep(prev, next);
    const ours = shareUnchangedOwnEntries(prev, next);
    expect(sameSharing(library, ours, prev, next)).toBe(true);
  });

  it("for 2000 generated pairs of previous and next data", () => {
    const { value, clone, variant } = generator(1778);
    const mismatches: number[] = [];
    for (let i = 0; i < 2000; i++) {
      const prev = value(0);
      const next = i % 5 === 0 ? clone(prev) : variant(prev, 0);
      if (!sameSharing(replaceEqualDeep(prev, next), shareUnchangedOwnEntries(prev, next), prev, next)) {
        mismatches.push(i);
      }
    }
    expect(mismatches).toEqual([]);
  });

  it("past the depth bound the next data is taken as is, as the library does", () => {
    const deep = (leaf: number) => {
      let v: unknown = { leaf };
      for (let i = 0; i < 520; i++) v = { v };
      return v;
    };
    const prev = deep(1);
    const next = deep(1);
    expect(sameSharing(replaceEqualDeep(prev, next), shareUnchangedOwnEntries(prev, next), prev, next)).toBe(true);
  });
});

describe("shareUnchangedOwnEntries keeps entries keyed like inherited members", () => {
  it("keeps an own __proto__ entry the library drops when a sibling changes", () => {
    const prev = JSON.parse('{"__proto__": "x", "hostname": "r1"}') as Record<string, unknown>;
    const next = JSON.parse('{"__proto__": "x", "hostname": "r2"}') as Record<string, unknown>;

    // The case this function exists for: the library's copy holds no such entry.
    expect(Object.keys(replaceEqualDeep(prev, next) as object)).toEqual(["hostname"]);

    const shared = shareUnchangedOwnEntries(prev, next) as Record<string, unknown>;
    expect(Object.keys(shared)).toEqual(["__proto__", "hostname"]);
    expect(Object.getOwnPropertyDescriptor(shared, "__proto__")).toEqual({
      value: "x",
      writable: true,
      enumerable: true,
      configurable: true,
    });
    expect(shared.hostname).toBe("r2");
    expect(Object.getPrototypeOf(shared)).toBe(Object.prototype);
  });

  it("keeps an object under __proto__ as an entry, never as the copy's prototype", () => {
    const prev = JSON.parse('{"__proto__": {"a": 1}, "n": 1}') as Record<string, unknown>;
    const next = JSON.parse('{"__proto__": {"a": 2}, "n": 1}') as Record<string, unknown>;

    const library = replaceEqualDeep(prev, next) as Record<string, unknown>;
    expect(Object.keys(library)).toEqual(["n"]);
    expect(library.a).toBe(2);

    const shared = shareUnchangedOwnEntries(prev, next) as Record<string, unknown>;
    expect(Object.keys(shared)).toEqual(["__proto__", "n"]);
    expect(Object.getOwnPropertyDescriptor(shared, "__proto__")?.value).toEqual({ a: 2 });
    expect(Object.getPrototypeOf(shared)).toBe(Object.prototype);
    expect(hasOwn(shared, "a")).toBe(false);
    expect(shared.a).toBeUndefined();
  });

  it("never answers new data with the previous object because a key it lacks read as inherited", () => {
    const prev = { z: 1 };
    const next = JSON.parse('{"__proto__": {}}') as Record<string, unknown>;

    // The library compares Object.prototype with {} and calls the whole object unchanged.
    expect(replaceEqualDeep(prev, next)).toBe(prev);

    const shared = shareUnchangedOwnEntries(prev, next) as Record<string, unknown>;
    expect(shared).not.toBe(prev);
    expect(Object.keys(shared)).toEqual(["__proto__"]);
    expect(Object.getOwnPropertyDescriptor(shared, "__proto__")?.value).toEqual({});
  });

  it.each(INHERITED_MEMBER_NAMES)("an entry keyed %s survives a refetch that changes its sibling", (name) => {
    for (const stored of ["v", { nested: "v" }, ["v"]]) {
      const prev = { ...ownEntries([name], () => stored), sibling: "r1" };
      const next = { ...ownEntries([name], () => stored), sibling: "r2" };
      const shared = shareUnchangedOwnEntries(prev, next) as Record<string, unknown>;
      expect(Object.keys(shared)).toEqual([name, "sibling"]);
      expect(Object.getOwnPropertyDescriptor(shared, name)?.value).toEqual(stored);
      // The copied entry is an ordinary data entry, as JSON.parse makes it:
      // a later write, delete, or spread treats it like any other key.
      expect(Object.getOwnPropertyDescriptor(shared, name)).toEqual({
        value: own(next, name),
        writable: true,
        enumerable: true,
        configurable: true,
      });
      expect(Object.getOwnPropertyDescriptor(shared, name)).toEqual(Object.getOwnPropertyDescriptor(next, name));
      expect(Object.getPrototypeOf(shared)).toBe(Object.prototype);
      // An unchanged object under the key keeps its identity.
      if (typeof stored === "object") expect(Object.getOwnPropertyDescriptor(shared, name)?.value).toBe(own(prev, name));
    }
  });

  it.each(INHERITED_MEMBER_NAMES)("an entry keyed %s that appears on a refetch is taken", (name) => {
    const prev = { sibling: "r1" };
    const next = { ...ownEntries([name], () => "new"), sibling: "r1" };
    const shared = shareUnchangedOwnEntries(prev, next) as Record<string, unknown>;
    expect(Object.keys(shared)).toEqual([name, "sibling"]);
    expect(Object.getOwnPropertyDescriptor(shared, name)?.value).toBe("new");
  });

  it("keeps every inherited name at once, and the identity of each unchanged part", () => {
    const fieldData = ownEntries(INHERITED_MEMBER_NAMES, (name) => ({ value: `v-${name}` }));
    const prev = { device: { name: "r1", field_data: fieldData }, ports: [{ field_data: fieldData }] };
    const next = JSON.parse(JSON.stringify({ ...prev, device: { ...prev.device, name: "r2" } })) as typeof prev;

    const shared = shareUnchangedOwnEntries(prev, next) as typeof prev;
    expect(shared).not.toBe(prev);
    expect(shared.device.name).toBe("r2");
    // The unchanged field data and port list are the previous objects themselves.
    expect(shared.device.field_data).toBe(prev.device.field_data);
    expect(shared.ports).toBe(prev.ports);
    expect(Object.keys(shared.device.field_data)).toEqual([...INHERITED_MEMBER_NAMES]);
  });

  it("defines only __proto__ because every other inherited name assigns as an own entry", () => {
    // Why the function assigns every key but `__proto__`: on a fresh `{}`,
    // assigning each other name Object.prototype holds makes an own,
    // enumerable, writable, configurable data entry. If a runtime ever adds
    // another accessor to Object.prototype, this names it.
    const notOwnEntries = INHERITED_MEMBER_NAMES.filter((name) => name !== "__proto__").filter((name) => {
      const fresh: Record<string, unknown> = {};
      fresh[name] = "v";
      const d = Object.getOwnPropertyDescriptor(fresh, name);
      return !(
        d &&
        d.value === "v" &&
        d.writable === true &&
        d.enumerable === true &&
        d.configurable === true &&
        Object.keys(fresh).length === 1 &&
        Object.getPrototypeOf(fresh) === Object.prototype
      );
    });
    expect(notOwnEntries).toEqual([]);
    // And `__proto__` is the one that does not: assigning it sets the prototype.
    const fresh: Record<string, unknown> = {};
    fresh["__proto__"] = { a: 1 };
    expect(Object.keys(fresh)).toEqual([]);
    expect(INHERITED_MEMBER_NAMES).toContain("__proto__");
  });

  it("answers equal data with the previous object itself, inherited names included", () => {
    const prev = ownEntries(INHERITED_MEMBER_NAMES, (name) => [name]);
    const next = ownEntries(INHERITED_MEMBER_NAMES, (name) => [name]);
    expect(shareUnchangedOwnEntries(prev, next)).toBe(prev);
  });
});

describe("createQueryClient", () => {
  it("installs shareUnchangedOwnEntries and keeps the caller's other options", () => {
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 5 }, mutations: { retry: 2 } },
    });
    const defaults = client.getDefaultOptions();
    expect(defaults.queries?.structuralSharing).toBe(shareUnchangedOwnEntries);
    expect(defaults.queries?.retry).toBe(false);
    expect(defaults.queries?.staleTime).toBe(5);
    expect(defaults.mutations?.retry).toBe(2);
  });

  it("installs it with no options, and over a structuralSharing the caller passed", () => {
    expect(createQueryClient().getDefaultOptions().queries?.structuralSharing).toBe(shareUnchangedOwnEntries);
    for (const structuralSharing of [true, false, (_a: unknown, b: unknown) => b]) {
      const client = createQueryClient({ defaultOptions: { queries: { structuralSharing } } });
      expect(client.getDefaultOptions().queries?.structuralSharing).toBe(shareUnchangedOwnEntries);
    }
  });

  it("passes every other option through as given, while a caller's structuralSharing still loses", async () => {
    const queryCache = new QueryCache();
    const mutationCache = new MutationCache();
    const callersSharing = (_a: unknown, b: unknown) => b;
    const client = createQueryClient({
      queryCache,
      mutationCache,
      defaultOptions: {
        queries: { staleTime: 12_345, retry: false, structuralSharing: callersSharing },
        mutations: { retry: 3 },
      },
    });

    expect(client.getQueryCache()).toBe(queryCache);
    expect(client.getMutationCache()).toBe(mutationCache);

    // A query the client runs lands in the caller's cache with the caller's defaults.
    await client.fetchQuery({ queryKey: ["k"], queryFn: () => Promise.resolve({ a: 1 }) });
    const query = queryCache.find({ queryKey: ["k"] });
    expect(query).toBeDefined();
    // `staleTime` is an observer option the query keeps from the defaults; QueryOptions does not type it.
    expect((query?.options as { staleTime?: unknown } | undefined)?.staleTime).toBe(12_345);
    expect(query?.options.retry).toBe(false);
    expect(query?.options.structuralSharing).toBe(shareUnchangedOwnEntries);

    // A mutation the client runs lands in the caller's mutation cache with its defaults.
    await client.getMutationCache().build(client, { mutationFn: () => Promise.resolve("done") }).execute(undefined);
    const [mutation] = mutationCache.getAll();
    expect(mutation.options.retry).toBe(3);
    expect(mutation.state.data).toBe("done");
    client.clear();
  });

  it("is how the app's own client is made", () => {
    const defaults = appQueryClient.getDefaultOptions();
    expect(defaults.queries?.structuralSharing).toBe(shareUnchangedOwnEntries);
    expect(defaults.queries?.staleTime).toBe(30_000);
    expect(defaults.queries?.retry).toBe(1);
  });

  it("keeps an own __proto__ entry through a real client's refetch and setQueryData", async () => {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const key = ["devices", "detail", "d1"];
    const responses = [
      '{"name": "r1", "field_data": {"__proto__": "x", "hostname": "r1"}, "meta": {"n": 1}}',
      '{"name": "r2", "field_data": {"__proto__": "x", "hostname": "r2"}, "meta": {"n": 1}}',
    ];
    let call = 0;
    const queryFn = () => Promise.resolve(JSON.parse(responses[Math.min(call++, 1)]) as Record<string, unknown>);

    const first = (await client.fetchQuery({ queryKey: key, queryFn })) as Record<string, Record<string, unknown>>;
    await client.refetchQueries({ queryKey: key });
    const second = client.getQueryData<Record<string, Record<string, unknown>>>(key)!;

    expect(second).not.toBe(first);
    expect(Object.keys(second.field_data)).toEqual(["__proto__", "hostname"]);
    expect(Object.getOwnPropertyDescriptor(second.field_data, "__proto__")?.value).toBe("x");
    expect(second.field_data.hostname).toBe("r2");
    // The unchanged part keeps its identity, so a component reading it does not re-render.
    expect(second.meta).toBe(first.meta);

    client.setQueryData(key, JSON.parse('{"name": "r3", "field_data": {"__proto__": "y", "hostname": "r2"}, "meta": {"n": 1}}'));
    const third = client.getQueryData<Record<string, Record<string, unknown>>>(key)!;
    expect(Object.getOwnPropertyDescriptor(third.field_data, "__proto__")?.value).toBe("y");
    expect(third.meta).toBe(first.meta);
    client.clear();
  });

  it("a client made directly loses that entry, which is why every client goes through createQueryClient", async () => {
    const client = new QueryClient();
    const key = ["k"];
    client.setQueryData(key, JSON.parse('{"__proto__": "x", "hostname": "r1"}'));
    client.setQueryData(key, JSON.parse('{"__proto__": "x", "hostname": "r2"}'));
    expect(Object.keys(client.getQueryData(key) as object)).toEqual(["hostname"]);
    client.clear();
  });
});

// Every file under src, tests included, read as text.
const sources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx"], {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("no QueryClient escapes createQueryClient", () => {
  // The word `new`, then whitespace or an opening parenthesis, then any number
  // of dotted qualifiers (a namespace import, `RQ.`), then the whole name
  // `QueryClient`: `new QueryClient(`, `new QueryClient;`,
  // `new RQ.QueryClient(`, `new (QueryClient)(`. Not an alias
  // (`const C = QueryClient; new C()`), a parenthesized expression that does
  // not start with the name (`new (0, QueryClient)(`), or `Reflect.construct`.
  const construction = /\bnew(?:\s+|\s*\(\s*)(?:[A-Za-z_$][\w$]*\s*\.\s*)*QueryClient(?![\w$])/;
  const sharingOption = /structuralSharing/;
  // Any member access of either setter by its whole name, right after a `.`
  // (or `?.`), whatever follows the name: a call, a generic call, `.call(`.
  const defaultsWrite = /\.\s*(?:setQueryDefaults|setDefaultOptions)(?![\w$])/;
  const factory = "/src/lib/createQueryClient.ts";
  // This file names all three on purpose; Vite leaves the importing file out
  // of its own glob, so the scan never reads it.
  const thisFile = "/src/test/lib/createQueryClient.test.ts";

  it("the scan reads the source tree, the factory included", () => {
    expect(Object.keys(sources)).toContain(factory);
    expect(Object.keys(sources)).not.toContain(thisFile);
    expect(Object.keys(sources)).toContain("/src/test/pages/DevicePageInheritedFieldKeys.test.tsx");
    expect(Object.keys(sources)).toContain("/src/queryClient.ts");
    expect(Object.keys(sources).length).toBeGreaterThan(500);
    expect(construction.test(sources[factory])).toBe(true);
    expect(sharingOption.test(sources[factory])).toBe(true);
  });

  it.each([
    "const c = new QueryClient({})",
    "new  QueryClient ()",
    "new\n  QueryClient({",
    "const c = new QueryClient;",
    "new RQ.QueryClient()",
    "new RQ . QueryClient ({})",
    "new tanstack.reactQuery.QueryClient()",
    "new (QueryClient)()",
    "new(QueryClient)()",
    "new ( RQ.QueryClient )({})",
    "new (QueryClient as typeof X)()",
  ])("the construction pattern catches %j", (text) => {
    expect(construction.test(text)).toBe(true);
  });

  it.each([
    // The factory and other names that merely contain the class name.
    "createQueryClient({})",
    "new createQueryClient()",
    "new QueryClientProvider({})",
    "newQueryClient()",
    "renew QueryClient()",
    "const client: QueryClient = createQueryClient();",
    // Forms the scan does not reach, named so the docs can say so.
    "const C = QueryClient; new C()",
    "new (0, QueryClient)()",
    "Reflect.construct(QueryClient, [])",
  ])("the construction pattern does not catch %j", (text) => {
    expect(construction.test(text)).toBe(false);
  });

  it.each([
    "client.setQueryDefaults(key, {})",
    "client.setDefaultOptions({})",
    "client?.setDefaultOptions({})",
    "queryClient\n  .setQueryDefaults (key, {})",
    "client.setQueryDefaults<Device>(key, {})",
    "client.setQueryDefaults.call(client, key, {})",
    "client.setDefaultOptions.apply(client, [{}])",
    "const set = client.setDefaultOptions;",
  ])("the setter pattern catches %j", (text) => {
    expect(defaultsWrite.test(text)).toBe(true);
  });

  it.each([
    "client.setQueryData(key, v)",
    "form.setDefaults(values)",
    "setDefault(1)",
    "settings.setDefaultOptionsFor(x)",
    "client.setQueryDefaultsLater(x)",
    // Forms the scan does not reach, named so the docs can say so.
    "const { setQueryDefaults } = client; setQueryDefaults(key, {})",
    'client["setDefaultOptions"]({})',
  ])("the setter pattern does not catch %j", (text) => {
    expect(defaultsWrite.test(text)).toBe(false);
  });

  it("the option pattern catches the option's name", () => {
    expect(sharingOption.test("useQuery({ structuralSharing: false })")).toBe(true);
  });

  it("no file but the factory constructs a QueryClient, sets structural sharing, or rewrites the defaults", () => {
    const offenders = Object.entries(sources)
      .filter(([path]) => path !== factory)
      .filter(([, text]) => construction.test(text) || sharingOption.test(text) || defaultsWrite.test(text))
      .map(([path]) => path);
    expect(offenders).toEqual([]);
  });
});
