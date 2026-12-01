import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Link, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { AuthGuard } from "@/components/guards";
import { useAuthStore } from "@/stores/authStore";
import { leavesPage } from "@/lib/unsavedChanges";
import { MemoryDataRouter } from "../dataRouter";

/**
 * Issue #1342: the unsaved-changes guard, through a real data router. The
 * invariant, over every way to leave: dirty asks first; Keep editing stays
 * with the page as it was; Leave goes once and does not ask again; clean
 * never asks; the page's own navigation after a save does not ask; a
 * redirect that unmounts the page is never held; the blocker never stays
 * blocked once the question is gone.
 */

const QUESTION = { name: "Leave without saving?" };

function Editor({ dirty }: { dirty: boolean }) {
  const guard = useUnsavedChangesGuard(dirty);
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <div>
      <p data-testid="where">{location.pathname + location.search + location.hash}</p>
      <p data-testid="blocker">{guard.blocker.state}</p>
      <Link to="/other">nav link</Link>
      <button type="button" onClick={() => navigate("/other")}>
        programmatic
      </button>
      <button type="button" onClick={() => navigate(-1)}>
        back
      </button>
      <button type="button" onClick={() => navigate("/edit?tab=2")}>
        query
      </button>
      <button type="button" onClick={() => navigate("/edit#section")}>
        hash
      </button>
      <button
        type="button"
        onClick={() => {
          guard.allowNextNavigation();
          navigate("/other");
        }}
      >
        after save
      </button>
      <button type="button" onClick={() => guard.allowNextNavigation()}>
        allow only
      </button>
      <UnsavedChangesDialog blocker={guard.blocker} description="The edits here are not saved." />
    </div>
  );
}

function renderAt(dirty: boolean, entries = ["/edit"], index?: number) {
  const tree = (d: boolean) => (
    <MemoryDataRouter initialEntries={entries} initialIndex={index}>
      <Routes>
        <Route path="/edit" element={<Editor dirty={d} />} />
        <Route path="/other" element={<p>other page</p>} />
        <Route path="/start" element={<p>start page</p>} />
      </Routes>
    </MemoryDataRouter>
  );
  const view = render(tree(dirty));
  return { ...view, setDirty: (d: boolean) => view.rerender(tree(d)) };
}

const question = () => screen.queryByRole("dialog", QUESTION);
const where = () => screen.getByTestId("where").textContent;

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useUnsavedChangesGuard beforeunload (issue #1342)", () => {
  function beforeUnloadCalls(spy: { mock: { calls: unknown[][] } }) {
    return spy.mock.calls.filter((call) => call[0] === "beforeunload");
  }

  it("registers the listener only while dirty and removes it when clean or unmounted", () => {
    const add = vi.spyOn(window, "addEventListener");
    const remove = vi.spyOn(window, "removeEventListener");
    const view = renderAt(false);
    expect(beforeUnloadCalls(add)).toHaveLength(0);

    view.setDirty(true);
    expect(beforeUnloadCalls(add)).toHaveLength(1);
    expect(beforeUnloadCalls(remove)).toHaveLength(0);
    const handler = beforeUnloadCalls(add)[0][1];

    view.setDirty(false);
    expect(beforeUnloadCalls(remove)).toHaveLength(1);
    expect(beforeUnloadCalls(remove)[0][1]).toBe(handler);

    view.setDirty(true);
    expect(beforeUnloadCalls(add)).toHaveLength(2);
    const second = beforeUnloadCalls(add)[1][1];
    view.unmount();
    expect(beforeUnloadCalls(remove)).toHaveLength(2);
    expect(beforeUnloadCalls(remove)[1][1]).toBe(second);
  });

  it("a beforeunload while dirty is cancelled (the browser asks); while clean it is not", () => {
    const view = renderAt(true);
    const dirtyEvent = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(dirtyEvent);
    expect(dirtyEvent.defaultPrevented).toBe(true);

    view.setDirty(false);
    const cleanEvent = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(cleanEvent);
    expect(cleanEvent.defaultPrevented).toBe(false);
  });
});

