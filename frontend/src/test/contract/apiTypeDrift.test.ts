// @vitest-environment node
//
// Issue #1322: the hand-written API types must agree, key by key, with the
// OpenAPI shape snapshots CI's integration job keeps current. This builds a
// TypeScript program over every file in src/types/ and src/api/ with the
// project's own tsconfig, resolves each exported shape's property names with
// the type checker (inherited and intersected members included), reads every
// tests/contract/snapshots/*.json, and runs findDrift (apiTypeDrift.ts) with
// the one mapping table (apiTypeMap.ts). Every problem is printed on its own
// line, so a red run says exactly which type, schema, and key to fix.
//
// Key names only: value types, nullability, array items, and `?` against the
// snapshot's `required` are not compared (the snapshot cannot carry most of
// them); see apiTypeDrift.ts.
import * as ts from "typescript";
import { beforeAll, describe, expect, it } from "vitest";
import { collectShapes, findDrift, indexSnapshots, type SchemaIndex, type TypeShape } from "./apiTypeDrift";
import { API_TYPE_MAP } from "./apiTypeMap";

// A variable base keeps Vite from rewriting `new URL(..., import.meta.url)`
// into an asset import (the same trick as manualSearch.test.ts).
const HERE = import.meta.url;
const FRONTEND_ROOT = decodeURIComponent(new URL("../../../", HERE).pathname);
const SNAPSHOT_DIR = decodeURIComponent(new URL("../../../../tests/contract/snapshots/", HERE).pathname);
const SCANNED_DIRS = ["src/types", "src/api"];

let shapes: TypeShape[];
let schemas: SchemaIndex;

function readOrThrow(path: string): string {
  const text = ts.sys.readFile(path);
  if (text === undefined) throw new Error(`cannot read ${path}`);
  return text;
}

beforeAll(() => {
  const configPath = FRONTEND_ROOT + "tsconfig.json";
  const config = ts.readConfigFile(configPath, (p) => ts.sys.readFile(p));
  if (config.error) throw new Error(ts.flattenDiagnosticMessageText(config.error.messageText, "\n"));
  const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, FRONTEND_ROOT);
  const files = SCANNED_DIRS.flatMap((dir) =>
    ts.sys.readDirectory(FRONTEND_ROOT + dir, [".ts"], undefined, undefined, 1),
  ).sort();
  const program = ts.createProgram(files, parsed.options);
  shapes = collectShapes(program, files);

  const snapshotFiles = ts.sys.readDirectory(SNAPSHOT_DIR, [".json"], undefined, undefined, 1).sort();
  const raw: Record<string, { schemas: Record<string, SchemaIndex[string]> }> = {};
  for (const file of snapshotFiles) {
    const service = file.slice(file.lastIndexOf("/") + 1, -".json".length);
    raw[service] = JSON.parse(readOrThrow(file));
  }
  schemas = indexSnapshots(raw);
}, 120_000);

describe("hand-written API types against the OpenAPI shape snapshots (issue #1322)", () => {
  it("reads the real inputs, so an empty problem list is not vacuous", () => {
    // Every snapshot file the contract test writes, and both scanned folders.
    expect(Object.keys(schemas).some((id) => id.startsWith("inventory."))).toBe(true);
    expect(Object.keys(schemas).some((id) => id.startsWith("user-profile."))).toBe(true);
    expect(new Set(Object.keys(schemas).map((id) => id.split(".")[0])).size).toBe(12);
    expect(shapes.some((s) => s.file.includes("/src/types/") && s.name === "Device")).toBe(true);
    expect(shapes.some((s) => s.file.includes("/src/api/") && s.name === "Notification")).toBe(true);
    // An inherited member resolves through `extends`.
    expect(shapes.find((s) => s.name === "GroupDetail")?.keys).toContain("created_at");
  });

  it("agrees key for key, with every type and schema classified and no stale exemption", () => {
    expect(findDrift(shapes, schemas, API_TYPE_MAP)).toEqual([]);
  });
});
