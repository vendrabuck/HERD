import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { http, HttpResponse } from "msw";
import { describe, it, expect, vi, beforeEach } from "vitest";

import { server } from "../mocks/server";

// The scheduled-applies panel has its own data hooks and tests; stub it so this
// file exercises only the version-history surface of DeviceConfigSection.
vi.mock("@/components/device-config/ApplyJobsPanel", () => ({
  ApplyJobsPanel: () => <div data-testid="apply-jobs-panel" />,
}));

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (m: string) => toastSuccess(m),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: vi.fn(),
  },
}));

import {
  CONFIG_RESTORE_ANSWER_LOST_TEXT,
  CURRENT_VERSION_TITLE,
  DeviceConfigSection,
} from "@/components/device-config/DeviceConfigSection";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { useAuthStore } from "@/stores/authStore";
import { toastText } from "../toastText";
import type { DeviceConfigVersion } from "@/api/deviceConfig";

const DEVICE_ID = "device-1";
const VERSIONS_URL = `/api/inventory/devices/${DEVICE_ID}/config-versions`;

function makeVersion(overrides: Partial<DeviceConfigVersion> = {}): DeviceConfigVersion {
  return {
    id: "ver-1",
    device_id: DEVICE_ID,
    version_number: 1,
    connection_type: "ssh",
    description: "initial",
    created_by: "abcdef0123456789",
    author_name: "alice",
    created_at: "2026-02-20T12:00:00Z",
    restored_from_id: null,
    last_apply_run_id: null,
    ...overrides,
  };
}

function renderWithProviders(ui: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return { ...render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>), client };
}

