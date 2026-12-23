import { useDeviceNames } from "@/hooks/useDeviceNames";
import { useAdminReservationNames } from "@/api/reservations";
import { useSecrets } from "@/api/secrets";
import { useTopologyNames } from "@/api/topologies";
import {
  adminReservationLabel,
  secretLabel,
  topologyLabel,
  type NameLabel,
} from "@/lib/nameLabels";
import type { Grant } from "@/types/acl.types";

// No device listing: the batch read alone names a page's devices.
const NO_LISTING: ReadonlyMap<string, string> = new Map();

/**
 * The name of what each grant on the page is about (issue #2152). Each read is
 * one the page's admin may already make, with their own token, and there is at
 * most one per resource type for a page of grants, none for a type the page
 * does not show: devices from the batch read, topologies from the list's `id`
 * filter, reservations from the admin list's `id` filter, and secrets from the
 * secrets list, which holds names and never a value.
 */
export function useGrantResourceNames(
  grants: readonly Pick<Grant, "resource_type" | "resource_id">[],
): (grant: Pick<Grant, "resource_type" | "resource_id">) => NameLabel {
  const idsOf = (type: Grant["resource_type"]) =>
    grants.filter((g) => g.resource_type === type).map((g) => g.resource_id);
  const devices = useDeviceNames(idsOf("device"), { names: NO_LISTING });
  const topologies = useTopologyNames(idsOf("topology"));
  const reservations = useAdminReservationNames(idsOf("reservation"));
  const secrets = useSecrets({ enabled: idsOf("secret").length > 0 });

  return ({ resource_type, resource_id }) => {
    switch (resource_type) {
      case "device":
        return devices.label(resource_id);
      case "topology":
        return topologyLabel(resource_id, topologies);
      case "reservation":
        return adminReservationLabel(resource_id, reservations);
      case "secret":
        return secretLabel(resource_id, secrets);
    }
  };
}
