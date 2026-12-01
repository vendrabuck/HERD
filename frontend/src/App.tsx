import { RouterProvider, Routes } from "react-router-dom";
import { Toaster } from "react-hot-toast";
import { ErrorBoundary } from "@/components/ui/ErrorBoundary";
import { appRouteElements, createAppRouter } from "@/routes";

// The whole app as one element: the root boundary, the toaster, and the JSX
// route table, unchanged since it lived under <BrowserRouter>. Issue #1342:
// it is the element of the data router's one catch-all route
// (`createAppRouter`), so the editors can call `useBlocker`.
function AppShell() {
  return (
    <ErrorBoundary>
      <Toaster position="bottom-center" />
      <Routes>{appRouteElements}</Routes>
    </ErrorBoundary>
  );
}

const router = createAppRouter(<AppShell />);

export default function App() {
  return <RouterProvider router={router} />;
}
