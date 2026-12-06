import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// The toast surface, spied so the tests can read every text a toast was given.
const toastSuccess = vi.fn();
const toastError = vi.fn();
const toastDismiss = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: (...args: unknown[]) => toastDismiss(...args),
  },
}));

import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { TEST_TOAST, renderedToast, toastText } from "../toastText";
import { TopologyTemplatesPage } from "@/pages/TopologyTemplatesPage";

// The page under test with its real hooks, its real ConfirmDialog, and the
// real API client; only the network answers are scripted (TOPO-UI-34).

const MINE = {
  id: "tmpl-mine",
  name: "Spine Leaf",
  description: "2 spine, 2 leaf",
  created_by: "user-1",
  owner_name: "Me",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const OTHER = {
  id: "tmpl-other",
  name: "Simple Router Pair",
  description: null,
  created_by: "user-2",
  owner_name: "Someone Else",
  created_at: "2026-01-02T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
};

const LOST_TEXT =
  "No usable answer came back, so the template may have been deleted. Check the list before trying again.";
// The toast that says a template may be gone never times out.
const UNTIL_DISMISSED = { duration: Infinity };

let templates: (typeof MINE | typeof OTHER)[] = [];
let deletes: string[] = [];
let listReads = 0;
let deleteAnswer: () => Response | Promise<Response>;
let client: QueryClient;

// Every rejection Node reports as unhandled while a test runs.
let unhandled: unknown[] = [];
const onUnhandled = (reason: unknown) => unhandled.push(reason);

function renderPage() {
  client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/topology-templates"]}>
        <TopologyTemplatesPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  toastDismiss.mockClear();
  templates = [MINE, OTHER];
  deletes = [];
  listReads = 0;
  deleteAnswer = () => {
    templates = templates.filter((t) => t.id !== deletes[deletes.length - 1]);
    return new HttpResponse(null, { status: 204 });
  };
  unhandled = [];
  process.on("unhandledRejection", onUnhandled);
  useAuthStore.setState({
    user: { id: "user-1", role: "user", username: "me", email: "me@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
  server.use(
    http.get("/api/cabling/templates", () => {
      listReads += 1;
      return HttpResponse.json({ items: templates, total: templates.length, skip: 0, limit: 50 });
    }),
    http.delete("/api/cabling/templates/:id", async ({ params }) => {
      deletes.push(String(params.id));
      return deleteAnswer();
    }),
  );
});

afterEach(() => {
  process.off("unhandledRejection", onUnhandled);
});

/** Each error toast's text (a render function's rendered text, its Dismiss left out) and options. */
function errorToasts(): { text: string; options: unknown }[] {
  return toastError.mock.calls.map(([message, options]) => ({ text: toastText(message), options }));
}

/** Open the delete confirmation on the caller's own row and confirm it. */
async function confirmDelete() {
  const name = await screen.findByRole("cell", { name: "Spine Leaf" });
  fireEvent.click(within(name.closest("tr") as HTMLElement).getByRole("button", { name: "Delete" }));
  const dialog = screen.getByRole("dialog", { name: "Delete template?" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
}

/**
 * Node reports a rejection nobody handled once the task that left it ends,
 * before the next task runs; every rejection the confirm could leave exists
 * by the time its toast is shown. One task turn, not a timed wait, so the
 * check below reads every report there will be.
 */
async function noUnhandledRejection() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(unhandled).toEqual([]);
}

describe("TopologyTemplatesPage delete outcome (TOPO-UI-34)", () => {
  it("a delete the server takes removes the row, shows no error, and leaves no unhandled rejection", async () => {
    renderPage();
    await confirmDelete();
    await waitFor(() => expect(deletes).toEqual(["tmpl-mine"]));
    await waitFor(() => expect(screen.queryByRole("cell", { name: "Spine Leaf" })).not.toBeInTheDocument());
    expect(screen.queryByRole("dialog", { name: "Delete template?" })).not.toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
    await noUnhandledRejection();
  });

  it("the confirmation stays open, its buttons waiting, until the server answers, and closes after", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    deleteAnswer = async () => {
      await held;
      return HttpResponse.json({ detail: "Not authorized to delete this template" }, { status: 403 });
    };
    renderPage();
    await confirmDelete();
    await waitFor(() => expect(deletes).toEqual(["tmpl-mine"]));
    const dialog = screen.getByRole("dialog", { name: "Delete template?" });
    expect(within(dialog).getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(toastError).not.toHaveBeenCalled();

    await act(async () => {
      release();
    });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Delete template?" })).not.toBeInTheDocument());
    expect(errorToasts()).toEqual([{ text: "Not authorized to delete this template", options: undefined }]);
    expect(screen.getByRole("cell", { name: "Spine Leaf" })).toBeInTheDocument();
    await noUnhandledRejection();
  });

  it.each([
    [403, "Not authorized to delete this template", "Not authorized to delete this template"],
    [
      422,
      [{ loc: ["path", "template_id"], msg: "Input should be a valid UUID", type: "uuid_parsing" }],
      "template_id: Input should be a valid UUID",
    ],
  ])(
    "a delete refused with %s shows the server's text, closes the confirmation, keeps the row, and leaves no unhandled rejection",
    async (status, body, detail) => {
      deleteAnswer = () => HttpResponse.json({ detail: body }, { status });
      renderPage();
      await confirmDelete();
      await waitFor(() => expect(errorToasts()).toEqual([{ text: detail, options: undefined }]));
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: "Delete template?" })).not.toBeInTheDocument();
      expect(screen.getByRole("cell", { name: "Spine Leaf" })).toBeInTheDocument();
      expect(screen.getByRole("cell", { name: "Simple Router Pair" })).toBeInTheDocument();
      await noUnhandledRejection();
    },
  );

  it.each([
    ["a 403 with no detail", () => new HttpResponse(null, { status: 403 })],
    ["a gateway 503", () => new HttpResponse("Service Unavailable", { status: 503 })],
  ])("a refusal with no text of its own (%s) shows the fallback and keeps the row", async (_case, answer) => {
    deleteAnswer = answer;
    renderPage();
    await confirmDelete();
    await waitFor(() => expect(errorToasts()).toEqual([{ text: "Failed to delete template", options: undefined }]));
    expect(screen.queryByRole("dialog", { name: "Delete template?" })).not.toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Spine Leaf" })).toBeInTheDocument();
    await noUnhandledRejection();
  });

  it("a 404 (another tab deleted it) shows the server's text and refetches the list, so the stale row goes", async () => {
    deleteAnswer = () => {
      templates = [OTHER];
      return HttpResponse.json({ detail: "Template not found" }, { status: 404 });
    };
    renderPage();
    await confirmDelete();
    await waitFor(() => expect(errorToasts()).toEqual([{ text: "Template not found", options: undefined }]));
    await waitFor(() => expect(screen.queryByRole("cell", { name: "Spine Leaf" })).not.toBeInTheDocument());
    expect(screen.getByRole("cell", { name: "Simple Router Pair" })).toBeInTheDocument();
    await noUnhandledRejection();
  });

  it("a refused delete refetches the list too", async () => {
    deleteAnswer = () => HttpResponse.json({ detail: "Not authorized to delete this template" }, { status: 403 });
    renderPage();
    await screen.findByRole("cell", { name: "Spine Leaf" });
    const reads = listReads;
    await confirmDelete();
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(listReads).toBe(reads + 1);
    await noUnhandledRejection();
  });

  it.each([
    ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["a gateway 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["a network error", () => HttpResponse.error()],
    [
      "an unreadable 2xx",
      () => new HttpResponse("<!doctype html><title>x</title>", { status: 200, headers: { "Content-Type": "text/html" } }),
    ],
  ])(
    "a delete with no usable answer (%s) says it may have happened, until dismissed, refetches the list, and leaves no unhandled rejection",
    async (_case, answer) => {
      // The delete happened after all: the refetched list no longer holds it.
      deleteAnswer = () => {
        templates = [OTHER];
        return answer();
      };
      renderPage();
      await confirmDelete();
      await waitFor(() => expect(errorToasts()).toEqual([{ text: LOST_TEXT, options: UNTIL_DISMISSED }]));
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: "Delete template?" })).not.toBeInTheDocument();
      await waitFor(() => expect(screen.queryByRole("cell", { name: "Spine Leaf" })).not.toBeInTheDocument());

      // Its Dismiss button closes that toast.
      const view = render(<>{renderedToast(toastError.mock.calls[0][0])}</>);
      fireEvent.click(within(view.container).getByRole("button", { name: "Dismiss" }));
      expect(toastDismiss.mock.calls).toEqual([[TEST_TOAST.id]]);
      view.unmount();
      await noUnhandledRejection();
    },
  );
});
