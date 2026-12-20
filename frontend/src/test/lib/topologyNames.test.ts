import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { server } from "../mocks/server";
import { TOPOLOGY_NAMES_CHUNK, fetchTopologyNames } from "@/api/topologies";
import {
  TOPOLOGY_DELETED,
  TOPOLOGY_NAME_LOADING,
  TOPOLOGY_NAME_UNAVAILABLE,
  UNNAMED_TOPOLOGY,
  topologyNameText,
} from "@/lib/topologyNames";

// Issue #2140: how the Reservations list names a row's topology. Every branch
// answers a name or words; none answers the id.
describe("topologyNameText (issue #2140)", () => {
  const names = new Map([
    ["t-1", "HA pair lab"],
    ["t-empty", ""],
  ]);

  it("is null for a row with no topology, whatever the read", () => {
    for (const id of [null, undefined, ""]) {
      expect(topologyNameText(id, { data: names, isError: false })).toBeNull();
      expect(topologyNameText(id, { isError: true })).toBeNull();
    }
  });

  it("answers the name the read holds", () => {
    expect(topologyNameText("t-1", { data: names, isError: false })).toEqual({ name: "HA pair lab" });
  });

  it("says Deleted topology for an id the read answered without", () => {
    expect(topologyNameText("t-gone", { data: names, isError: false })).toEqual({
      words: TOPOLOGY_DELETED,
    });
    expect(TOPOLOGY_DELETED).toBe("Deleted topology");
  });

  it("says Unnamed topology for an empty name", () => {
    expect(topologyNameText("t-empty", { data: names, isError: false })).toEqual({
      words: UNNAMED_TOPOLOGY,
    });
  });

  it("says Loading with no answer yet, and Name not available after a failure", () => {
    expect(topologyNameText("t-1", { isError: false })).toEqual({ words: TOPOLOGY_NAME_LOADING });
    expect(topologyNameText("t-1", { isError: true })).toEqual({ words: TOPOLOGY_NAME_UNAVAILABLE });
    expect([TOPOLOGY_NAME_LOADING, TOPOLOGY_NAME_UNAVAILABLE]).toEqual(["Loading", "Name not available"]);
  });

  it("keeps an answer that arrived over a later failed re-read", () => {
    expect(topologyNameText("t-1", { data: names, isError: true })).toEqual({ name: "HA pair lab" });
  });

  it("never answers the id, for any id and read", () => {
    const reads = [
      { data: names, isError: false },
      { data: names, isError: true },
      { isError: false },
      { isError: true },
    ];
    for (const read of reads) {
      for (const id of ["t-1", "t-gone", "t-empty"]) {
        const text = topologyNameText(id, read);
        expect(JSON.stringify(text)).not.toContain(id);
      }
    }
  });
});

describe("fetchTopologyNames (issue #2140)", () => {
  it("asks 100 distinct ids per read and joins the answers", async () => {
    const ids = Array.from({ length: 150 }, (_, i) => `t-${i}`);
    const asked: string[][] = [];
    server.use(
      http.get("/api/cabling/topologies", ({ request }) => {
        const chunk = new URL(request.url).searchParams.getAll("id");
        asked.push(chunk);
        return HttpResponse.json({ items: chunk.map((id) => ({ id, name: `name ${id}` })) });
      }),
    );
    const names = await fetchTopologyNames([...ids, ...ids]);
    expect(TOPOLOGY_NAMES_CHUNK).toBe(100);
    expect(asked.map((c) => c.length).sort()).toEqual([100, 50]);
    expect(new Set(asked.flat())).toEqual(new Set(ids));
    expect(names.size).toBe(150);
    expect(names.get("t-149")).toBe("name t-149");
  });

  it("fails on an answer it cannot read rather than reading it as no topologies", async () => {
    server.use(http.get("/api/cabling/topologies", () => HttpResponse.json({ items: [{ id: 7, name: "x" }] })));
    await expect(fetchTopologyNames(["t-1"])).rejects.toThrow("could not be read");
  });

  // A cabling that ignores the `id` filter answers its first page of
  // topologies; an asked id missing from it is not known to be deleted.
  it("fails on an answer that holds a topology it did not ask for, rather than calling the rest deleted", async () => {
    server.use(
      http.get("/api/cabling/topologies", () =>
        HttpResponse.json({
          items: [
            { id: "t-1", name: "asked" },
            { id: "t-other", name: "not asked" },
          ],
        }),
      ),
    );
    await expect(fetchTopologyNames(["t-1", "t-2"])).rejects.toThrow("not asked for");
  });
});
