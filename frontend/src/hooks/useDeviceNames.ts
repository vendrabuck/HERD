import { useMemo } from "react";
import { useAllDeviceNames, useDevicesByIds } from "@/api/inventory";
import { useAuthStore } from "@/stores/authStore";
import { isAdminRole } from "@/lib/roles";
import {
  reservationDeviceLabel,
  usableName,
  type DeviceLabel,
  type DeviceNameState,
} from "@/lib/deviceLabels";
import type { DeviceNameLookup } from "@/lib/errors";
import { ownValue } from "@/lib/ownValue";
import type { Device } from "@/types/device.types";

/** What `useDeviceNames` answers for the ids it was given. */
export interface DeviceNames {
  /** What is known of one device's name. */
  state: (id: string) => DeviceNameState;
  /** The device's name, or nothing when there is none to show: the caller writes the words. */
  nameOf: DeviceNameLookup;
  /** The device's label as a reservation screen shows it (`reservationDeviceLabel`). */
  label: (id: string) => DeviceLabel;
  /** The label's text alone. */
  text: (id: string) => string;
  /** Every name known so far, from the listing and the batch read together. */
  known: ReadonlyMap<string, string>;
  /**
   * The device as the batch read answered it, which applies the visibility the
   * device's own read does: a device answered here is one the viewer may read.
   * Nothing for a device only the listing names (`readEach` asks for those too).
   */
  device: (id: string) => Device | undefined;
  /** No read for these ids is out: each is named, withheld, or failed. */
  settled: boolean;
}

export interface UseDeviceNamesOptions {
  /** `false` asks nothing; every id is then pending. */
  enabled?: boolean;
  /**
   * Names the caller already holds, used in place of the device listing (the
   * dialog takes its page's listing this way, and a dialog that must apply the
   * viewer's visibility to every id passes an empty map). Without it the hook
   * walks the listing itself (`useAllDeviceNames`, shared with every page).
   */
  names?: ReadonlyMap<string, string>;
  /**
   * The names the reservations on screen kept (`Reservation.device_names`, issue
   * #2150), by device id. `label` and `text` show one where the reads answered
   * without the device or failed; a name a read answers always wins, and
   * `state`, `nameOf`, and `known` never hold a kept one.
   */
  kept?: Readonly<Record<string, string>>;
  /**
   * The batch read asks every id, not only those the listing lacks, for a screen
   * that needs `device` of each: a name can outlive the device, or the viewer's
   * right to read it, in a listing read minutes ago.
   */
  readEach?: boolean;
}

const NO_NAMES: ReadonlyMap<string, string> = new Map();

/**
 * THE source of names for a set of device ids on a reservation screen (issue
 * #2141). For a non-admin the device listing holds only DUTs (INV-VIS-4), so it
 * leaves out their own instance devices, a switch granted to their group, and
 * any other device they may read that is not a DUT. Once the listing has
 * answered, or failed, the ids it does not name are asked in ONE batch read
 * (`POST /inventory/devices/batch`, which applies the caller's visibility with
 * no DUT filter, INV-BATCH-4), keyed on the sorted ids it lacks, so the same
 * set is asked once however often the page renders and whatever the order of
 * `ids`, and nothing is asked when the listing names every id (unless the
 * caller asks for each with `readEach`).
 */
export function useDeviceNames(
  ids: readonly string[],
  options: UseDeviceNamesOptions = {},
): DeviceNames {
  const enabled = options.enabled ?? true;
  const given = options.names;
  const kept = options.kept;
  const readEach = options.readEach ?? false;
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  const walk = useAllDeviceNames({ enabled: enabled && given === undefined });
  const base = given ?? walk.data ?? NO_NAMES;
  const baseSettled = enabled && (given !== undefined || walk.isSuccess || walk.isError);

  // The key is the sorted distinct ids, so a new array with the same ids
  // changes nothing below.
  const idsKey = [...new Set(ids)].sort().join("\n");
  const asked = useMemo(() => {
    if (!baseSettled || idsKey === "") return [];
    const distinct = idsKey.split("\n");
    return readEach ? distinct : distinct.filter((id) => usableName(base.get(id)) === undefined);
  }, [baseSettled, base, idsKey, readEach]);
  const batch = useDevicesByIds(asked);
  // A failed refresh keeps the last answer, as the Inventory tab's rows do.
  const batchData = batch.data;
  const batchFailed = batch.isError;

  return useMemo(() => {
    const askedSet = new Set(asked);
    const known = new Map<string, string>();
    // A device a read returned with a name that is empty or only white space:
    // the caller may read it, it just has no name to show.
    const returnedUnnamed = new Set<string>();
    const returned = new Map<string, Device>();
    for (const [id, name] of base) if (usableName(name) !== undefined) known.set(id, name);
    for (const d of batchData ?? []) {
      returned.set(d.id, d);
      if (usableName(d.name) !== undefined) known.set(d.id, d.name);
      else returnedUnnamed.add(d.id);
    }

    const state = (id: string): DeviceNameState => {
      const name = known.get(id);
      if (name !== undefined) return { kind: "named", name };
      if (!baseSettled) return { kind: "pending" };
      if (!askedSet.has(id)) return { kind: "failed" };
      if (returnedUnnamed.has(id)) return { kind: "unnamed" };
      if (batchData) return { kind: "withheld" };
      if (batchFailed) return { kind: "failed" };
      return { kind: "pending" };
    };
    const label = (id: string) => reservationDeviceLabel(state(id), isAdmin, kept && ownValue(kept, id));
    return {
      state,
      nameOf: (id: string) => known.get(id),
      label,
      text: (id: string) => label(id).text,
      known,
      device: (id: string) => returned.get(id),
      settled: baseSettled && (asked.length === 0 || batchData !== undefined || batchFailed),
    };
  }, [base, batchData, batchFailed, baseSettled, asked, isAdmin, kept]);
}
