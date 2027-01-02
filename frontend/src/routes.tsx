// Route table lifted out of App.tsx so tests can inspect it via
// createRoutesFromElements (issue #551); this JSX-constant shape is an
// interim bridge, not a pattern to copy for other element trees.
import type { ReactNode } from "react";
import { createBrowserRouter, Navigate, Outlet, Route } from "react-router-dom";
import { LoginPage } from "@/pages/LoginPage";
import { OidcCompletePage } from "@/pages/OidcCompletePage";
import { RegisterPage } from "@/pages/RegisterPage";
import { ConfigPage } from "@/pages/ConfigPage";
import { AppLayout } from "@/components/layout/AppLayout";
import { AuthGuard, GuestGuard, AdminGuard } from "@/components/guards";
import { SSO_COMPLETE_PATH } from "@/lib/sso";
import { lazyPage } from "@/lib/lazyPage";

// Issue #1340: every page under AppLayout is left out of the entry chunk and
// fetched on the first visit to its route. AppLayout's Suspense shows the
// loading state meanwhile (the header and navigation stay), and its route
// boundary shows the reload state when the fetch fails. The pages outside the
// layout (sign-in, registration, the SSO return, first-startup config) stay in
// the entry chunk, so a signed-out visitor's first page needs no second fetch.
// The editor chunk carries @xyflow/react. tooling/bundleBudget.ts fails the
// build when one of these is back in what the entry loads.
const InventoryPage = lazyPage("InventoryPage", () => import("@/pages/InventoryPage"));
const DevicePage = lazyPage("DevicePage", () => import("@/pages/DevicePage"));
const TemplatesPage = lazyPage("TemplatesPage", () => import("@/pages/TemplatesPage"));
const TemplateEditorPage = lazyPage("TemplateEditorPage", () => import("@/pages/TemplateEditorPage"));
const TopologyPage = lazyPage("TopologyPage", () => import("@/pages/TopologyPage"));
const TopologyTemplatesPage = lazyPage(
  "TopologyTemplatesPage",
  () => import("@/pages/TopologyTemplatesPage"),
);
const TopologyEditorPage = lazyPage("TopologyEditorPage", () => import("@/pages/TopologyEditorPage"));
const ReservationCalendarPage = lazyPage(
  "ReservationCalendarPage",
  () => import("@/pages/ReservationCalendarPage"),
);
const ReservationsPage = lazyPage("ReservationsPage", () => import("@/pages/ReservationsPage"));
const SettingsPage = lazyPage("SettingsPage", () => import("@/pages/SettingsPage"));
const ReportingPage = lazyPage("ReportingPage", () => import("@/pages/ReportingPage"));
const AddDevicePage = lazyPage("AddDevicePage", () => import("@/pages/admin/AddDevicePage"));
const CreateWithAIPage = lazyPage("CreateWithAIPage", () => import("@/pages/admin/CreateWithAIPage"));
const UsersPage = lazyPage("UsersPage", () => import("@/pages/admin/UsersPage"));
const GroupsPage = lazyPage("GroupsPage", () => import("@/pages/admin/GroupsPage"));
const GroupDetailPage = lazyPage("GroupDetailPage", () => import("@/pages/admin/GroupDetailPage"));
const DeviceGroupsPage = lazyPage("DeviceGroupsPage", () => import("@/pages/admin/DeviceGroupsPage"));
const DeviceGroupDetailPage = lazyPage(
  "DeviceGroupDetailPage",
  () => import("@/pages/admin/DeviceGroupDetailPage"),
);
const DriversPage = lazyPage("DriversPage", () => import("@/pages/admin/DriversPage"));
const HypervisorsPage = lazyPage("HypervisorsPage", () => import("@/pages/admin/HypervisorsPage"));
const ConnectionsPage = lazyPage("ConnectionsPage", () => import("@/pages/admin/ConnectionsPage"));
const GrantsPage = lazyPage("GrantsPage", () => import("@/pages/admin/GrantsPage"));
const LdapSyncPage = lazyPage("LdapSyncPage", () => import("@/pages/admin/LdapSyncPage"));
const PurposeReviewPage = lazyPage("PurposeReviewPage", () => import("@/pages/admin/PurposeReviewPage"));
const ApiTokensPage = lazyPage("ApiTokensPage", () => import("@/pages/admin/ApiTokensPage"));
const WebhooksPage = lazyPage("WebhooksPage", () => import("@/pages/admin/WebhooksPage"));
const SecretsPage = lazyPage("SecretsPage", () => import("@/pages/admin/SecretsPage"));
const AboutPage = lazyPage("AboutPage", () => import("@/pages/admin/AboutPage"));

