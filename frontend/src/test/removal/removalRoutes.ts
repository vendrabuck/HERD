/**
 * The removal route table (issue #1782): every place in the frontend that
 * starts a delete, a revoke, a release, a cancel, a restore, or a bulk
 * removal, with what its backend route answers. It is data the tests read:
 * `removalScan.test.ts` fails when a page or component calls a removal hook
 * that has no row here (or a row names a call that no longer exists), and
 * `removalPages.test.tsx` drives every row whose outcome it pins through the
 * real page.
 *
 * `rule` is the route's outcome rule, read from the route itself:
 *
 * - `4xx-or-503`: the shared rule (`REFUSES_WITH_4XX_OR_503`). Every 4xx is
 *   raised before the route changes anything, its only 503 is raised before
 *   it acts or comes from the gateway, and its write is one commit, so a
 *   4xx or a 503 means nothing was removed and only another failure (no
 *   answer, an unreadable one, a 500, a gateway 502 or 504) may follow a
 *   removal.
 * - `4xx-only` (`REFUSES_WITH_4XX_ONLY`): the route may answer 503 after it
 *   acted, so only a 4xx means nothing changed.
 *
 * `status` says what the caller does with that:
 *
 * - `moved`: moved to the removal outcome helpers by issue #1782 (the two
 *   apply job cancels by issue #1812, the two version restores by issue
 *   #1813), or written with them from the start (the long-running clear,
 *   issue #1943);
 * - `already`: used them before issue #1782 (its own tests pin it);
 * - `left`: not moved, for the reason `left` gives.
 */

export type OutcomeRule = "4xx-or-503" | "4xx-only";

export interface RemovalRoute {
  /** The page, component, or hook under `src/` that starts the removal. */
  caller: string;
  /** The api hook it calls. */
  hook: string;
  /** The request, as the frontend sends it through the gateway. */
  request: string;
  /** The backend route: file and handler. */
  route: string;
  rule: OutcomeRule;
  /** Why the rule holds: what the route answers before it acts, and after. */
  why: string;
  /** For a bulk action: how each row's outcome is known. */
  perRow?: string;
  /**
   * What keeps a second request from going out: while the first is out, and
   * after a success until the page shows what is stored (issue #1799, since
   * no hook waits for its read). `removalPages.test.tsx` drives the repeat
   * after a success for every row it drives.
   */
  repeatGuard: string;
  status: "moved" | "already" | "left";
  /** For a `left` row: why it was not moved. */
  left?: string;
}

const CONFIRM_WHILE_OUT =
  "ConfirmDialog: Confirm is disabled and ignores a repeat while the promise its handler returns is out, and the dialog closes when it settles, so a second request needs the row's control and Confirm again";

const CONFIRM_GUARD = `${CONFIRM_WHILE_OUT}; after a success the page's row controls are held (aria-disabled, their click ignored) until the list read after it has landed or failed, also when the page was left and opened again (useReadAfterAction)`;

const LEAVES_GUARD =
  "ConfirmDialog: Confirm is disabled and ignores a repeat while the promise its handler returns is out; after a success the page leaves for the list, so the control is gone";

const TRANSFER_GUARD =
  "TransferList renders Loading in place of its panes and arrows while either transfer request is out and, after a move the server took, until the group read after it has landed or failed (useReadAfterAction)";

const RESERVATION_ROW_GUARD =
  "the reservation is locked (useReservationLocks) from the moment its Cancel or Release is sent, from a row, the detail modal, or a bulk action: the row's and the modal's Cancel and Release are held (aria-disabled, their click ignored), its checkbox is disabled, select-all passes it over, and a bulk action skips it as already sent; a failure, or a bulk row whose answer was lost, unlocks it at once, and a success keeps it locked until every cached reservations read that shows it has landed or failed a read started after the success, or has left the cache";

const APPLY_JOB_CANCEL_GUARD =
  "the job's Cancel is held (aria-disabled, its click ignored) while a cancel of that job is out, from this panel or the dry-run review (useCancelsOut reads the mutation cache, so it also holds after the page is left and opened again)";