describe("DeviceConfigSection", () => {
  beforeEach(() => {
    useAuthStore.setState({ user: null } as never);
    toastSuccess.mockClear();
    toastError.mockClear();
  });

  it("shows the empty state when the device has no config versions", async () => {
    server.use(
      http.get(VERSIONS_URL, () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 })),
    );

    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    expect(await screen.findByText("No config versions yet.")).toBeInTheDocument();
    expect(screen.getByText("0 versions")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("renders an error message when the versions request fails", async () => {
    server.use(
      http.get(VERSIONS_URL, () => new HttpResponse(null, { status: 500 })),
    );

    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    // The shared load error (issue #1590), and never the empty text with it.
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load config versions. The server answered with HTTP 500.",
    );
    expect(screen.queryByText("No config versions yet.")).not.toBeInTheDocument();
  });

  it("lists every version past one page, walking the pages in order (issue #1590)", async () => {
    // 501 versions, newest first: the walker asks for 500, then the last one.
    const all = Array.from({ length: 501 }, (_, i) =>
      makeVersion({ id: `ver-${501 - i}`, version_number: 501 - i }),
    );
    const asked: string[] = [];
    server.use(
      http.get(VERSIONS_URL, ({ request }) => {
        const url = new URL(request.url);
        const skip = Number(url.searchParams.get("skip"));
        const limit = Number(url.searchParams.get("limit"));
        asked.push(`${skip}:${limit}`);
        return HttpResponse.json({ items: all.slice(skip, skip + limit), total: all.length, skip, limit });
      }),
    );

    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    expect(await screen.findByText("v1")).toBeInTheDocument();
    expect(screen.getByText("v501")).toBeInTheDocument();
    expect(screen.getByText("501 versions")).toBeInTheDocument();
    // Header row plus one row per version.
    expect(screen.getAllByRole("row")).toHaveLength(502);
    expect(asked).toEqual(["0:500", "500:500"]);
  });

  it("a version saved between two page reads is listed once, not twice", async () => {
    // Page 1 reads v501 to v2; v502 is saved; page 2 (skip 500) starts at v2 again.
    let saved = false;
    server.use(
      http.get(VERSIONS_URL, ({ request }) => {
        const url = new URL(request.url);
        const skip = Number(url.searchParams.get("skip"));
        const limit = Number(url.searchParams.get("limit"));
        const count = saved ? 502 : 501;
        const all = Array.from({ length: count }, (_, i) =>
          makeVersion({ id: `ver-${count - i}`, version_number: count - i }),
        );
        const body = { items: all.slice(skip, skip + limit), total: count, skip, limit };
        saved = true;
        return HttpResponse.json(body);
      }),
    );

    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    expect(await screen.findByText("v1")).toBeInTheDocument();
    expect(screen.getAllByText("v2")).toHaveLength(1);
    expect(screen.getByText("501 versions")).toBeInTheDocument();
    expect(screen.getAllByRole("row")).toHaveLength(502);
  });

  it("a failed second page shows the load error, never the first page alone (issue #1590)", async () => {
    const first = Array.from({ length: 500 }, (_, i) =>
      makeVersion({ id: `ver-${501 - i}`, version_number: 501 - i }),
    );
    server.use(
      http.get(VERSIONS_URL, ({ request }) => {
        const skip = Number(new URL(request.url).searchParams.get("skip"));
        if (skip === 0) return HttpResponse.json({ items: first, total: 501, skip: 0, limit: 500 });
        return HttpResponse.json({ detail: "inventory is restarting" }, { status: 503 });
      }),
    );

    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load config versions. inventory is restarting",
    );
    expect(screen.queryByText("v501")).not.toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("a failed refresh keeps the rows under a refresh notice, with no alert", async () => {
    server.use(
      http.get(VERSIONS_URL, () =>
        HttpResponse.json({ items: [makeVersion()], total: 1, skip: 0, limit: 500 }),
      ),
    );
    const { client } = renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
    expect(await screen.findByText("v1")).toBeInTheDocument();

    server.use(
      http.get(VERSIONS_URL, () => HttpResponse.json({ detail: "inventory is restarting" }, { status: 503 })),
    );
    await client.invalidateQueries({ queryKey: ["devices"] });

    expect(await screen.findByRole("status")).toHaveTextContent(
      "Could not refresh config versions. inventory is restarting",
    );
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(screen.getByText("1 version")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("renders a populated version table with author and singular count", async () => {
    server.use(
      http.get(VERSIONS_URL, () =>
        HttpResponse.json({
          items: [makeVersion({ version_number: 3, author_name: "alice", description: "tuned" })],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );

    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    expect(await screen.findByText("v3")).toBeInTheDocument();
    expect(screen.getByText("alice")).toBeInTheDocument();
    expect(screen.getByText("tuned")).toBeInTheDocument();
    // total === 1 takes the singular branch.
    expect(screen.getByText("1 version")).toBeInTheDocument();
  });

  it("keeps Compare disabled until exactly two versions are selected", async () => {
    server.use(
      http.get(VERSIONS_URL, () =>
        HttpResponse.json({
          items: [
            makeVersion({ id: "ver-1", version_number: 1 }),
            makeVersion({ id: "ver-2", version_number: 2 }),
          ],
          total: 2,
          skip: 0,
          limit: 50,
        }),
      ),
    );

    const user = userEvent.setup();
    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    await screen.findByText("v1");
    const compareButton = screen.getByRole("button", { name: "Compare" });
    expect(compareButton).toBeDisabled();

    await user.click(screen.getByLabelText("Compare v1"));
    expect(compareButton).toBeDisabled();

    await user.click(screen.getByLabelText("Compare v2"));
    expect(compareButton).toBeEnabled();
  });

  it("surfaces a JSON parse error in the create modal without calling the API", async () => {
    let createCalled = false;
    server.use(
      http.get(VERSIONS_URL, () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 })),
      http.post(VERSIONS_URL, () => {
        createCalled = true;
        return HttpResponse.json(makeVersion());
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    await screen.findByText("No config versions yet.");
    await user.click(screen.getByRole("button", { name: "New version" }));

    const textarea = await screen.findByLabelText("Config (JSON)");
    await user.type(textarea, "not json");
    await user.click(screen.getByRole("button", { name: "Save" }));

    // Invalid JSON short-circuits before the mutation fires.
    expect(createCalled).toBe(false);
    expect(toastSuccess).not.toHaveBeenCalled();
    // An error string from JSON.parse is rendered in the modal.
    await waitFor(() => {
      const dialog = screen.getByRole("dialog");
      expect(within(dialog).getByText(/.+/, { selector: "p.text-red-600" })).toBeInTheDocument();
    });
  });

  it("creates a new version with parsed JSON and shows a success toast", async () => {
    let receivedBody: { config?: Record<string, unknown>; description?: string } | undefined;
    server.use(
      http.get(VERSIONS_URL, () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 })),
      http.post(VERSIONS_URL, async ({ request }) => {
        receivedBody = (await request.json()) as typeof receivedBody;
        return HttpResponse.json({ ...makeVersion(), config: { vlan: 100 } });
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);

    await screen.findByText("No config versions yet.");
    await user.click(screen.getByRole("button", { name: "New version" }));

    const textarea = await screen.findByLabelText("Config (JSON)");
    await user.type(textarea, '{{"vlan": 100}');
    await user.type(screen.getByLabelText("Description (optional)"), "first cut");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Config version created"));
    expect(receivedBody).toEqual({ config: { vlan: 100 }, description: "first cut" });
  });

  it("a created version refreshes the whole list through the real create hook", async () => {
    // The walked list's key must sit under the "list" prefix that create invalidates.
    const asked: string[] = [];
    let saved = false;
    server.use(
      http.get(VERSIONS_URL, ({ request }) => {
        const url = new URL(request.url);
        asked.push(`${url.searchParams.get("skip")}:${url.searchParams.get("limit")}`);
        const items = saved
          ? [makeVersion({ id: "ver-2", version_number: 2 }), makeVersion()]
          : [makeVersion()];
        return HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 });
      }),
      http.post(VERSIONS_URL, () => {
        saved = true;
        return HttpResponse.json({ ...makeVersion({ id: "ver-2", version_number: 2 }), config: {} });
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
    expect(await screen.findByText("1 version")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "New version" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("2 versions")).toBeInTheDocument();
    expect(screen.getByText("v2")).toBeInTheDocument();
    expect(asked).toEqual(["0:500", "0:500"]);
  });

  it("shows a create refusal's string detail and a validation list as text (#1314)", async () => {
    let calls = 0;
    server.use(
      http.get(VERSIONS_URL, () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 })),
      http.post(VERSIONS_URL, () => {
        calls += 1;
        return calls === 1
          ? HttpResponse.json({ detail: "config does not match the schema" }, { status: 422 })
          : HttpResponse.json(
              { detail: [{ loc: ["body", "config"], msg: "bad", type: "dict_type" }] },
              { status: 422 },
            );
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
    await screen.findByText("No config versions yet.");
    await user.click(screen.getByRole("button", { name: "New version" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("config does not match the schema")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("config: bad")).toBeInTheDocument();
  });

  it("shows fixed text, never the transport message, when a create fails without a string detail", async () => {
    server.use(
      http.get(VERSIONS_URL, () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 })),
      http.post(VERSIONS_URL, () => HttpResponse.json({ error: "internal" }, { status: 500 })),
    );
    const user = userEvent.setup();
    renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
    await screen.findByText("No config versions yet.");
    await user.click(screen.getByRole("button", { name: "New version" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("No usable answer came back, so the config version may have been saved. Check the versions before trying again."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/status code/)).not.toBeInTheDocument();
  });

  describe("Apply dialog and Restore refusals (issue #1098)", () => {
    const VERSION_URL = `${VERSIONS_URL}/ver-1`;
    const GATE_MESSAGE =
      "This device's driver implements the Layer 3 Switch contract, which has no configure " +
      "method, so a config apply cannot run. Config versions on this device store intent only.";
    const GATE_DETAIL = {
      error: "driver_cannot_configure",
      connection_type: "Layer 3 Switch",
      driver: "frr_l3",
      message: GATE_MESSAGE,
    };
    const FORBIDDEN =
      "manage grant required on this device for an immediate apply " +
      "(a reservation owner can schedule the apply instead)";

    function oneVersion() {
      server.use(
        http.get(VERSIONS_URL, () =>
          HttpResponse.json({ items: [makeVersion()], total: 1, skip: 0, limit: 50 }),
        ),
      );
    }

    async function openApplyDialog() {
      const user = userEvent.setup();
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v1");
      await user.click(screen.getByRole("button", { name: "Apply" }));
      // Each Modal names itself from its own title (issue #1318), so the
      // dialog is found by its accessible name even with several mounted.
      const dialog = await screen.findByRole("dialog", { name: "Apply config to device" });
      return { user, dialog };
    }

    async function confirmRestore() {
      const user = userEvent.setup();
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v1");
      const row = screen.getByText("v1").closest("tr") as HTMLElement;
      await user.click(within(row).getByRole("button", { name: "Restore" }));
      const heading = await screen.findByRole("heading", { name: "Restore this version?" });
      const dialog = heading.closest("dialog") as HTMLElement;
      await user.click(within(dialog).getByRole("button", { name: "Restore" }));
    }

    it("applies now and shows the run id on success", async () => {
      oneVersion();
      let applied = false;
      server.use(
        http.post(`${VERSION_URL}/apply`, () => {
          applied = true;
          return HttpResponse.json({
            version_id: "ver-1",
            run_id: "run-12345678-abcd",
            status: "success",
            error: null,
          });
        }),
      );
      const { user, dialog } = await openApplyDialog();
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Applied (run run-1234)"));
      expect(applied).toBe(true);
      expect(toastError).not.toHaveBeenCalled();
    });

    it("shows the stored error for a failed apply answer", async () => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/apply`, () =>
          HttpResponse.json({
            version_id: "ver-1",
            run_id: null,
            status: "failed",
            error: "execution service unreachable (ConnectError)",
          }),
        ),
      );
      const { user, dialog } = await openApplyDialog();
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith(
          "Apply failed: execution service unreachable (ConnectError)",
        ),
      );
    });

    it.each([
      ["timeout", "timed out after 30s", "Apply failed: timed out after 30s"],
      [
        "unknown",
        "it is not known whether the configuration was applied",
        "Apply not confirmed: it is not known whether the configuration was applied",
      ],
    ])("never says Applied for an apply that ended %s", async (status, error, text) => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/apply`, () =>
          HttpResponse.json({ version_id: "ver-1", run_id: null, status, error }),
        ),
      );
      const { user, dialog } = await openApplyDialog();
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
      expect(toastSuccess).not.toHaveBeenCalled();
    });

    it("shows the driver gate's sentence when Apply now is refused with 409", async () => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/apply`, () =>
          HttpResponse.json({ detail: GATE_DETAIL }, { status: 409 }),
        ),
      );
      const { user, dialog } = await openApplyDialog();
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith(GATE_MESSAGE + " (driver: frr_l3)"),
      );
      // A refusal keeps the dialog open so the user can schedule or cancel.
      const heading = screen.getByRole("heading", { name: "Apply config to device" });
      expect((heading.closest("dialog") as HTMLDialogElement).open).toBe(true);
    });

    it("shows the server's sentence when Apply now is refused with 403", async () => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/apply`, () =>
          HttpResponse.json({ detail: FORBIDDEN }, { status: 403 }),
        ),
      );
      const { user, dialog } = await openApplyDialog();
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(FORBIDDEN));
    });

    it("schedules at the chosen time and sends it as ISO", async () => {
      oneVersion();
      let body: { scheduled_for?: string } | undefined;
      server.use(
        http.post(`${VERSION_URL}/schedule`, async ({ request }) => {
          body = (await request.json()) as typeof body;
          return HttpResponse.json({ id: "job-1" });
        }),
      );
      const { user, dialog } = await openApplyDialog();
      await user.type(within(dialog).getByLabelText("Schedule for (optional)"), "2030-01-02T03:04");
      await user.click(within(dialog).getByRole("button", { name: "Schedule" }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Scheduled"));
      expect(body?.scheduled_for).toBe(new Date("2030-01-02T03:04").toISOString());
    });

    it("shows the driver gate's sentence, not an object, when a schedule is refused", async () => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/schedule`, () =>
          HttpResponse.json({ detail: GATE_DETAIL }, { status: 409 }),
        ),
      );
      const { user, dialog } = await openApplyDialog();
      await user.type(within(dialog).getByLabelText("Schedule for (optional)"), "2030-01-02T03:04");
      await user.click(within(dialog).getByRole("button", { name: "Schedule" }));
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith(GATE_MESSAGE + " (driver: frr_l3)"),
      );
      for (const call of toastError.mock.calls) {
        expect(typeof call[0]).toBe("string");
      }
    });

    it("shows a plain-string schedule refusal as given", async () => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/schedule`, () =>
          HttpResponse.json({ detail: "reservations service unreachable" }, { status: 503 }),
        ),
      );
      const { user, dialog } = await openApplyDialog();
      await user.type(within(dialog).getByLabelText("Schedule for (optional)"), "2030-01-02T03:04");
      await user.click(within(dialog).getByRole("button", { name: "Schedule" }));
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith("reservations service unreachable"),
      );
    });

    it.each([
      ["user", ""],
      ["admin", " aaaa1111"],
    ])("lists the blocking reservations when a restore is refused with 409, to a %s", async (role, ref) => {
      useAuthStore.setState({ user: { id: "me", role, username: "u", email: "u@example.com" } } as never);
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/restore`, () =>
          HttpResponse.json(
            {
              detail: {
                message: "Device has active reservations; restore blocked",
                reservations: [
                  {
                    id: "aaaa1111-0000-0000-0000-000000000000",
                    status: "ACTIVE",
                    end_time: null,
                    purpose: "Core soak",
                    owner_name: "alice",
                  },
                  { status: "ACTIVE" },
                ],
              },
            },
            { status: 409 },
          ),
        ),
      );
      await confirmRestore();
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith(
          "Device has active reservations; restore blocked: \u2068Core soak\u2069 (\u2068alice\u2069)" +
            ref +
            ", ACTIVE; another user's reservation, ACTIVE",
          { className: BREAK_ANYWHERE_CLASS },
        ),
      );
    });

    it("shows the guard's sentence when a restore fails closed with 503", async () => {
      oneVersion();
      const unreachable = "reservations service unreachable while checking active reservations";
      server.use(
        http.post(`${VERSION_URL}/restore`, () =>
          HttpResponse.json({ detail: unreachable }, { status: 503 }),
        ),
      );
      await confirmRestore();
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(unreachable, { className: BREAK_ANYWHERE_CLASS }));
    });

    // Issue #1813 (CFG-UI-4): the route answers its 4xx and its 503 before it
    // writes, so any other failure may follow a stored restore. It says so, in a
    // toast that stays until dismissed, and the version list is read again.
    it.each([
      ["a 500", () => HttpResponse.json({ detail: "boom" }, { status: 500 })],
      ["a gateway 502", () => HttpResponse.json({}, { status: 502 })],
      ["a gateway 504", () => HttpResponse.json({}, { status: 504 })],
      ["no answer", () => HttpResponse.error()],
      [
        "an unreadable answer",
        () => new HttpResponse("<html></html>", { headers: { "content-type": "text/html" } }),
      ],
    ])("after %s it says the version may have been restored and reads the list again", async (_name, lost) => {
      let listReads = 0;
      server.use(
        http.get(VERSIONS_URL, () => {
          listReads += 1;
          return HttpResponse.json({ items: [makeVersion()], total: 1, skip: 0, limit: 50 });
        }),
        http.post(`${VERSION_URL}/restore`, lost),
      );
      await confirmRestore();
      await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
      const [message, options] = toastError.mock.calls[0];
      expect(toastText(message)).toBe(CONFIG_RESTORE_ANSWER_LOST_TEXT);
      expect(options).toEqual({ duration: Infinity });
      await waitFor(() => expect(listReads).toBe(2));
      expect(toastSuccess).not.toHaveBeenCalled();
    });

    it("a refusal (a 403 before the write) shows its text, not the lost-answer text, and reads the list again", async () => {
      let listReads = 0;
      server.use(
        http.get(VERSIONS_URL, () => {
          listReads += 1;
          return HttpResponse.json({ items: [makeVersion()], total: 1, skip: 0, limit: 50 });
        }),
        http.post(`${VERSION_URL}/restore`, () =>
          HttpResponse.json({ detail: "manage permission required" }, { status: 403 }),
        ),
      );
      await confirmRestore();
      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith("manage permission required", { className: BREAK_ANYWHERE_CLASS }),
      );
      await waitFor(() => expect(listReads).toBe(2));
    });

    it("restores and shows a success toast", async () => {
      oneVersion();
      server.use(
        http.post(`${VERSION_URL}/restore`, () =>
          HttpResponse.json({ ...makeVersion({ id: "ver-2", version_number: 2 }), config: {} }),
        ),
      );
      await confirmRestore();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored as a new version"));
    });
  });

  describe("the Current mark (issue #2070)", () => {
    const V1 = makeVersion({ id: "ver-1", version_number: 1 });
    const V2 = makeVersion({ id: "ver-2", version_number: 2, description: "draft" });

    function listing(current: unknown, items = [V2, V1]) {
      const page: Record<string, unknown> = { items, total: items.length, skip: 0, limit: 500 };
      if (current !== "absent") page.current_config_version_id = current;
      server.use(http.get(VERSIONS_URL, () => HttpResponse.json(page)));
    }

    function rowOf(label: string): HTMLElement {
      return screen.getByText(label).closest("tr") as HTMLElement;
    }

    it("marks the version the device runs, not the newest one", async () => {
      listing("ver-1");
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v2");
      const marks = screen.getAllByText("Current");
      expect(marks).toHaveLength(1);
      expect(rowOf("v1")).toContainElement(marks[0]);
      expect(within(rowOf("v2")).queryByText("Current")).not.toBeInTheDocument();
      expect(marks[0]).toHaveAttribute("title", CURRENT_VERSION_TITLE);
      expect(CURRENT_VERSION_TITLE).toBe(
        "The version the last successful apply pushed to the device",
      );
    });

    it.each([
      ["null, no version was ever applied", null],
      ["an id no listed version has", "ver-gone"],
      ["absent, an inventory that does not send it", "absent"],
      ["not text", 7],
    ])("marks no version when the current id is %s", async (_label, current) => {
      listing(current);
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v2");
      expect(screen.getByText("v1")).toBeInTheDocument();
      expect(screen.queryByText("Current")).not.toBeInTheDocument();
    });

    it("takes the current id from the first page of the walk", async () => {
      const all = Array.from({ length: 501 }, (_, i) =>
        makeVersion({ id: `ver-${501 - i}`, version_number: 501 - i }),
      );
      server.use(
        http.get(VERSIONS_URL, ({ request }) => {
          const url = new URL(request.url);
          const skip = Number(url.searchParams.get("skip"));
          const limit = Number(url.searchParams.get("limit"));
          return HttpResponse.json({
            items: all.slice(skip, skip + limit),
            total: all.length,
            skip,
            limit,
            current_config_version_id: skip === 0 ? "ver-7" : "ver-1",
          });
        }),
      );
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v1");
      expect(screen.getAllByText("Current")).toHaveLength(1);
      expect(rowOf("v7")).toContainElement(screen.getByText("Current"));
    });

    it("moves the mark after Apply now succeeds, by reading the list again", async () => {
      let current: string | null = null;
      let listReads = 0;
      server.use(
        http.get(VERSIONS_URL, () => {
          listReads += 1;
          return HttpResponse.json({
            items: [V2, V1],
            total: 2,
            skip: 0,
            limit: 500,
            current_config_version_id: current,
          });
        }),
        http.post(`${VERSIONS_URL}/ver-2/apply`, () => {
          current = "ver-2";
          return HttpResponse.json({
            version_id: "ver-2",
            run_id: "run-12345678",
            status: "success",
            error: null,
          });
        }),
      );
      const user = userEvent.setup();
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v2");
      expect(screen.queryByText("Current")).not.toBeInTheDocument();
      await user.click(within(rowOf("v2")).getByRole("button", { name: "Apply" }));
      const dialog = await screen.findByRole("dialog", { name: "Apply config to device" });
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() => expect(within(rowOf("v2")).getByText("Current")).toBeInTheDocument());
      expect(listReads).toBe(2);
      expect(within(rowOf("v1")).queryByText("Current")).not.toBeInTheDocument();
    });

    it("reads the list again after an apply that failed with no usable answer", async () => {
      let listReads = 0;
      server.use(
        http.get(VERSIONS_URL, () => {
          listReads += 1;
          return HttpResponse.json({
            items: [V1],
            total: 1,
            skip: 0,
            limit: 500,
            current_config_version_id: listReads > 1 ? "ver-1" : null,
          });
        }),
        http.post(`${VERSIONS_URL}/ver-1/apply`, () => new HttpResponse(null, { status: 502 })),
      );
      const user = userEvent.setup();
      renderWithProviders(<DeviceConfigSection deviceId={DEVICE_ID} />);
      await screen.findByText("v1");
      await user.click(within(rowOf("v1")).getByRole("button", { name: "Apply" }));
      const dialog = await screen.findByRole("dialog", { name: "Apply config to device" });
      await user.click(within(dialog).getByRole("button", { name: "Apply now" }));
      await waitFor(() => expect(within(rowOf("v1")).getByText("Current")).toBeInTheDocument());
      expect(toastError).toHaveBeenCalled();
    });
  });
});
