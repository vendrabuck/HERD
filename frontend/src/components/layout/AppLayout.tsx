import { Suspense, useEffect, useId, useRef, useState } from "react";
import { NavLink, Outlet, useNavigate, useLocation } from "react-router-dom";
import { useCurrentUser, useLogout } from "@/api/auth";
import { useAuthStore } from "@/stores/authStore";
import { NotificationBell } from "@/components/NotificationBell";
import { HeaderHelpLink } from "@/components/layout/HeaderHelpLink";
import { RouteErrorBoundary } from "@/components/ui/ErrorBoundary";
import { PageLoading } from "@/components/layout/PageLoading";
import { PreferencesNotice } from "@/components/layout/PreferencesNotice";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { isPlainObject, loadState } from "@/lib/loadState";
import type { User } from "@/types/auth.types";
import { APP_VERSION } from "@/lib/appVersion";
import { displayName } from "@/lib/profileEdit";
import { visibleAdminNav, visibleMainNav } from "@/lib/adminNav";
import { usePreferencesLoad } from "@/hooks/usePreferencesLoad";
import { useRouteTitle } from "@/hooks/useRouteTitle";

/** `loadState`'s predicate for the answer of `GET /auth/me`: it names the account and its role. */
const isAccount = (user: User) =>
  isPlainObject(user) && typeof user.id === "string" && typeof user.role === "string";

