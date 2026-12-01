import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

// Issue #1342: App renders its JSX route table under a data router (one
// catch-all route), so a routed page can call useBlocker, and the table's
// paths, links, and redirects still match as they did under BrowserRouter.
// The route table is swapped for a small one with the same shapes: an
// absolute path, a redirect, and a page that blocks.
vi.mock("@/routes", async (importOriginal) => {
  const { createElement: h, Fragment } = await import("react");
  const { Link, Navigate, Route, useBlocker, useLocation } = await import("react-router-dom");
  function Blocking() {
    const blocker = useBlocker(true);
    const location = useLocation();
    return h(
      "div",
      null,
      h("p", null, `blocking page at ${location.pathname}, blocker ${blocker.state}`),
      h(Link, { to: "/elsewhere" }, "elsewhere"),
    );
  }
  return {
    // The real createAppRouter: the router App builds is under test.
    ...(await importOriginal<typeof import("@/routes")>()),
    appRouteElements: h(
      Fragment,
      null,
      h(Route, { path: "/", element: h(Navigate, { to: "/blocking", replace: true }) }),
      h(Route, { path: "/blocking", element: h(Blocking) }),
      h(Route, { path: "/elsewhere", element: h("p", null, "elsewhere page") }),
    ),
  };
});

import App from "@/App";

describe("App's data router (issue #1342)", () => {
  it("serves the JSX route table through one catch-all data route, where useBlocker works", async () => {
    render(<App />);
    // "/" redirected through the table's own <Navigate>.
    expect(
      await screen.findByText("blocking page at /blocking, blocker unblocked"),
    ).toBeInTheDocument();
    // The page's blocker holds an in-app link: the location does not change.
    fireEvent.click(screen.getByRole("link", { name: "elsewhere" }));
    expect(await screen.findByText("blocking page at /blocking, blocker blocked")).toBeInTheDocument();
    expect(screen.queryByText("elsewhere page")).not.toBeInTheDocument();
  });
});
