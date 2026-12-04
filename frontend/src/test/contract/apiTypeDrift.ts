/**
 * Issue #1322: the key-level drift check between the hand-written API types and
 * the OpenAPI shape snapshots in tests/contract/snapshots/.
 *
 * The snapshots are written by tests/contract/test_openapi_schema.py from each
 * live service's openapi.json, and CI's integration job fails a pull request
 * whose snapshot no longer matches its service. Each snapshot schema keeps only
 * its property NAMES, one type label per property (`string`, `array`, `anyOf`,
 * a `$ref`), and its `required` list. So this check compares key names only:
 * it does not compare value types, nullability, the items of an array, or
 * whether a key is optional (`?`) in TypeScript against `required` in the
 * snapshot. The last one is left out on purpose: a Pydantic field with a
 * default is not in the snapshot's `required` list although every response
 * carries it, so `required` cannot judge `?` on a response type. It is used in
 * one place, the request rule below, where it means what it says.
 *
 * This module holds the logic and no data; apiTypeMap.ts is the one mapping
 * table, apiTypeDrift.test.ts runs this over the real files, and
 * apiTypeDriftLogic.test.ts runs it over synthetic inputs.
 */
import * as ts from "typescript";

/** One schema as the snapshot stores it. */
export interface SchemaSignature {
  type: string;
  required: string[];
  properties: Record<string, string>;
}

/** Every snapshot schema, keyed by its id `<service>.<SchemaName>`. */
export type SchemaIndex = Record<string, SchemaSignature>;

/** One exported TypeScript shape and every property name it resolves to. */
export interface TypeShape {
  name: string;
  file: string;
  keys: string[];
}

/**
 * Which side of a mapped pair holds a key the other lacks.
 *
 * - `schema-only`: the snapshot schema has the key and the TypeScript type does
 *   not (for a request type: only a key the schema REQUIRES counts).
 * - `type-only`: the TypeScript type has the key and the snapshot schema does
 *   not (the UI reads, or sends, a field the backend does not declare).
 */
export type DriftSide = "schema-only" | "type-only";

/** A deliberate, reasoned exemption for one key of one mapped pair. */
export interface DriftException {
  type: string;
  schema: string;
  key: string;
  side: DriftSide;
  reason: string;
}

export interface ApiTypeMap {
  /**
   * Types that mirror a response body (or a part of one): every key of each
   * listed schema must be on the type, and every key of the type must be in
   * each listed schema.
   */
  responses: Record<string, string[]>;
  /**
   * Types the UI sends as a request body (or a part of one): every key of the
   * type must be in each listed schema, and every key a schema REQUIRES must be
   * on the type. A schema key that is optional and that the UI never sends is
   * not drift.
   */
  requests: Record<string, string[]>;
  /** Exported shapes that mirror no snapshot schema, each with its reason. */
  notApiShapes: Record<string, string>;
  /**
   * Snapshot schemas no TypeScript type mirrors, grouped under the reason that
   * covers them. Only an object schema with properties needs a place (see
   * `isObjectSchema`); a keyless enum or empty object does not (see
   * `isKeylessSchema`), and a schema of any other shape must have one.
   */
  unmappedSchemas: Record<string, readonly string[]>;
  allowedDrift: DriftException[];
}

/**
 * A schema the reverse rule applies to: an object schema with at least one
 * property. Enum schemas (`type: "string"`, no properties) have no keys for a
 * key-level check to compare.
 */
export function isObjectSchema(schema: SchemaSignature): boolean {
  return schema.type === "object" && Object.keys(schema.properties).length > 0;
}

/**
 * A schema the guard knows has no keys to compare: no properties and `type`
 * `string` (an enum) or `object` (an empty object). The snapshot writer records
 * a schema with no `type` as `object`, so a RootModel union with no `type`
 * looks like an empty object here; the snapshot cannot tell them apart. A
 * schema that is neither keyless nor an object schema with properties (for
 * example `type: "array"`) is one findDrift fails as unclassifiable, unless it
 * is listed in `unmappedSchemas` under a reason.
 */
export function isKeylessSchema(schema: SchemaSignature): boolean {
  return (
    Object.keys(schema.properties).length === 0 && (schema.type === "string" || schema.type === "object")
  );
}

/**
 * Every `.ts` and `.tsx` file under each of `dirs` (relative to `root`, which
 * ends in a slash), at any depth, test files (`*.test.ts`, `*.test.tsx`)
 * excluded, sorted. The one file list the guard builds its program from.
 */
