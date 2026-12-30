import { http, HttpResponse } from "msw";
import { act, renderHook } from "@testing-library/react";
import { QueryClientProvider, type QueryKey } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

vi.mock("react-hot-toast", () => ({ default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), dismiss: vi.fn() }) }));

import { useCreateGrant } from "@/api/acl";
import { useSetUserRole, useUpdateUserProfile } from "@/api/admin";
import { useUpdateMyProfile } from "@/api/auth";
import { useCreateConnection, useCreateConnectionsBulk } from "@/api/connections";
import { useCreateDeviceConfigVersion } from "@/api/deviceConfig";
import { useConfirmDryRunApply, useScheduleApplyJob } from "@/api/deviceConfigJobs";
import { useCreateDeviceGroup, useUpdateDeviceGroup } from "@/api/deviceGroups";
import { useCreateDriver } from "@/api/drivers";
import { useCreateGroup, useUpdateGroup } from "@/api/groups";
import { useCreateHypervisor, useUpdateHypervisor } from "@/api/hypervisors";
import { deviceKeys, useCreateDevice, useUpdateDevice } from "@/api/inventory";
import { useCreateMapping, useStartSyncRun } from "@/api/ldapSync";
import { useCreatePort, useCreatePortsBulk } from "@/api/ports";
import {
  purposeReviewQueryKey,
  useAcceptPurposeSuggestion,
  useBackfillPurposeClassification,
  useCreateReservation,
  useDismissPurposeSuggestion,
  useRetryReservationWiring,
  useSetPurposeCategory,
  useUpdateReservation,
} from "@/api/reservations";
import { useCreateTemplate, useUpdateTemplate } from "@/api/templates";
import { useCloneTopology, useCreateTopology } from "@/api/topologies";
import { useCreateTemplateFromTopology, useInstantiateTemplate } from "@/api/topologyTemplates";
import { useSetWebhookActive } from "@/api/webhooks";
import { createQueryClient } from "@/lib/createQueryClient";
import { server } from "../mocks/server";

// After a write with no usable answer the page reads again what the write would have
// changed, whoever sent it: the hook starts the read, so no page can leave it out.

type Send = { mutateAsync: (variables: never) => Promise<unknown> };
const HOOKS: [string, () => Send, unknown, QueryKey[]][] = [
  ["useCreateGrant", useCreateGrant, {}, [["grants"]]],
  ["useSetUserRole", useSetUserRole, { userId: "u", role: "user" }, [["adminUsers"]]],
  ["useUpdateUserProfile", useUpdateUserProfile, { userId: "u", profile: {} }, [["adminUsers"]]],
  ["useUpdateMyProfile", useUpdateMyProfile, {}, [["currentUser"], ["adminUsers"]]],
  ["useCreateConnection", useCreateConnection, {}, [["connections"]]],
  ["useCreateConnectionsBulk", useCreateConnectionsBulk, [{}], [["connections"]]],
  ["useCreateDeviceConfigVersion", () => useCreateDeviceConfigVersion("d"), { config: {} }, [["devices", "d", "config-versions", "list"]]],
  ["useConfirmDryRunApply", useConfirmDryRunApply, "j", [["apply-jobs"], ["devices"]]],
  ["useScheduleApplyJob", () => useScheduleApplyJob("d"), { versionId: "v", scheduled_for: "x" }, [["devices", "d", "apply-jobs"]]],
  ["useCreateDeviceGroup", useCreateDeviceGroup, {}, [["deviceGroups"]]],
  ["useUpdateDeviceGroup", useUpdateDeviceGroup, { id: "g", data: {} }, [["deviceGroups"]]],
  ["useCreateDriver", useCreateDriver, { name: "n", connection_type: "Management", file: new File(["x"], "x.zip") }, [["drivers"]]],
  ["useCreateGroup", useCreateGroup, {}, [["groups"]]],
  ["useUpdateGroup", useUpdateGroup, { id: "g", data: {} }, [["groups"]]],
  ["useCreateHypervisor", useCreateHypervisor, {}, [["hypervisors"]]],
  ["useUpdateHypervisor", useUpdateHypervisor, { id: "h", data: {} }, [["hypervisors"]]],
  ["useCreateDevice", useCreateDevice, {}, [deviceKeys.lists()]],
  ["useUpdateDevice", useUpdateDevice, { id: "d", data: {} }, [deviceKeys.detail("d"), deviceKeys.lists()]],
  ["useCreateMapping", useCreateMapping, {}, [["ldap-sync", "mappings"]]],
  ["useStartSyncRun", useStartSyncRun, undefined, [["ldap-sync", "runs"]]],
  ["useCreatePort", useCreatePort, { deviceId: "d", data: {} }, [["ports"]]],
  ["useCreatePortsBulk", useCreatePortsBulk, { deviceId: "d", data: {} }, [["ports"]]],
  ["useCreateReservation", useCreateReservation, {}, [["reservations"]]],
  ["useUpdateReservation", useUpdateReservation, { id: "r", data: {} }, [["reservations"]]],
  ["useSetPurposeCategory", useSetPurposeCategory, { id: "r", purposeCategory: null }, [["reservations"]]],
  ["useAcceptPurposeSuggestion", useAcceptPurposeSuggestion, { id: "r", purposeCategory: null }, [purposeReviewQueryKey]],
  ["useDismissPurposeSuggestion", useDismissPurposeSuggestion, "r", [purposeReviewQueryKey]],
  ["useBackfillPurposeClassification", useBackfillPurposeClassification, undefined, [purposeReviewQueryKey]],
  ["useRetryReservationWiring", useRetryReservationWiring, "r", [["reservations", "r", "wiring-status"]]],
  ["useCreateTemplate", useCreateTemplate, {}, [["templates"]]],
  ["useUpdateTemplate", useUpdateTemplate, { id: "t", data: {} }, [["templates"]]],
  ["useCreateTopology", useCreateTopology, {}, [["topologies"]]],
  ["useCloneTopology", useCloneTopology, { id: "t", name: "n" }, [["topologies"]]],
  ["useCreateTemplateFromTopology", useCreateTemplateFromTopology, { topologyId: "t", name: "n" }, [["topology-templates"]]],
  ["useInstantiateTemplate", useInstantiateTemplate, { id: "t", name: "n", role_assignments: {} }, [["topologies"]]],
  ["useSetWebhookActive", useSetWebhookActive, { id: "w", isActive: true }, [["webhooks"]]],
];

describe("a write with no usable answer", () => {
  it.each(HOOKS)("%s reads again what it may have changed", async (_name, useHook, variables, keys) => {
    server.use(http.all("/api/*", () => new HttpResponse("Bad Gateway", { status: 502 })));
    const client = createQueryClient();
    const read = vi.spyOn(client, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(useHook, { wrapper });
    await act(async () => {
      await expect(result.current.mutateAsync(variables as never)).rejects.toMatchObject({ response: { status: 502 } });
    });
    expect(read.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey))).toEqual(
      expect.arrayContaining(keys.map((key) => JSON.stringify(key))),
    );
  });
});
