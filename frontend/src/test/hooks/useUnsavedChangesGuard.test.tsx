import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { Link, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { AuthGuard } from "@/components/guards";
import { useAuthStore } from "@/stores/authStore";
import { leavesPage } from "@/lib/unsavedChanges";
import { MemoryDataRouter } from "../dataRouter";
import { flushPending } from "../flushPending";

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

function Other() {
  const navigate = useNavigate();
  return (
    <div>
      <p>other page</p>
      <button type="button" onClick={() => navigate(-1)}>
        go back
      </button>
    </div>
  );
}

function renderAt(dirty: boolean, entries = ["/edit"], index?: number) {
  const tree = (d: boolean) => (
    <MemoryDataRouter initialEntries={entries} initialIndex={index}>
      <Routes>
        <Route path="/edit" element={<Editor dirty={d} />} />
        <Route path="/other" element={<Other />} />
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

/**
 * Issue #1660, owner decision: a navigation held while the page had unsaved
 * changes, when the page then reads clean with no answer from the user, goes
 * where the user clicked, once, and the question closes. Nothing else turns
 * into a navigation: a question the user answered, a clean render undone
 * before it commits, and a `beforeunload` (it has no hold).
 */
describe("useUnsavedChangesGuard: a held navigation when the page turns clean (issue #1660)", () => {
  const questionShown = (spy: { mock: { contexts: unknown[] } }) =>
    spy.mock.contexts.filter((dialog) =>
      (dialog as HTMLDialogElement).textContent?.includes(QUESTION.name),
    ).length;

  it.each([
    ["a nav link", "nav link", "link"],
    ["a programmatic navigate", "programmatic", "button"],
  ] as const)("%s held, then the page turns clean: it goes, once, and the question closes", async (_label, name, role) => {
    const view = renderAt(true);
    fireEvent.click(screen.getByRole(role, { name }));
    await screen.findByRole("dialog", QUESTION);
    view.setDirty(false);
    expect(await screen.findByText("other page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    // Pushed once: one step back is the editor again.
    fireEvent.click(screen.getByRole("button", { name: "go back" }));
    await waitFor(() => expect(where()).toBe("/edit"));
  });

  it("a query-string change held, then the page turns clean: it goes, once", async () => {
    const view = renderAt(true);
    fireEvent.click(screen.getByRole("button", { name: "query" }));
    await screen.findByRole("dialog", QUESTION);
    view.setDirty(false);
    await waitFor(() => expect(where()).toBe("/edit?tab=2"));
    expect(question()).not.toBeInTheDocument();
    expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked");
    fireEvent.click(screen.getByRole("button", { name: "back" }));
    await waitFor(() => expect(where()).toBe("/edit"));
  });

  it("browser back held, then the page turns clean: it goes back", async () => {
    const view = renderAt(true, ["/start", "/edit"], 1);
    fireEvent.click(screen.getByRole("button", { name: "back" }));
    await screen.findByRole("dialog", QUESTION);
    view.setDirty(false);
    expect(await screen.findByText("start page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a navigation held by the render before the page turned clean goes, and the question never shows", async () => {
    // React Router installs the blocker's test in an effect, so a navigate
    // fired in the same task that turns the page clean is judged by the dirty
    // render's test and held. The render that holds it already reads clean.
    const showModal = vi.spyOn(HTMLDialogElement.prototype, "showModal");
    function SavingEditor() {
      const [dirty, setDirty] = useState(true);
      const guard = useUnsavedChangesGuard(dirty);
      const navigate = useNavigate();
      return (
        <div>
          <button
            type="button"
            onClick={() => {
              setDirty(false);
              navigate("/other");
            }}
          >
            save and go
          </button>
          <UnsavedChangesDialog blocker={guard.blocker} description="The edits here are not saved." />
        </div>
      );
    }
    render(
      <MemoryDataRouter initialEntries={["/edit"]}>
        <Routes>
          <Route path="/edit" element={<SavingEditor />} />
          <Route path="/other" element={<Other />} />
        </Routes>
      </MemoryDataRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "save and go" }));
    expect(await screen.findByText("other page")).toBeInTheDocument();
    expect(questionShown(showModal)).toBe(0);
  });

  it("Keep editing, then the page turns clean: it stays", async () => {
    const view = renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Keep editing" }),
    );
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    view.setDirty(false);
    await flushPending();
    expect(where()).toBe("/edit");
    expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked");
  });

  it("Keep editing, with the page turning clean before the router re-renders: it stays, answered once", async () => {
    const consoleError = vi.spyOn(console, "error");
    const view = renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    const dialog = await screen.findByRole("dialog", QUESTION);
    // Both in one batch: the clean render still carries the blocker the user
    // just reset as blocked, and the guard must not proceed with it.
    act(() => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
      view.setDirty(false);
    });
    await flushPending();
    expect(where()).toBe("/edit");
    expect(question()).not.toBeInTheDocument();
    expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked");
    expect(consoleError).not.toHaveBeenCalled();
  });

  it("Leave, with the page turning clean before the router re-renders: it goes once, answered once", async () => {
    // Answering the held navigation a second time throws in React Router
    // (`Invalid blocker state transition`), which its error boundary reports
    // through console.error and turns into its error screen.
    const consoleError = vi.spyOn(console, "error");
    const view = renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    const dialog = await screen.findByRole("dialog", QUESTION);
    // Both in one batch: the clean render commits before the router's own
    // update (a transition), so it still sees the blocker as blocked.
    act(() => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Leave" }));
      view.setDirty(false);
    });
    expect(await screen.findByText("other page")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "go back" }));
    await waitFor(() => expect(where()).toBe("/edit"));
    expect(consoleError).not.toHaveBeenCalled();
  });

  it("Leave clicked twice before the router re-renders goes once, answered once", async () => {
    const consoleError = vi.spyOn(console, "error");
    renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    const leave = within(await screen.findByRole("dialog", QUESTION)).getByRole("button", {
      name: "Leave",
    });
    act(() => {
      fireEvent.click(leave);
      fireEvent.click(leave);
    });
    expect(await screen.findByText("other page")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "go back" }));
    await waitFor(() => expect(where()).toBe("/edit"));
    expect(consoleError).not.toHaveBeenCalled();
  });

  it("a clean render undone before it commits does not proceed: the question stays open", async () => {
    const view = renderAt(true);
    fireEvent.click(screen.getByRole("link", { name: "nav link" }));
    await screen.findByRole("dialog", QUESTION);
    act(() => {
      view.setDirty(false);
      view.setDirty(true);
    });
    await flushPending();
    expect(question()).toBeInTheDocument();
    expect(where()).toBe("/edit");
    expect(screen.getByTestId("blocker")).toHaveTextContent("blocked");
  });

  it("a beforeunload while dirty, then the page turns clean, navigates nowhere", async () => {
    const view = renderAt(true);
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    view.setDirty(false);
    await flushPending();
    expect(where()).toBe("/edit");
    expect(screen.getByTestId("blocker")).toHaveTextContent("unblocked");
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
