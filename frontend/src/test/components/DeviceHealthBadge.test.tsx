/**
 * The device health badge, through its real hook and MSW, so it is judged by
 * what the health read answered (issue #2227, OPS-HEALTH-5 and OPS-HEALTH-12).
 */
import { http, HttpResponse, type JsonBodyType } from "msw";
import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect } from "vitest";
import type { HealthStatus } from "@/api/health";
import { DeviceHealthBadge } from "@/components/inventory/DeviceHealthBadge";
import { createQueryClient } from "@/lib/createQueryClient";
import { server } from "../mocks/server";

const HEALTH_PATH = "/api/execution/device-health/d1";
// What execution says when it could not read which devices the caller may see.
const REASON = "Could not verify device visibility; nothing was returned. Retry the request.";
const FAILED_TEXT = `Could not load this device's health. ${REASON}`;
const RETRY_NAME = "Retry loading this device's health";

function snapshot(last_status: HealthStatus, last_polled_at: string | null = null) {
  return {
    device_id: "d1",
    last_polled_at,
    last_status,
    last_run_id: null,
    consecutive_failures: 0,
    next_poll_at: null,
  };
}

/** The next answers of the health read: a body, or a refusal with a reason. */
function answerHealth(body: JsonBodyType) {
  server.use(http.get(HEALTH_PATH, () => HttpResponse.json(body)));
}
function failHealth(status = 503, detail = REASON) {
  server.use(http.get(HEALTH_PATH, () => HttpResponse.json({ detail }, { status })));
}
/** Holds the next answers back until the returned function is called. */
function holdHealth(answer: () => Response): () => void {
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  server.use(
    http.get(HEALTH_PATH, async () => {
      await held;
      return answer();
    }),
  );
  return () => release();
}

function renderBadge() {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <DeviceHealthBadge deviceId="d1" />
    </QueryClientProvider>,
  );
  return client;
}

/** Answers of a 200 the badge has no words for. */
const UNREADABLE: [string, JsonBodyType][] = [
  ["null", null],
  ["a list", []],
  ["an object with no status", {}],
  ["a status with no word", { ...snapshot("HEALTHY"), last_status: "BROKEN" }],
  ["a status named like an inherited member", { ...snapshot("HEALTHY"), last_status: "toString" }],
  ["a poll time that is no time", snapshot("HEALTHY", "yesterday")],
  ["an empty poll time", snapshot("HEALTHY", "")],
  ["a poll time that is a number", { ...snapshot("HEALTHY"), last_polled_at: 5 }],
  ["no poll time field", { device_id: "d1", last_status: "HEALTHY" }],
];

/** No status word, `Unknown` included: a failed read says nothing of the device. */
function expectNoStatus() {
  expect(screen.queryByText(/^(Healthy|Degraded|Unreachable|Unknown)$/)).not.toBeInTheDocument();
}

describe("DeviceHealthBadge", () => {
  it("renders Healthy in green when status is HEALTHY", async () => {
    // The form the server sends: UTC, to the microsecond.
    answerHealth(snapshot("HEALTHY", "2026-05-26T10:00:00.123456Z"));
    renderBadge();
    const badge = await screen.findByText("Healthy");
    expect(badge.className).toContain("bg-green-100");
    expect(badge).toHaveAttribute(
      "title",
      `Last polled: ${new Date("2026-05-26T10:00:00Z").toLocaleString()}`,
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("renders Degraded in yellow", async () => {
    answerHealth(snapshot("DEGRADED", "2026-05-26T10:00:00Z"));
    renderBadge();
    expect((await screen.findByText("Degraded")).className).toContain("bg-yellow-100");
  });

  it("renders Unreachable in red", async () => {
    answerHealth(snapshot("UNREACHABLE", "2026-05-26T10:00:00Z"));
    renderBadge();
    expect((await screen.findByText("Unreachable")).className).toContain("bg-red-100");
  });

  it("renders Unknown in gray when device hasn't been polled", async () => {
    answerHealth(snapshot("UNKNOWN"));
    renderBadge();
    expect((await screen.findByText("Unknown")).className).toContain("bg-gray-100");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("renders 'Never polled' tooltip when last_polled_at is null", async () => {
    answerHealth(snapshot("UNKNOWN"));
    renderBadge();
    expect(await screen.findByText("Unknown")).toHaveAttribute("title", "Never polled");
  });

  it("renders a placeholder while loading", async () => {
    const release = holdHealth(() => HttpResponse.json(snapshot("HEALTHY")));
    renderBadge();
    expect(screen.getByText("...")).toBeInTheDocument();
    expectNoStatus();
    release();
    expect(await screen.findByText("Healthy")).toBeInTheDocument();
    expect(screen.queryByText("...")).not.toBeInTheDocument();
  });

  it.each([
    [503, REASON],
    [403, "Not enough permissions"],
    [500, "boom"],
  ])("shows the load error with Retry, no placeholder and no status, after a %i", async (status, detail) => {
    failHealth(status, detail);
    renderBadge();
    await waitFor(() => expect(screen.queryByText("...")).not.toBeInTheDocument());
    expect(screen.getByRole("alert")).toHaveTextContent(
      `Could not load this device's health. ${detail}`,
    );
    expect(screen.getByRole("alert")).toHaveClass("max-w-52", "[overflow-wrap:anywhere]");
    expect(screen.getByRole("button", { name: RETRY_NAME })).toBeInTheDocument();
    expectNoStatus();
  });

  it("reads again on Retry, with the placeholder while that read is out", async () => {
    failHealth();
    renderBadge();
    const retry = await screen.findByRole("button", { name: RETRY_NAME });
    const release = holdHealth(() => HttpResponse.json(snapshot("UNKNOWN")));
    fireEvent.click(retry);
    expect(await screen.findByText("...")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    release();
    expect(await screen.findByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("...")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each(UNREADABLE)("shows the load error when the answer is %s", async (_shape, body) => {
    answerHealth(body);
    renderBadge();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load this device's health. The server's answer could not be read.",
    );
    expect(screen.queryByText("...")).not.toBeInTheDocument();
    expectNoStatus();
    answerHealth(snapshot("HEALTHY"));
    fireEvent.click(screen.getByRole("button", { name: RETRY_NAME }));
    expect(await screen.findByText("Healthy")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps the status under a refresh notice when a later read fails", async () => {
    answerHealth(snapshot("DEGRADED"));
    const client = renderBadge();
    expect(await screen.findByText("Degraded")).toBeInTheDocument();

    failHealth();
    await act(async () => {
      await client.refetchQueries();
    });
    expect(await screen.findByRole("status")).toHaveTextContent(
      `Could not refresh this device's health. ${REASON}`,
    );
    expect(screen.getByRole("status")).toHaveClass("max-w-52", "[overflow-wrap:anywhere]");
    expect(screen.getByText("Degraded")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("...")).not.toBeInTheDocument();

    answerHealth(snapshot("HEALTHY"));
    fireEvent.click(screen.getByRole("button", { name: RETRY_NAME }));
    expect(await screen.findByText("Healthy")).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("shows one error strip, and no refresh notice, when the Retry of an unreadable answer fails", async () => {
    answerHealth({});
    renderBadge();
    const retry = await screen.findByRole("button", { name: RETRY_NAME });
    const release = holdHealth(() => HttpResponse.json({ detail: REASON }, { status: 503 }));
    fireEvent.click(retry);
    expect(await screen.findByRole("button", { name: "Retrying..." })).toBeInTheDocument();
    release();
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(FAILED_TEXT));
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expectNoStatus();
  });
});