describe("useUnsavedChangesGuard in-app navigation (issue #1342)", () => {
  it.each([
    ["a nav link", "nav link", "link", "other page"],
    ["a programmatic navigate", "programmatic", "button", "other page"],
    ["a query-string change", "query", "button", "/edit?tab=2"],
  ] as const)("clean never asks: %s goes at once", async (_label, name, role, landing) => {
    renderAt(false);
    fireEvent.click(screen.getByRole(role, { name }));
    expect(await screen.findByText(landing)).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("clean never asks: browser back goes at once", async () => {
    renderAt(false, ["/start", "/edit"], 1);
    fireEvent.click(screen.getByRole("button", { name: "back" }));
    expect(await screen.findByText("start page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it.each([
    ["a nav link", "nav link", "link"],
    ["a programmatic navigate", "programmatic", "button"],
    ["a query-string change", "query", "button"],
  ] as const)(
    "dirty asks first for %s; Keep editing stays and is asked again next time",
    async (_label, name, role) => {
      renderAt(true);
      fireEvent.click(screen.getByRole(role, { name }));
      expect(await screen.findByRole("dialog", QUESTION)).toHaveTextContent(
        "The edits here are not saved.",
      );
      expect(where()).toBe("/edit");
      expect(screen.getByTestId("blocker")).toHaveTextContent("blocked");

      fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
      await waitFor(() => expect(question()).not.toBeInTheDocument());
      expect(where()).toBe("/edit");
      // Not left blocked: the next try asks again.
      expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked");
      fireEvent.click(screen.getByRole(role, { name }));
      expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    },
  );

  it("Leave goes where the user was going, once, without asking again", async () => {
    renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    await screen.findByRole("dialog", QUESTION);
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("other page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("browser back while dirty asks; Keep editing stays, Leave goes back", async () => {
    renderAt(true, ["/start", "/edit"], 1);
    fireEvent.click(screen.getByRole("button", { name: "back" }));
    await screen.findByRole("dialog", QUESTION);
    expect(where()).toBe("/edit");
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(where()).toBe("/edit");

    fireEvent.click(screen.getByRole("button", { name: "back" }));
    await screen.findByRole("dialog", QUESTION);
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("start page")).toBeInTheDocument();
  });

  it("Escape on the question (the dialog's cancel event) stays and unblocks", async () => {
    renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    const dialog = await screen.findByRole("dialog", QUESTION);
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(where()).toBe("/edit");
    expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked");
  });

  it("a hash-only change stays on the page, so it never asks", async () => {
    renderAt(true);
    fireEvent.click(screen.getByRole("button", { name: "hash" }));
    await waitFor(() => expect(where()).toBe("/edit#section"));
    expect(question()).not.toBeInTheDocument();
  });

  it("the page's own navigation after a save goes without asking, even though the render still reads dirty", async () => {
    renderAt(true);
    fireEvent.click(screen.getByRole("button", { name: "after save" }));
    expect(await screen.findByText("other page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("allowNextNavigation lets a navigation through only in the same task", async () => {
    renderAt(true);
    // Allowed, but nothing navigates in that task: the permission lapses.
    fireEvent.click(screen.getByRole("button", { name: "allow only" }));
    await act(async () => {
      await Promise.resolve();
    });
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
  });

  it("a blocked navigation is reset when the page turns clean, so it never stays blocked", async () => {
    const view = renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    await screen.findByRole("dialog", QUESTION);
    view.setDirty(false);
    await waitFor(() => expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked"));
    expect(question()).not.toBeInTheDocument();
    expect(where()).toBe("/edit");
  });

  it("a redirect that unmounts the page (signed out under AuthGuard) is never held", async () => {
    act(() => useAuthStore.getState().setTokens("access-1", "refresh-1"));
    try {
      render(
        <MemoryDataRouter initialEntries={["/edit"]}>
          <Routes>
            <Route
              path="/edit"
              element={
                <AuthGuard>
                  <Editor dirty />
                </AuthGuard>
              }
            />
            <Route path="/login" element={<p>login page</p>} />
          </Routes>
        </MemoryDataRouter>,
      );
      expect(where()).toBe("/edit");
      act(() => useAuthStore.getState().clearAuth());
      expect(await screen.findByText("login page")).toBeInTheDocument();
      expect(question()).not.toBeInTheDocument();
    } finally {
      act(() => useAuthStore.getState().clearAuth());
    }
  });

  it("the same redirect while the question is open is not trapped behind it", async () => {
    act(() => useAuthStore.getState().setTokens("access-1", "refresh-1"));
    try {
      render(
        <MemoryDataRouter initialEntries={["/edit"]}>
          <Routes>
            <Route
              path="/edit"
              element={
                <AuthGuard>
                  <Editor dirty />
                </AuthGuard>
              }
            />
            <Route path="/other" element={<p>other page</p>} />
            <Route path="/login" element={<p>login page</p>} />
          </Routes>
        </MemoryDataRouter>,
      );
      fireEvent.click(screen.getByRole("link", { name: "nav link" }));
      await screen.findByRole("dialog", QUESTION);
      act(() => useAuthStore.getState().clearAuth());
      expect(await screen.findByText("login page")).toBeInTheDocument();
      expect(question()).not.toBeInTheDocument();
    } finally {
      act(() => useAuthStore.getState().clearAuth());
    }
  });
});

describe("leavesPage (issue #1342)", () => {
  it.each([
    [{ pathname: "/a", search: "" }, { pathname: "/b", search: "" }, true],
    [{ pathname: "/a", search: "" }, { pathname: "/a", search: "?x=1" }, true],
    [{ pathname: "/a", search: "?x=1" }, { pathname: "/a", search: "" }, true],
    [{ pathname: "/a", search: "?x=1" }, { pathname: "/a", search: "?x=1" }, false],
    [{ pathname: "/topology/1", search: "" }, { pathname: "/topology/2", search: "" }, true],
  ])("from %o to %o leaves: %s", (current, next, expected) => {
    expect(leavesPage(current, next)).toBe(expected);
  });
});
