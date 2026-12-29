import { describe, expect, it } from "vitest";
import { purposeCategoryChoices } from "@/lib/purposeCategories";

const read = (categories: unknown) => ({ data: { categories } as { categories: string[] }, isError: false });
const OUT = { data: undefined, isError: false };
const FAILED = { data: undefined, isError: true };

describe("purposeCategoryChoices", () => {
  it.each([
    ["the list as read", read(["a", "b"]), undefined, ["a", "b"]],
    ["the stored one once, where the list holds it", read(["a", "b"]), "b", ["a", "b"]],
    ["the stored one after the others, where it does not", read(["a"]), "gone", ["a", "gone"]],
    ["the stored one alone while the list is out", OUT, "a", ["a"]],
    ["the stored one alone after the read failed", FAILED, "a", ["a"]],
    ["the stored one alone for an answer of another shape", read("a, b"), "a", ["a"]],
    ["no option for a reservation with no category", read(["a"]), null, ["a"]],
    ["no second Unclassified", read(["a"]), "unclassified", ["a"]],
    ["the list that stays beside a failed refresh", { ...read(["a"]), isError: true }, null, ["a"]],
  ])("offers %s", (_what, list, stored, choices) => {
    expect(purposeCategoryChoices(list, stored)).toEqual(choices);
  });
});