export function discoverSourceFiles(root: string, dirs: readonly string[]): string[] {
  return dirs
    .flatMap((dir) => ts.sys.readDirectory(root + dir, [".ts", ".tsx"]))
    .filter((file) => !/\.test\.tsx?$/.test(file))
    .sort();
}

/** Flattens `{ "<service>": { schemas: {...} } }` snapshot files into ids. */
export function indexSnapshots(
  snapshots: Record<string, { schemas: Record<string, SchemaSignature> }>,
): SchemaIndex {
  const index: SchemaIndex = {};
  for (const [service, snapshot] of Object.entries(snapshots)) {
    for (const [name, schema] of Object.entries(snapshot.schemas)) {
      index[`${service}.${name}`] = schema;
    }
  }
  return index;
}

/**
 * Every exported shape declared in `files`, with the property names the
 * TypeScript checker resolves for it, inherited (`extends`) and intersected
 * (`A & B`) members included.
 *
 * A shape is an exported `interface`, or an exported `type` alias whose type is
 * an object or an intersection type. A union alias (`"a" | "b"`, or `A | B`),
 * a primitive alias, a class, a function, and a constant are not shapes: none
 * of them has one key set to compare, and a class here is an Error subclass.
 */
export function collectShapes(program: ts.Program, files: readonly string[]): TypeShape[] {
  const checker = program.getTypeChecker();
  const shapes: TypeShape[] = [];
  for (const file of files) {
    const source = program.getSourceFile(file);
    if (!source) throw new Error(`the program has no source file ${file}`);
    const moduleSymbol = checker.getSymbolAtLocation(source);
    if (!moduleSymbol) continue;
    for (const symbol of checker.getExportsOfModule(moduleSymbol)) {
      const flags = symbol.flags;
      if (flags & ts.SymbolFlags.Class) continue;
      const isInterface = (flags & ts.SymbolFlags.Interface) !== 0;
      const isAlias = (flags & ts.SymbolFlags.TypeAlias) !== 0;
      if (!isInterface && !isAlias) continue;
      const type = checker.getDeclaredTypeOfSymbol(symbol);
      if (!isInterface) {
        const objectLike = (type.flags & (ts.TypeFlags.Object | ts.TypeFlags.Intersection)) !== 0;
        if (!objectLike) continue;
      }
      shapes.push({
        name: symbol.name,
        file,
        keys: checker
          .getPropertiesOfType(type)
          .map((p) => p.name)
          .sort(),
      });
    }
  }
  return shapes;
}

/** Own-property membership, so a key such as `constructor` is never found on a prototype. */
function has(record: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(record, key);
}

function exempted(
  map: ApiTypeMap,
  used: Set<DriftException>,
  type: string,
  schema: string,
  key: string,
  side: DriftSide,
): boolean {
  const hit = map.allowedDrift.find(
    (e) => e.type === type && e.schema === schema && e.key === key && e.side === side,
  );
  if (hit) used.add(hit);
  return hit !== undefined;
}

/**
 * Every problem the map, the shapes, and the snapshot schemas have together;
 * an empty list means the hand-written types agree with the snapshots at the
 * key level. Each problem is one human-readable line.
 */
