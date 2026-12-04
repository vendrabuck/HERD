// @vitest-environment node
//
// Issue #1322: the drift guard is itself a guard, so it is pinned in both
// directions here on synthetic inputs: in-memory TypeScript sources compiled
// through a real ts.Program, and hand-built snapshot schemas. Each failure
// class the guard exists for has a case that must produce its problem line,
// and the faithful pair and the legitimate exemptions must produce none.
import * as ts from "typescript";
import { describe, expect, it } from "vitest";
import {
  collectShapes,
  findDrift,
  indexSnapshots,
  type ApiTypeMap,
  type SchemaIndex,
  type SchemaSignature,
  type TypeShape,
} from "./apiTypeDrift";

function shapesOf(sources: Record<string, string>): TypeShape[] {
  const options: ts.CompilerOptions = { strict: true, noEmit: true, target: ts.ScriptTarget.ES2020 };
  const host = ts.createCompilerHost(options);
  const realGet = host.getSourceFile.bind(host);
  host.getSourceFile = (name, version, onError, create) =>
    name in sources
      ? ts.createSourceFile(name, sources[name], version)
      : realGet(name, version, onError, create);
  const realExists = host.fileExists.bind(host);
  host.fileExists = (name) => name in sources || realExists(name);
  const realRead = host.readFile.bind(host);
  host.readFile = (name) => (name in sources ? sources[name] : realRead(name));
  const files = Object.keys(sources);
  return collectShapes(ts.createProgram(files, options, host), files);
}

function schema(keys: string[], required: string[] = keys): SchemaSignature {
  return {
    type: "object",
    required,
    properties: Object.fromEntries(keys.map((k) => [k, "string"])),
  };
}

function emptyMap(overrides: Partial<ApiTypeMap> = {}): ApiTypeMap {
  return { responses: {}, requests: {}, notApiShapes: {}, unmappedSchemas: {}, allowedDrift: [], ...overrides };
}

function shape(name: string, keys: string[]): TypeShape {
  return { name, file: `/virtual/${name}.ts`, keys: [...keys].sort() };
}

const WIDGET = schema(["id", "name"]);

describe("collectShapes", () => {
  const shapes = shapesOf({
    "/virtual/a.ts": `
      export interface Base { id: string; created_at: string }
      export interface Child extends Base { name: string; note?: string | null }
      export type Joined = Base & { extra: number };
      export type Literal = { only: boolean };
      export type Status = "a" | "b";
      export type Either = Base | { other: string };
      export type Count = number;
      export interface Page<T> { items: T[]; total: number }
      export class Oops extends Error { code = 1 }
      export const value = 1;
      export function helper(): void {}
      interface Hidden { secretless: string }
      export type Uses = Hidden;
    `,
  });
  const byName = Object.fromEntries(shapes.map((s) => [s.name, s.keys]));

  it("resolves inherited and intersected members, and optional ones", () => {
    expect(byName.Child).toEqual(["created_at", "id", "name", "note"]);
    expect(byName.Joined).toEqual(["created_at", "extra", "id"]);
    expect(byName.Literal).toEqual(["only"]);
    expect(byName.Page).toEqual(["items", "total"]);
  });

  it("takes exported interfaces and object or intersection aliases only", () => {
    expect(Object.keys(byName).sort()).toEqual(["Base", "Child", "Joined", "Literal", "Page", "Uses"]);
  });
});