export function AppLayout() {
  const userQuery = useCurrentUser();
  const user = loadState(userQuery, undefined, isAccount) === "loaded" ? userQuery.data : undefined;
  const account = useAuthStore((s) => s.lastSubject);
  const logout = useLogout();
  const navigate = useNavigate();
  const location = useLocation();
  // How the Administration disclosure was opened: "hover" closes again on
  // mouse leave, "toggle" (click, Enter, Space) stays open until toggled,
  // Escape, an outside click, focus leaving it, or a route change.
  const [adminOpenedBy, setAdminOpenedBy] = useState<"hover" | "toggle" | null>(null);
  const adminOpen = adminOpenedBy !== null;
  const adminMenuId = useId();
  const adminButtonRef = useRef<HTMLButtonElement>(null);
  const adminWrapperRef = useRef<HTMLDivElement>(null);
  const mainRef = useRef<HTMLElement>(null);
  const [menuPathname, setMenuPathname] = useState(location.pathname);
  if (menuPathname !== location.pathname) {
    setMenuPathname(location.pathname);
    setAdminOpenedBy(null);
  }
  useRouteTitle(location.pathname);

  useEffect(() => {
    if (!adminOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!adminWrapperRef.current?.contains(e.target as Node)) setAdminOpenedBy(null);
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [adminOpen]);

  useEffect(() => {
    useAuthStore.getState().setUser(user ?? null);
  }, [user]);
  usePreferencesLoad(location.pathname);

  const handleLogout = async () => {
    // A refused logout still signs the user out: logoutUnderRefreshLock clears
    // the tokens in its `finally`, and useLogout's onSettled clears auth and the
    // cache, so resetOnSignOut sees the edge and AuthGuard redirects. Awaiting
    // mutateAsync here would make the rejected call an unhandled rejection in
    // this handler (issue #1419).
    try {
      await logout.mutateAsync();
    } catch {
      // The server call failed; the local sign-out above already happened.
    }
    // Another account's session may be this tab's by now; its page stays.
    if (!useAuthStore.getState().isAuthenticated) navigate("/login");
  };

  // Both lists are filtered by the role GET /me reported; while it is still
  // loading, or could not be read (the notice below says so), the role is unknown and every entry with a requirement stays out
  // of the DOM (issue #1402), as AdminGuard shows its pages to no unknown role.
  const mainLinks = visibleMainNav(user?.role);
  const adminLinks = visibleAdminNav(user?.role);
  const adminActive = location.pathname.startsWith("/admin");

  return (
    <div className="flex flex-col h-screen overflow-hidden bg-gray-100">
      <a
        href="#main-content"
        onClick={(e) => {
          e.preventDefault();
          mainRef.current?.focus();
        }}
        className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 focus:z-50 focus:px-3 focus:py-2 focus:rounded focus:bg-white focus:text-blue-600 focus:text-sm focus:ring-2 focus:ring-blue-500"
      >
        Skip to main content
      </a>
      <header className="flex items-center justify-between px-4 py-2 bg-gray-900 text-white shrink-0 border-b border-gray-800">
        <div className="flex items-center gap-4">
          <span className="flex items-baseline gap-1.5">
            <span className="font-bold text-lg tracking-tight">HERD</span>
            <span data-testid="app-version-header" className="text-xs text-gray-400 font-normal">
              v{APP_VERSION}
            </span>
          </span>
          <nav aria-label="Main" className="flex gap-1">
            {mainLinks.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to !== "/reservations"}
                className={({ isActive }) =>
                  `text-sm px-3 py-1 rounded transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                    isActive || (item.to === "/reservations" && location.pathname.startsWith("/reservations"))
                      ? "bg-gray-700 text-white"
                      : "text-gray-300 hover:text-white hover:bg-gray-800"
                  }`
                }
              >
                {item.label}
              </NavLink>
            ))}
            {adminLinks.length > 0 && (
              // A disclosure, not an ARIA menu (issue #1317): the button
              // toggles on click, Enter, or Space and exposes aria-expanded;
              // the entries are ordinary links reached with Tab. Hover still
              // opens it for mouse users; a click while hover-opened pins it.
              <div
                ref={adminWrapperRef}
                className="relative"
                onMouseEnter={() => setAdminOpenedBy((by) => by ?? "hover")}
                onMouseLeave={() => {
                  // A hover-open panel that holds keyboard focus is pinned, not
                  // closed: hiding it would drop focus to the body.
                  const focusInside = adminWrapperRef.current?.contains(document.activeElement) ?? false;
                  setAdminOpenedBy((by) => (by !== "hover" ? by : focusInside ? "toggle" : null));
                }}
                onKeyDown={(e) => {
                  if (e.key === "Escape" && adminOpen) {
                    e.stopPropagation();
                    setAdminOpenedBy(null);
                    adminButtonRef.current?.focus();
                  }
                }}
                onBlur={(e) => {
                  const next = e.relatedTarget as Node | null;
                  if (next && !e.currentTarget.contains(next)) setAdminOpenedBy(null);
                }}
              >
                <button
                  ref={adminButtonRef}
                  type="button"
                  aria-expanded={adminOpen}
                  aria-controls={adminMenuId}
                  onClick={() =>
                    setAdminOpenedBy((by) => (by === "hover" ? "toggle" : by ? null : "toggle"))
                  }
                  className={`text-sm px-3 py-1 rounded transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                    adminActive
                      ? "bg-gray-700 text-white"
                      : "text-gray-300 hover:text-white hover:bg-gray-800"
                  }`}
                >
                  Administration
                </button>
                <ul
                  id={adminMenuId}
                  hidden={!adminOpen}
                  className="absolute left-0 top-full bg-gray-800 rounded shadow-lg py-1 min-w-40 z-50"
                >
                  {adminLinks.map((item) => (
                    <li key={item.to}>
                      <NavLink
                        to={item.to}
                        onClick={() => setAdminOpenedBy(null)}
                        className={({ isActive }) =>
                          `block px-4 py-2 text-sm transition-colors focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500 ${
                            isActive
                              ? "bg-gray-700 text-white"
                              : "text-gray-300 hover:text-white hover:bg-gray-700"
                          }`
                        }
                      >
                        {item.label}
                      </NavLink>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </nav>
        </div>
        <div className="flex items-center gap-3">
          <HeaderHelpLink />
          <NotificationBell key={account} />
          <NavLink
            to="/settings"
            className={({ isActive }) =>
              `text-sm px-2 py-1 rounded transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                isActive
                  ? "bg-gray-700 text-white"
                  : "text-gray-300 hover:text-white hover:bg-gray-700"
              }`
            }
          >
            Settings
          </NavLink>
          {user && (
            <span className="text-sm text-gray-300" title={user.username}>
              {displayName(user)}
            </span>
          )}
          <button
            onClick={handleLogout}
            disabled={logout.isPending}
            className="text-sm text-gray-300 hover:text-white px-2 py-1 rounded hover:bg-gray-700 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500"
          >
            Logout
          </button>
        </div>
      </header>

      <ReadFailure
        key={`account ${account}`}
        what="your account"
        query={userQuery}
        isValid={isAccount}
        note="Your name and any administration pages and buttons stay hidden until it loads."
        className="shrink-0 rounded-none border-x-0 border-t-0 py-2"
      />
      <PreferencesNotice key={account} />

      <main id="main-content" ref={mainRef} tabIndex={-1} className="flex-1 overflow-hidden focus:outline-none">
        {/* Issue #2253: a page holds filters and typed text of its own, so it
            starts anew when the signed-in account changes under it. */}
        <RouteErrorBoundary key={account}>
          {/* Issue #1340: a lazy page suspends here while its chunk loads, so
              the header and navigation stay mounted; a failed load throws
              PageLoadError to the boundary above. */}
          <Suspense fallback={<PageLoading />}>
            <Outlet />
          </Suspense>
        </RouteErrorBoundary>
      </main>
    </div>
  );
}