export function findDrift(shapes: TypeShape[], schemas: SchemaIndex, map: ApiTypeMap): string[] {
  const problems: string[] = [];
  const byName = new Map<string, TypeShape>();
  for (const shape of shapes) {
    const other = byName.get(shape.name);
    if (other) {
      problems.push(
        `duplicate exported shape name ${shape.name} (${other.file} and ${shape.file}): ` +
          "the map keys types by name, so rename one",
      );
    }
    byName.set(shape.name, shape);
  }

  // Every scanned shape is classified exactly once, and every classification
  // names a shape that exists.
  const classified = new Map<string, string[]>();
  const note = (name: string, where: string) =>
    classified.set(name, [...(classified.get(name) ?? []), where]);
  for (const name of Object.keys(map.responses)) note(name, "responses");
  for (const name of Object.keys(map.requests)) note(name, "requests");
  for (const name of Object.keys(map.notApiShapes)) note(name, "notApiShapes");
  for (const shape of shapes) {
    if (!classified.has(shape.name)) {
      problems.push(
        `unclassified type ${shape.name} (${shape.file}): map it in responses or requests, ` +
          "or list it in notApiShapes with a reason",
      );
    }
  }
  for (const [name, where] of classified) {
    if (where.length > 1) problems.push(`type ${name} is classified twice (${where.join(", ")})`);
    if (!byName.has(name)) {
      problems.push(`stale classification: ${name} (in ${where.join(", ")}) is not an exported shape`);
    }
  }
  for (const [name, reason] of Object.entries(map.notApiShapes)) {
    if (!reason.trim()) problems.push(`notApiShapes entry ${name} has no reason`);
  }

  // Every object schema in the snapshots is mapped or listed with a reason,
  // and never both.
  const mappedSchemas = new Set<string>();
  for (const table of [map.responses, map.requests]) {
    for (const [name, ids] of Object.entries(table)) {
      if (ids.length === 0) problems.push(`type ${name} is mapped to no schema`);
      for (const id of ids) {
        if (!has(schemas, id)) {
          problems.push(`type ${name} is mapped to ${id}, which no snapshot holds`);
        }
        mappedSchemas.add(id);
      }
    }
  }
  const listedSchemas = new Map<string, string>();
  for (const [reason, ids] of Object.entries(map.unmappedSchemas)) {
    if (!reason.trim()) problems.push("an unmappedSchemas group has no reason");
    for (const id of ids) {
      if (listedSchemas.has(id)) problems.push(`schema ${id} is listed twice in unmappedSchemas`);
      listedSchemas.set(id, reason);
      if (!has(schemas, id)) {
        problems.push(`stale unmappedSchemas entry: ${id} is not in any snapshot`);
      } else if (isKeylessSchema(schemas[id])) {
        problems.push(`unmappedSchemas entry ${id} has no keys to check; remove it`);
      }
      if (mappedSchemas.has(id)) problems.push(`schema ${id} is both mapped and in unmappedSchemas`);
    }
  }
  for (const [id, schema] of Object.entries(schemas)) {
    if (isKeylessSchema(schema)) continue;
    if (!isObjectSchema(schema) && !listedSchemas.has(id)) {
      problems.push(
        `unclassifiable schema ${id} (type ${schema.type}): the guard cannot ` +
          "compare it; list it in unmappedSchemas under a reason, or teach apiTypeDrift.ts its shape",
      );
      continue;
    }
    if (!mappedSchemas.has(id) && !listedSchemas.has(id)) {
      problems.push(
        `unclassified schema ${id}: map a type to it, or list it in unmappedSchemas under a reason`,
      );
    }
  }

  // The key comparison itself.
  const used = new Set<DriftException>();
  const compare = (table: Record<string, string[]>, kind: "response" | "request") => {
    for (const [name, ids] of Object.entries(table)) {
      const shape = byName.get(name);
      if (!shape) continue;
      const typeKeys = new Set(shape.keys);
      for (const id of ids) {
        if (!has(schemas, id)) continue;
        const schema = schemas[id];
        const schemaKeys = Object.keys(schema.properties).sort();
        const owed = kind === "response" ? schemaKeys : [...schema.required].sort();
        for (const key of owed) {
          if (typeKeys.has(key)) continue;
          if (exempted(map, used, name, id, key, "schema-only")) continue;
          problems.push(
            kind === "response"
              ? `${name} lacks ${id}.${key} (${schema.properties[key]}): the backend sends it`
              : `${name} lacks ${id}.${key}, which the request schema requires`,
          );
        }
        const declared = new Set(schemaKeys);
        for (const key of shape.keys) {
          if (declared.has(key)) continue;
          if (exempted(map, used, name, id, key, "type-only")) continue;
          problems.push(
            kind === "response"
              ? `${name}.${key} is not in ${id}: the backend never sends it`
              : `${name}.${key} is not in ${id}: the backend does not accept it`,
          );
        }
      }
    }
  };
  compare(map.responses, "response");
  compare(map.requests, "request");

  for (const entry of map.allowedDrift) {
    if (!entry.reason.trim()) {
      problems.push(`allowedDrift entry ${entry.type} ${entry.schema}.${entry.key} has no reason`);
    }
    if (!used.has(entry)) {
      problems.push(
        `stale allowedDrift entry: ${entry.type} ${entry.side} ${entry.schema}.${entry.key} ` +
          "is not drifting (or the pair is not mapped); remove the entry",
      );
    }
  }
  return problems;
}