export const appRouteElements = (
  <>
    <Route path="/" element={<Navigate to="/login" replace />} />
    <Route path="/config" element={<ConfigPage />} />
    <Route
      path="/login"
      element={
        <GuestGuard>
          <LoginPage />
        </GuestGuard>
      }
    />
    <Route
      path={SSO_COMPLETE_PATH}
      element={
        <GuestGuard>
          <OidcCompletePage />
        </GuestGuard>
      }
    />
    <Route
      path="/register"
      element={
        <GuestGuard>
          <RegisterPage />
        </GuestGuard>
      }
    />
    <Route
      element={
        <AuthGuard>
          <AppLayout />
        </AuthGuard>
      }
    >
      <Route path="/inventory" element={<InventoryPage />} />
      <Route path="/inventory/:id" element={<DevicePage />} />
      <Route path="/templates" element={<TemplatesPage />} />
      <Route path="/templates/new" element={<TemplateEditorPage />} />
      <Route path="/templates/:id" element={<TemplateEditorPage />} />
      <Route path="/topology" element={<TopologyPage />} />
      <Route path="/topology-templates" element={<TopologyTemplatesPage />} />
      <Route path="/topology/:id" element={<TopologyEditorPage />} />
      {/* The fork of a reservation that names no topology (`forkEditorPath`). */}
      <Route path="/topology/reservation" element={<TopologyEditorPage />} />
      <Route path="/reservations/calendar" element={<ReservationCalendarPage />} />
      <Route path="/reservations" element={<ReservationsPage />} />
      <Route path="/settings" element={<SettingsPage />} />
      <Route path="/admin" element={<Navigate to="/admin/add-device" replace />} />
      <Route
        element={
          <AdminGuard>
            <Outlet />
          </AdminGuard>
        }
      >
        <Route path="/reporting" element={<ReportingPage />} />
        <Route path="/admin/add-device" element={<AddDevicePage />} />
        <Route path="/admin/create-with-ai" element={<CreateWithAIPage />} />
        <Route path="/admin/users" element={<UsersPage />} />
        <Route path="/admin/groups" element={<GroupsPage />} />
        <Route path="/admin/groups/new" element={<GroupDetailPage />} />
        <Route path="/admin/groups/:id" element={<GroupDetailPage />} />
        <Route path="/admin/device-groups" element={<DeviceGroupsPage />} />
        <Route path="/admin/device-groups/new" element={<DeviceGroupDetailPage />} />
        <Route path="/admin/device-groups/:id" element={<DeviceGroupDetailPage />} />
        <Route path="/admin/connections" element={<ConnectionsPage />} />
        <Route path="/admin/drivers" element={<DriversPage />} />
        <Route path="/admin/grants" element={<GrantsPage />} />
        <Route path="/admin/hypervisors" element={<HypervisorsPage />} />
        <Route path="/admin/ldap-sync" element={<LdapSyncPage />} />
        <Route path="/admin/purpose-review" element={<PurposeReviewPage />} />
        <Route path="/admin/api-tokens" element={<ApiTokensPage />} />
        <Route path="/admin/webhooks" element={<WebhooksPage />} />
        <Route path="/admin/secrets" element={<SecretsPage />} />
        <Route path="/admin/about" element={<AboutPage />} />
      </Route>
    </Route>
    <Route path="/dashboard" element={<Navigate to="/topology" replace />} />
    <Route path="*" element={<Navigate to="/topology" replace />} />
  </>
);

/**
 * The app's data router (issue #1342), so a page can ask before an in-app
 * navigation discards unsaved edits (`useBlocker` works only under one). The
 * migration is deliberately minimal: ONE catch-all route whose element is
 * `shell` (App.tsx passes the root boundary, the toaster, and a descendant
 * `<Routes>` holding `appRouteElements` above), so every path, guard, and
 * redirect is still matched by that JSX table, unchanged. No loaders,
 * actions, route error elements, or `<ScrollRestoration>` (BrowserRouter had
 * none either; the shell's ErrorBoundary still catches first). Route objects
 * belong to #1340 and #1344. Declared here so every route declaration stays
 * in this file (tests/unit/test_smoke_route_coverage.py).
 */
export function createAppRouter(shell: ReactNode) {
  return createBrowserRouter([{ path: "*", element: shell }]);
}
