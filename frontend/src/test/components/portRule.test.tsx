import { describe, expect, it } from "vitest";
import { portKey } from "@/components/topology-editor/wiring/portRule";

describe("portKey", () => {
  it("separates the same port on two different devices", () => {
    expect(portKey("d1", "p1")).not.toBe(portKey("d2", "p1"));
  });

  it("is one key when the same device is on both sides", () => {
    expect(portKey("d1", "p1")).toBe(portKey("d1", "p1"));
  });

  it("does not run a device's id and a port together", () => {
    expect(portKey("a::b", "c")).not.toBe(portKey("a", "b::c"));
  });
});
