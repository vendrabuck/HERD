import { Suspense } from "react";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ErrorBoundary } from "@/components/ui/ErrorBoundary";
import { PageLoadError, lazyPage } from "@/lib/lazyPage";

// Issue #1340: lazyPage turns a page's named export into a lazy component
// that the route table renders, and turns a failed chunk fetch into
// PageLoadError for the route boundary.

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

let consoleError: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  consoleError.mockRestore();
});

describe("lazyPage (issue #1340)", () => {
  it("is a React lazy component named after the page's export", () => {
    const Page = lazyPage("UsersPage", () => Promise.resolve({ UsersPage: () => <p>users</p> }));
    expect(Page.$$typeof).toBe(Symbol.for("react.lazy"));
    expect(Page.displayName).toBe("UsersPage");
  });

  it("does not fetch the page until it first renders", async () => {
    const load = vi.fn(() => Promise.resolve({ AboutPage: () => <p>about page</p> }));
    const Page = lazyPage("AboutPage", load);
    expect(load).not.toHaveBeenCalled();
    render(
      <Suspense fallback={<p>loading</p>}>
        <Page />
      </Suspense>,
    );
    expect(await screen.findByText("about page")).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("shows the Suspense fallback, then the named export, not another one", async () => {
    // The decoy export comes first, so a lookup by position renders it.
    const chunk = deferred<{ Other: () => React.JSX.Element; GrantsPage: () => React.JSX.Element }>();
    const Page = lazyPage("GrantsPage", () => chunk.promise);
    render(
      <Suspense fallback={<p>loading</p>}>
        <Page />
      </Suspense>,
    );
    expect(screen.getByText("loading")).toBeInTheDocument();
    chunk.resolve({ Other: () => <p>other export</p>, GrantsPage: () => <p>grants page</p> });
    expect(await screen.findByText("grants page")).toBeInTheDocument();
    expect(screen.queryByText("loading")).not.toBeInTheDocument();
    expect(screen.queryByText("other export")).not.toBeInTheDocument();
  });

  it("rejects with PageLoadError naming the page and keeping the fetch error as its cause", async () => {
    const fetchError = new TypeError("Failed to fetch dynamically imported module: /assets/x.js");
    const Page = lazyPage("DriversPage", () => Promise.reject(fetchError));
    let caught: unknown;
    render(
      <ErrorBoundary
        fallback={(error) => {
          caught = error;
          return <p>boundary fallback</p>;
        }}
      >
        <Suspense fallback={<p>loading</p>}>
          <Page />
        </Suspense>
      </ErrorBoundary>,
    );
    expect(await screen.findByText("boundary fallback")).toBeInTheDocument();
    expect(caught).toBeInstanceOf(PageLoadError);
    const error = caught as PageLoadError;
    expect(error.page).toBe("DriversPage");
    expect(error.name).toBe("PageLoadError");
    expect(error.cause).toBe(fetchError);
    // The message names the page only, never the browser's text.
    expect(error.message).toBe("The DriversPage page could not be loaded");
  });

  it("keeps a failed load for the life of the component: a remount throws again without refetching", async () => {
    const load = vi.fn(() => Promise.reject(new Error("offline")));
    const Page = lazyPage("UsersPage", load);
    const tree = (key: number) => (
      <ErrorBoundary key={key} fallback={<p>failed {key}</p>}>
        <Suspense fallback={<p>loading</p>}>
          <Page />
        </Suspense>
      </ErrorBoundary>
    );
    const { rerender } = render(tree(1));
    expect(await screen.findByText("failed 1")).toBeInTheDocument();
    rerender(tree(2));
    expect(await screen.findByText("failed 2")).toBeInTheDocument();
    // Why the route boundary offers Reload page and no Try again.
    expect(load).toHaveBeenCalledTimes(1);
  });
});