describe("findDrift", () => {
  const schemas: SchemaIndex = indexSnapshots({
    svc: { schemas: { Widget: WIDGET, WidgetCreate: schema(["name", "color"], ["name"]) } },
  });

  it("passes a faithful response pair", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, requests: { WidgetCreate: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id", "name"]), shape("WidgetCreate", ["name"])], schemas, map)).toEqual([]);
  });

  it("fails a key the schema has and the response type lacks", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id"])], schemas, map)).toEqual([
      "Widget lacks svc.Widget.name (string): the backend sends it",
    ]);
  });

  it("fails a key the response type has and the schema does not", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id", "name", "canvas_data"])], schemas, map)).toEqual([
      "Widget.canvas_data is not in svc.Widget: the backend never sends it",
    ]);
  });

  it("finds a type key named like an Object prototype member", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id", "name", "constructor"])], schemas, map)).toEqual([
      "Widget.constructor is not in svc.Widget: the backend never sends it",
    ]);
  });

  it("checks every schema a type is mapped to", () => {
    const two = { ...schemas, "other.Widget": schema(["id", "name", "added"]) };
    const map = emptyMap({
      responses: { Widget: ["svc.Widget", "other.Widget"] },
      unmappedSchemas: { r: ["svc.WidgetCreate"] },
    });
    expect(findDrift([shape("Widget", ["id", "name"])], two, map)).toEqual([
      "Widget lacks other.Widget.added (string): the backend sends it",
    ]);
  });

  it("fails a request type that sends a key the schema lacks or omits a required one", () => {
    const map = emptyMap({ requests: { WidgetCreate: ["svc.WidgetCreate"] }, unmappedSchemas: { r: ["svc.Widget"] } });
    expect(findDrift([shape("WidgetCreate", ["colour"])], schemas, map)).toEqual([
      "WidgetCreate lacks svc.WidgetCreate.name, which the request schema requires",
      "WidgetCreate.colour is not in svc.WidgetCreate: the backend does not accept it",
    ]);
  });

  it("does not fail a request type that leaves out an optional schema key", () => {
    const map = emptyMap({ requests: { WidgetCreate: ["svc.WidgetCreate"] }, unmappedSchemas: { r: ["svc.Widget"] } });
    expect(findDrift([shape("WidgetCreate", ["name"])], schemas, map)).toEqual([]);
  });

  it("fails a new exported shape that is in no table", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id", "name"]), shape("Gadget", ["x"])], schemas, map)).toEqual([
      "unclassified type Gadget (/virtual/Gadget.ts): map it in responses or requests, " +
        "or list it in notApiShapes with a reason",
    ]);
  });

  it("passes a shape listed in notApiShapes with a reason, and fails one without", () => {
    const base = { unmappedSchemas: { r: ["svc.Widget", "svc.WidgetCreate"] } };
    expect(findDrift([shape("Filters", ["q"])], schemas, emptyMap({ ...base, notApiShapes: { Filters: "query" } }))).toEqual(
      [],
    );
    expect(findDrift([shape("Filters", ["q"])], schemas, emptyMap({ ...base, notApiShapes: { Filters: " " } }))).toEqual([
      "notApiShapes entry Filters has no reason",
    ]);
  });

  it("fails a classification for a shape that no longer exists, or one classified twice", () => {
    const map = emptyMap({
      responses: { Widget: ["svc.Widget"] },
      notApiShapes: { Widget: "also here", Gone: "removed type" },
      unmappedSchemas: { r: ["svc.WidgetCreate"] },
    });
    expect(findDrift([shape("Widget", ["id", "name"])], schemas, map)).toEqual([
      "type Widget is classified twice (responses, notApiShapes)",
      "stale classification: Gone (in notApiShapes) is not an exported shape",
    ]);
  });

  it("fails a mapping to a schema no snapshot holds", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Wodget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id", "name"])], schemas, map)).toEqual([
      "type Widget is mapped to svc.Wodget, which no snapshot holds",
      "unclassified schema svc.Widget: map a type to it, or list it in unmappedSchemas under a reason",
    ]);
  });

  it("fails a new snapshot schema that is neither mapped nor listed, and ignores enum schemas", () => {
    const withNew: SchemaIndex = {
      ...schemas,
      "svc.Fresh": schema(["k"]),
      "svc.Status": { type: "string", required: [], properties: {} },
    };
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    expect(findDrift([shape("Widget", ["id", "name"])], withNew, map)).toEqual([
      "unclassified schema svc.Fresh: map a type to it, or list it in unmappedSchemas under a reason",
    ]);
  });

  it("fails a stale, doubled, keyless, or reasonless unmappedSchemas entry", () => {
    const withEnum: SchemaIndex = { ...schemas, "svc.Status": { type: "string", required: [], properties: {} } };
    const map = emptyMap({
      responses: { Widget: ["svc.Widget"] },
      unmappedSchemas: { "": ["svc.WidgetCreate", "svc.Widget", "svc.Gone", "svc.Status"], other: ["svc.WidgetCreate"] },
    });
    expect(findDrift([shape("Widget", ["id", "name"])], withEnum, map)).toEqual([
      "an unmappedSchemas group has no reason",
      "schema svc.Widget is both mapped and in unmappedSchemas",
      "stale unmappedSchemas entry: svc.Gone is not in any snapshot",
      "unmappedSchemas entry svc.Status has no keys to check; remove it",
      "schema svc.WidgetCreate is listed twice in unmappedSchemas",
    ]);
  });

  it("lets an allowedDrift entry exempt exactly its key and side", () => {
    const map = emptyMap({
      responses: { Widget: ["svc.Widget"] },
      unmappedSchemas: { r: ["svc.WidgetCreate"] },
      allowedDrift: [{ type: "Widget", schema: "svc.Widget", key: "name", side: "schema-only", reason: "unused" }],
    });
    expect(findDrift([shape("Widget", ["id"])], schemas, map)).toEqual([]);
    // The same entry does not cover the other side of the same key.
    expect(findDrift([shape("Widget", ["id", "name", "local"])], schemas, map)).toEqual([
      "Widget.local is not in svc.Widget: the backend never sends it",
      "stale allowedDrift entry: Widget schema-only svc.Widget.name is not drifting " +
        "(or the pair is not mapped); remove the entry",
    ]);
  });

  it("fails an allowedDrift entry once its key stops drifting, or without a reason", () => {
    const map = emptyMap({
      responses: { Widget: ["svc.Widget"] },
      unmappedSchemas: { r: ["svc.WidgetCreate"] },
      allowedDrift: [{ type: "Widget", schema: "svc.Widget", key: "name", side: "schema-only", reason: "" }],
    });
    expect(findDrift([shape("Widget", ["id", "name"])], schemas, map)).toEqual([
      "allowedDrift entry Widget svc.Widget.name has no reason",
      "stale allowedDrift entry: Widget schema-only svc.Widget.name is not drifting " +
        "(or the pair is not mapped); remove the entry",
    ]);
  });

  it("fails two exported shapes with one name", () => {
    const map = emptyMap({ responses: { Widget: ["svc.Widget"] }, unmappedSchemas: { r: ["svc.WidgetCreate"] } });
    const twin = { ...shape("Widget", ["id", "name"]), file: "/virtual/other.ts" };
    expect(findDrift([shape("Widget", ["id", "name"]), twin], schemas, map)).toEqual([
      "duplicate exported shape name Widget (/virtual/Widget.ts and /virtual/other.ts): " +
        "the map keys types by name, so rename one",
    ]);
  });
});
