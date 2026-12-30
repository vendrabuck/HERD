import type { ReactElement } from "react";
import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

const toastError = vi.hoisted(() => vi.fn());
vi.mock("react-hot-toast", () => ({ default: Object.assign(vi.fn(), { success: vi.fn(), error: toastError, dismiss: vi.fn() }) }));

import { PortsSection } from "@/components/devices/PortsSection";
import { createQueryClient } from "@/lib/createQueryClient";
import { GrantsPage } from "@/pages/admin/GrantsPage";
import { HypervisorsPage } from "@/pages/admin/HypervisorsPage";
import { LdapSyncPage } from "@/pages/admin/LdapSyncPage";
import { PurposeReviewPage } from "@/pages/admin/PurposeReviewPage";
import { TemplatesPage } from "@/pages/TemplatesPage";
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { toastText } from "../toastText";

/*
 * What a page says when the answer of its write is lost (CONVENTIONS, How a write ends):
 * the thing that may have been done and where to look, in a toast that stays. Only the
 * pages whose own tests do not quote the sentence are here.
 */

const RESOURCE = "11111111-1111-4111-8111-111111111111";
const HYPERVISOR = { id: "h1", name: "One", description: "", endpoint: "https://p:8006", hypervisor_type: "proxmox", secret_id: "s1", enabled: true, device_group_id: null };
const TEMPLATE = { id: "t1", name: "Eth", template_type: "port", category: "port", sections: [], icon: null, device_count: 0 };

const page = (items: unknown[]) => () => HttpResponse.json({ items, total: items.length, skip: 0, limit: 50 });
const press = (name: string | RegExp) => void fireEvent.click(screen.getAllByRole("button", { name })[0]);
const loaded = () => act(async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); });

/** Fills every field of the open form, whichever they are, and sends it. */
async function fillAndSend(submit: string | RegExp) {
  await loaded();
  const form = screen.queryByRole("dialog") ?? document.body;
  const fields = within(form);
  for (const box of fields.queryAllByRole<HTMLInputElement>("textbox")) {
    fireEvent.change(box, { target: { value: box.placeholder.startsWith("uuid") ? RESOURCE : "cn=a,dc=b" } });
  }
  for (const select of fields.queryAllByRole<HTMLSelectElement>("combobox")) {
    const value = [...select.options].find((option) => option.value)?.value;
    if (value && !select.value) fireEvent.change(select, { target: { value } });
  }
  fireEvent.click(fields.getAllByRole("button", { name: submit }).pop()!);
}

const PAGES: [string, () => ReactElement, () => void | Promise<void>, string][] = [
  ["Register Hypervisor", () => <HypervisorsPage />, () => { press("Register Hypervisor"); return fillAndSend("Register"); }, "the hypervisor may have been registered. Check the list"],
  ["Edit Hypervisor", () => <HypervisorsPage />, () => { press(/^Edit/); return fillAndSend(/^Save/); }, "the hypervisor may have been updated. Check the list"],
  ["Create Grant", () => <GrantsPage />, () => { press("Create Grant"); return fillAndSend("Create"); }, "the grant may have been created. Check the list"],
  ["Create mapping", () => <LdapSyncPage />, () => { press("Create mapping"); return fillAndSend("Create"); }, "the mapping may have been created. Check the list"],
  ["Sync now", () => <LdapSyncPage />, () => press("Sync now"), "a sync run may have been started. Check the runs"],
  ["Add Port", () => <PortsSection deviceId="d1" isAdmin />, () => { press(/^(\+ )?Add Port$/i); return fillAndSend(/^(Create|Add|Save)( Port)?$/); }, "the port may have been created. Check the list"],
  ["Add Multiple", () => <PortsSection deviceId="d1" isAdmin />, () => { press(/Multiple/); return fillAndSend(/^(Create|Add)/); }, "the ports may have been created. Check the list"],
  ["Classify history", () => <PurposeReviewPage />, () => press(/history/i), "the reservations may have been marked for classification. Check the list"],
  ["Duplicate a template", () => <TemplatesPage />, () => press("Duplicate template"), "the copy may have been created. Check the list"],
];

beforeEach(() => {
  toastError.mockClear();
  useAuthStore.setState({ user: { id: "a", username: "admin", email: "a@b.c", role: "admin" } as never });
  server.use(
    http.get("/api/inventory/hypervisors", page([HYPERVISOR])),
    http.get("/api/secrets/secrets", () => HttpResponse.json([{ id: "s1", name: "sec", secret_type: "basic" }])),
    http.get("/api/inventory/device-groups", page([])),
    http.get("/api/acl/grants", page([])),
    http.get("/api/auth/groups", page([{ id: "g1", name: "G", description: "" }])),
    http.get("/api/auth/admin/ldap-sync/status", () => HttpResponse.json({ auth_method: "ldap", sync_enabled: true })),
    http.get("/api/auth/admin/ldap-sync/mappings", page([])),
    http.get("/api/auth/admin/ldap-sync/runs", page([])),
    http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
    http.get("/api/cabling/connections", page([])),
    http.get("/api/inventory/templates", page([TEMPLATE])),
    http.get("/api/reservations/admin/purpose-review", page([])),
    ...(["post", "put", "patch"] as const).map((method) => http[method]("/api/*", () => HttpResponse.error())),
  );
});

it.each(PAGES)("%s", async (_what, ui, send, may) => {
  render(
    <QueryClientProvider client={createQueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>{ui()}</MemoryRouter>
    </QueryClientProvider>,
  );
  await loaded();
  await send();
  await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
  const [message, options] = toastError.mock.calls[0];
  expect(toastText(message)).toBe(`No usable answer came back, so ${may} before trying again.`);
  expect(options).toMatchObject({ duration: Infinity });
});
