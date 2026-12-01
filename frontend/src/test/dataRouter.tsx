import { createContext, useContext, useState, type ReactNode } from "react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";

const RoutedChildren = createContext<ReactNode>(null);

function RenderRoutedChildren() {
  return <>{useContext(RoutedChildren)}</>;
}

/**
 * MemoryRouter's stand-in for a page that needs a data router (issue #1342:
 * the topology and template editors call `useBlocker`, which throws under a
 * plain MemoryRouter). It has the shape `createAppRouter` (routes.tsx) gives the app: one
 * catch-all route whose element renders `children`, so a test keeps its JSX
 * `<Routes>` table as written. `children` reaches the route through context,
 * so a `rerender` with new children shows them; the router itself, and the
 * location history it holds, is created once per mount.
 */
export function MemoryDataRouter({
  initialEntries,
  initialIndex,
  children,
}: {
  initialEntries?: string[];
  initialIndex?: number;
  children: ReactNode;
}) {
  const [router] = useState(() =>
    createMemoryRouter([{ path: "*", element: <RenderRoutedChildren /> }], {
      initialEntries,
      initialIndex,
    }),
  );
  return (
    <RoutedChildren.Provider value={children}>
      <RouterProvider router={router} />
    </RoutedChildren.Provider>
  );
}
