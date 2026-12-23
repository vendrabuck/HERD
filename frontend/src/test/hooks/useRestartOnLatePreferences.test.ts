import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useRestartOnLatePreferences } from "@/hooks/useRestartOnLatePreferences";
import { usePreferencesStore } from "@/stores/preferencesStore";

describe("useRestartOnLatePreferences (issue #2253)", () => {
  beforeEach(() => usePreferencesStore.getState().clear());

  function setup() {
    const restart = vi.fn();
    const view = renderHook(
      () => {
        const search = usePreferencesStore((s) => s.savedFilters.inventory);
        useRestartOnLatePreferences(JSON.stringify(search ?? null), restart);
      },
    );
    const set = (state: Partial<ReturnType<typeof usePreferencesStore.getState>>) =>
      act(() => usePreferencesStore.setState(state));
    return { restart, set, ...view };
  }

  it("a change the person makes, before or after the read, does not restart the list", () => {
    const { restart, set } = setup();
    set({ savedFilters: { inventory: { status: "OFFLINE" } } });
    set({ loaded: true });
    set({ savedFilters: { inventory: { status: "RESERVED" } } });
    expect(restart).not.toHaveBeenCalled();
  });

  it("a read that changes the view restarts the list once", () => {
    const { restart, set, rerender } = setup();
    set({ loaded: true, savedFilters: { inventory: { search: "lab" } } });
    rerender();
    expect(restart).toHaveBeenCalledTimes(1);
  });
});