export const REMOVAL_ROUTES: readonly RemovalRoute[] = [
  {
    caller: "pages/admin/ConnectionsPage.tsx",
    hook: "useDeleteConnection",
    request: "DELETE /api/cabling/connections/{id}",
    route: "services/cabling/app/routes/connections.py delete_connection_endpoint",
    rule: "4xx-or-503",
    why: "401 and 403 (require_admin), 422 (id), 404 before the delete; one commit; no 503 of its own",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/DeviceGroupsPage.tsx",
    hook: "useDeleteDeviceGroup",
    request: "DELETE /api/inventory/device-groups/{id}",
    route: "services/inventory/app/routers/device_groups.py delete_device_group_endpoint",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 before the delete; one commit (delete_device_group); no 503 of its own",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/DeviceGroupDetailPage.tsx",
    hook: "useDeleteDeviceGroup",
    request: "DELETE /api/inventory/device-groups/{id}",
    route: "services/inventory/app/routers/device_groups.py delete_device_group_endpoint",
    rule: "4xx-or-503",
    why: "as on the Device Groups page",
    repeatGuard: LEAVES_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/DeviceGroupDetailPage.tsx",
    hook: "useBulkRemoveDevices",
    request: "POST /api/inventory/device-groups/{id}/devices/bulk-remove",
    route: "services/inventory/app/routers/device_groups.py bulk_remove_devices_endpoint",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 (group) before any delete; every membership is deleted in one commit (bulk_remove_devices)",
    perRow:
      "one request and one commit for every row: a 200 answers removed and not_found counts, and any failure is all rows or none",
    repeatGuard: TRANSFER_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/DeviceGroupDetailPage.tsx",
    hook: "useBulkRemoveUserGroups",
    request: "POST /api/inventory/device-groups/{id}/permissions/bulk-remove",
    route: "services/inventory/app/routers/device_groups.py bulk_remove_user_groups_endpoint",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 (group) before any delete; one commit (bulk_remove_user_groups)",
    perRow: "one request and one commit for every row, as for the devices",
    repeatGuard: TRANSFER_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/DriversPage.tsx",
    hook: "useDeleteDriver",
    request: "DELETE /api/inventory/drivers/{id}",
    route: "services/inventory/app/routers/drivers.py delete_driver_by_id",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 (get_driver), 409 (templates reference it) before any change; the package file and then the row are deleted, the row in one commit; no 503 of its own",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/GrantsPage.tsx",
    hook: "useDeleteGrant",
    request: "DELETE /api/acl/grants/{id}",
    route: "services/acl/app/routers/grants.py delete_grant_endpoint",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 before the delete; one commit (delete_grant); no 503 of its own",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/GroupsPage.tsx",
    hook: "useDeleteGroup",
    request: "DELETE /api/auth/groups/{id}",
    route: "services/auth/app/routers/groups.py delete_group_endpoint",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 before the delete; one commit (delete_group); no 503 of its own",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/GroupDetailPage.tsx",
    hook: "useBulkRemoveMembers",
    request: "POST /api/auth/groups/{id}/members/bulk-remove",
    route: "services/auth/app/routers/groups.py bulk_remove_members_endpoint",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 (group) before any delete; one commit (bulk_remove_members)",
    perRow: "one request and one commit for every row: a 200 answers removed and not_found counts",
    repeatGuard: TRANSFER_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/HypervisorsPage.tsx",
    hook: "useDeleteHypervisor",
    request: "DELETE /api/inventory/hypervisors/{id}",
    route: "services/inventory/app/routers/hypervisors.py delete_hypervisor_by_id",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404, 409 (templates reference it, a live instance on it, or another change holding it), 503 (execution cannot count its live instances) before the delete; one commit",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/admin/LdapSyncPage.tsx",
    hook: "useDeleteMapping",
    request: "DELETE /api/auth/admin/ldap-sync/mappings/{id}",
    route: "services/auth/app/routers/ldap_sync.py delete_mapping",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404 before the delete; one commit; no 503 of its own",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/TemplatesPage.tsx",
    hook: "useDeleteTemplate",
    request: "DELETE /api/inventory/templates/{id}",
    route: "services/inventory/app/routers/templates.py delete_template_by_id",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404, 409 (devices or ports reference it, a live instance of a dynamic template, or another change holding it), 503 (execution cannot count its live instances) before the delete; one commit",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/DevicePage.tsx",
    hook: "useDeleteDevice",
    request: "DELETE /api/inventory/devices/{id}",
    route: "services/inventory/app/routers/devices.py delete_device_by_id",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404, then assert_device_deletable's 409 device_in_use or device_cabled and its fail-closed 503, all before the delete; one commit",
    repeatGuard: LEAVES_GUARD,
    status: "moved",
  },
  {
    caller: "components/devices/PortsSection.tsx",
    hook: "useDeletePort",
    request: "DELETE /api/inventory/ports/{id}",
    route: "services/inventory/app/routers/ports.py delete_port_by_id",
    rule: "4xx-or-503",
    why: "401, 403, 422, 404, then assert_port_uncabled's 409 port_cabled and its fail-closed 503, all before the delete; one commit",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/InventoryPage.tsx",
    hook: "useBulkDeleteDevices",
    request: "DELETE /api/inventory/devices/{id}, once per selected device",
    route: "services/inventory/app/routers/devices.py delete_device_by_id",
    rule: "4xx-or-503",
    why: "as for the device page's delete, per request",
    perRow:
      "each id has its own request and its own settled result (Promise.allSettled): fulfilled is deleted, a refusal deleted nothing, any other failure may have deleted it",
    repeatGuard:
      "Delete Selected is disabled while the requests are out and, after a delete the server took, held until the list read after it has landed or failed (useReadAfterAction), and the handler ignores a repeat in the same task (bulkDeletingRef)",
    status: "moved",
  },
  {
    caller: "pages/TopologyPage.tsx",
    hook: "useDeleteTopology",
    request: "DELETE /api/cabling/topologies/{id}",
    route: "services/cabling/app/routes/topologies.py delete_topology",
    rule: "4xx-or-503",
    why: "401, 422, 404, 403 (not the creator or an admin), then assert_topology_deletable's 409 topology_in_use and its fail-closed 503, all before the delete; one commit",
    repeatGuard: CONFIRM_GUARD,
    status: "moved",
  },
  {
    caller: "pages/TopologyPage.tsx",
    hook: "useBulkDeleteTopologies",
    request: "DELETE /api/cabling/topologies/{id}, once per eligible selected topology",
    route: "services/cabling/app/routes/topologies.py delete_topology",
    rule: "4xx-or-503",
    why: "as for the single delete, per request",
    perRow: "each id has its own request and its own settled result (Promise.allSettled), folded by applySettled",
    repeatGuard:
      "Delete selected is disabled while the bulk request is out and, after a delete the server took, held until the list read after it has landed or failed (useReadAfterAction); the confirmation closes before it is sent",
    status: "moved",
  },
  {
    caller: "pages/ReservationsPage.tsx",
    hook: "useBulkReservationAction",
    request: "DELETE /api/reservations/{id} (cancel) or PUT /api/reservations/{id}/release, once per eligible row",
    route: "services/reservations/app/routers/reservations.py cancel_reservation_by_id and release_reservation_early",
    rule: "4xx-or-503",
    why: "401, 422, 404 (not the caller's) before the status compare-and-swap; the device release and the fork archive after the commit are best effort and raise nothing; no 503 of its own",
    perRow: "each id has its own request and its own settled result (Promise.allSettled), folded by applySettled",
    repeatGuard: `the bulk buttons are disabled while the bulk request is out, and the confirmation closes before it is sent; ${RESERVATION_ROW_GUARD}`,
    status: "moved",
  },
  {
    caller: "pages/ReservationsPage.tsx",
    hook: "useCancelReservation",
    request: "DELETE /api/reservations/{id}",
    route: "services/reservations/app/routers/reservations.py cancel_reservation_by_id",
    rule: "4xx-or-503",
    why: "as for the bulk cancel; a cancel of a finished reservation answers 204 and changes nothing",
    repeatGuard: `the row's Cancel opens a confirmation; ${RESERVATION_ROW_GUARD}`,
    status: "moved",
  },
  {
    caller: "pages/ReservationsPage.tsx",
    hook: "useReleaseReservation",
    request: "PUT /api/reservations/{id}/release",
    route: "services/reservations/app/routers/reservations.py release_reservation_early",
    rule: "4xx-or-503",
    why: "as for the bulk release; a release of a reservation that is not ACTIVE answers 200 and changes nothing",
    repeatGuard: RESERVATION_ROW_GUARD,
    status: "moved",
  },
  {
    caller: "components/reservations/ReservationDetailModal.tsx",
    hook: "useCancelReservation",
    request: "DELETE /api/reservations/{id}",
    route: "services/reservations/app/routers/reservations.py cancel_reservation_by_id",
    rule: "4xx-or-503",
    why: "as on the Reservations page; the hook shows the outcome, so the modal shows what the page shows",
    repeatGuard: `the modal's Cancel opens a confirmation, and the modal closes on a success; ${RESERVATION_ROW_GUARD}`,
    status: "moved",
  },
  {
    caller: "components/reservations/ReservationDetailModal.tsx",
    hook: "useReleaseReservation",
    request: "PUT /api/reservations/{id}/release",
    route: "services/reservations/app/routers/reservations.py release_reservation_early",
    rule: "4xx-or-503",
    why: "as on the Reservations page; the hook shows the outcome",
    repeatGuard: `the modal closes on a success; ${RESERVATION_ROW_GUARD}`,
    status: "moved",
  },
  {
    caller: "components/reservations/LongRunningSection.tsx",
    hook: "useClearLongRunning",
    request: "DELETE /api/reservations/{id}/long-running",
    route: "services/reservations/app/routers/reservations.py clear_reservation_long_running",
    rule: "4xx-or-503",
    why: "401 and 422 before its one conditional UPDATE and commit, and a 404 (not the caller's) or 409 (not PENDING or ACTIVE) after it only when the UPDATE changed nothing; no 503 of its own; a clear of an undeclared reservation answers 200 and changes nothing",
    repeatGuard:
      "Save and Clear are disabled while a declare or clear is out; the answer is written into the reservation's own cache entry before the clear settles, so the detail modal shows it undeclared and offers no Clear",
    status: "moved",
  },
  {
    caller: "hooks/useForkVersionPreview.ts",
    hook: "useRestoreForkVersion",
    request: "POST /api/reservations/{id}/fork/versions/{versionId}/restore",
    route: "services/reservations/app/routers/reservations.py restore_reservation_fork_version",
    rule: "4xx-only",
    why: "404 and 409 (not ACTIVE) before it calls cabling, and cabling's 404 and 409 are relayed before it restores; but a cabling 5xx (it may have committed), a transport failure after cabling acted, and an unreadable cabling 2xx all answer 503",
    repeatGuard:
      "the panel's Restore opens a confirmation; useForkVersionPreview's restoreVersion is the one caller and a restore of an already restored draft answers 200",
    status: "moved",
  },
  {
    caller: "pages/admin/WebhooksPage.tsx",
    hook: "useDeleteWebhook",
    request: "DELETE /api/v1/webhooks/{id}",
    route: "services/integration/app/routers/webhooks.py delete_webhook",
    rule: "4xx-or-503",
    why: "INTEG-HOOK-25 and INTEG-UI-6 (the Webhooks page's own tests pin it)",
    repeatGuard: CONFIRM_GUARD,
    status: "already",
  },
  {
    caller: "pages/admin/ApiTokensPage.tsx",
    hook: "useRevokeApiToken",
    request: "DELETE /api/auth/tokens/{id}",
    route: "services/auth/app/routers/tokens.py delete_token",
    rule: "4xx-or-503",
    why: "IAM-APITOK-7 (the API Tokens page's own tests pin it)",
    repeatGuard: CONFIRM_GUARD,
    status: "already",
  },
  {
    caller: "pages/admin/SecretsPage.tsx",
    hook: "useDeleteSecret",
    request: "DELETE /api/secrets/secrets/{id}",
    route: "services/secrets/app/routers/secrets.py delete_secret",
    rule: "4xx-or-503",
    why: "OPS-SECRET-28 (the Secrets page's own tests pin it)",
    repeatGuard: CONFIRM_GUARD,
    status: "already",
  },
  {
    caller: "pages/TopologyTemplatesPage.tsx",
    hook: "useDeleteTopologyTemplate",
    request: "DELETE /api/cabling/templates/{id}",
    route: "services/cabling/app/routes/templates.py delete_template",
    rule: "4xx-or-503",
    why: "TOPO-UI-34 (TopologyTemplatesPage.delete.test.tsx pins it)",
    repeatGuard: CONFIRM_GUARD,
    status: "already",
  },
  {
    caller: "components/NotificationBell.tsx",
    hook: "useDeleteNotification",
    request: "DELETE /api/notifications/notifications/{id}",
    route: "services/notifications/app/routers/notifications.py delete_notification",
    rule: "4xx-or-503",
    why: "INTEG-UI-10 (NotificationBell.test.tsx pins it)",
    repeatGuard: "the row's Delete ignores a repeat from the moment it is sent (deletingRef)",
    status: "already",
  },
  {
    caller: "pages/TopologyEditorPage.tsx",
    hook: "useRestoreVersion",
    request: "POST /api/cabling/topologies/{id}/versions/{versionId}/restore",
    route: "services/cabling/app/routes/versions.py restore_version",
    rule: "4xx-or-503",
    why: "401, 403, 404, 409 (active reservations), 422 before the write; one commit. After any other failure the editor reads the topology and the version again and says what is stored (issue #1813, TOPO-UI-11)",
    repeatGuard: "the restore dialog's confirm is disabled while the restore is out, and restoreLoadingRef ignores a repeat",
    status: "moved",
  },
  {
    caller: "components/device-config/DeviceConfigSection.tsx",
    hook: "useRestoreDeviceConfigVersion",
    request: "POST /api/inventory/devices/{id}/config-versions/{versionId}/restore",
    route: "services/inventory/app/routers/device_configs.py restore_config_version",
    rule: "4xx-or-503",
    why: "403, 404, 409 (another user's active reservation), 422 (schema), and the fail-closed 503 before the new version is written (issue #1813, CFG-UI-4)",
    repeatGuard: CONFIRM_WHILE_OUT,
    status: "moved",
  },
  {
    caller: "components/device-config/ApplyJobsPanel.tsx",
    hook: "useCancelApplyJob",
    request: "DELETE /api/inventory/apply-jobs/{id}",
    route: "services/inventory/app/routers/apply_jobs.py cancel_apply_job",
    rule: "4xx-or-503",
    why: "401, 422 (id), 404, 403, and 409 (not pending) before the compare-and-swap; the swap commits before the answer, and a 409 or 404 after it only when the swap changed nothing (CFG-STATE-4); no 503 of its own. Its 409 for a job already cancelled is read as done, not as a refusal (isAlreadyCancelled)",
    repeatGuard: `${APPLY_JOB_CANCEL_GUARD}; a 204, or the 409 for a job already cancelled (read as done), shows the job cancelled in every cached copy that holds it before the mutation settles, so the row no longer offers Cancel, whether or not the read after it lands`,
    status: "moved",
  },
  {
    caller: "components/reservations/AIApplyConfirmModal.tsx",
    hook: "useCancelApplyJobById",
    request: "DELETE /api/inventory/apply-jobs/{id}",
    route: "services/inventory/app/routers/apply_jobs.py cancel_apply_job",
    rule: "4xx-or-503",
    why: "as for the apply jobs panel",
    repeatGuard:
      "Cancel dry-run is disabled unless the job reads pending (or has not been read yet), and held (aria-disabled, its click ignored) while a cancel of the job is out, from the review or the panel (useCancelsOut, and isCancelOut at the click); a 204, or the 409 for a job already cancelled (read as done), shows the job cancelled before the mutation settles, so it stays disabled, and the review closes",
    status: "moved",
  },
];
