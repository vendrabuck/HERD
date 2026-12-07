import { http, HttpResponse } from "msw";
import { renderHook } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import {
  ALREADY_CANCELLED_DETAIL,
  isAlreadyCancelled,
  useScheduleApplyJob,
  useCancelApplyJob,
  useCancelApplyJobById,
} from "@/api/deviceConfigJobs";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const DEVICE = "11111111-1111-1111-1111-111111111111";
const VERSION = "22222222-2222-2222-2222-222222222222";
const JOB = "33333333-3333-3333-3333-333333333333";

describe("device config job api hooks", () => {
  it("schedule posts the body to the version endpoint", async () => {
    let captured: { scheduled_for?: string; reservation_id?: string } | null = null;
    server.use(
      http.post(
        `/api/inventory/devices/${DEVICE}/config-versions/${VERSION}/schedule`,
        async ({ request }) => {
          captured = (await request.json()) as {
            scheduled_for?: string;
            reservation_id?: string;
          };
          return HttpResponse.json({
            id: JOB,
            device_id: DEVICE,
            version_id: VERSION,
            scheduled_for: captured?.scheduled_for ?? "",
            reservation_id: null,
            status: "pending",
            run_id: null,
            error: null,
            created_by: "u1",
            author_name: "alice",
            created_at: "2026-05-02T00:00:00+00:00",
            fired_at: null,
          });
        },
      ),
    );

    const { result } = renderHook(() => useScheduleApplyJob(DEVICE), { wrapper });
    const data = await result.current.mutateAsync({
      versionId: VERSION,
      scheduled_for: "2026-05-02T12:00:00+00:00",
    });
    expect(captured).toEqual({ scheduled_for: "2026-05-02T12:00:00+00:00" });
    expect(data.id).toBe(JOB);
    expect(data.status).toBe("pending");
  });

  it("cancel hits DELETE on the job id", async () => {
    let called = false;
    server.use(
      http.delete(`/api/inventory/apply-jobs/${JOB}`, () => {
        called = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );

    const { result } = renderHook(() => useCancelApplyJob(), { wrapper });
    await result.current.mutateAsync(JOB);
    expect(called).toBe(true);
  });
});

// Issue #1812: the route's 409 for a job already `cancelled` reads as done;
// any other refusal stays a refusal. The text itself is pinned against the
// route by tests/unit/test_apply_job_cancel_wording_parity.py.
describe("isAlreadyCancelled (CFG-UI-5, CFG-UI-6)", () => {
  const refusal = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

  it("is the route's 409 for a cancelled job, word for word", () => {
    expect(ALREADY_CANCELLED_DETAIL).toBe("Job is 'cancelled', not cancellable");
    expect(isAlreadyCancelled(refusal(409, ALREADY_CANCELLED_DETAIL))).toBe(true);
  });

  it.each([
    ["a 409 for a running job", refusal(409, "Job is 'running', not cancellable")],
    ["a 409 for a succeeded job", refusal(409, "Job is 'success', not cancellable")],
    ["a 409 for a failed job", refusal(409, "Job is 'failed', not cancellable")],
    ["a 409 for a skipped job", refusal(409, "Job is 'skipped', not cancellable")],
    ["the cancelled text on a 403", refusal(403, ALREADY_CANCELLED_DETAIL)],
    ["the cancelled text on a 404", refusal(404, ALREADY_CANCELLED_DETAIL)],
    ["the cancelled text on a 500", refusal(500, ALREADY_CANCELLED_DETAIL)],
    ["a 409 whose detail is the text with other spacing", refusal(409, "Job is 'cancelled',  not cancellable")],
    ["a 409 whose detail is a list", refusal(409, [ALREADY_CANCELLED_DETAIL])],
    ["a 409 with no detail", refusal(409, undefined)],
    ["no answer", { message: "Network Error" }],
    ["nothing", undefined],
  ])("is not %s", (_label, err) => {
    expect(isAlreadyCancelled(err)).toBe(false);
  });

  it.each([
    ["the panel's", () => useCancelApplyJob()],
    ["the review's", () => useCancelApplyJobById()],
  ])("%s cancel resolves on the 409 for a cancelled job and rejects on the 409 for a running one", async (_label, hook) => {
    let detail = ALREADY_CANCELLED_DETAIL;
    server.use(http.delete(`/api/inventory/apply-jobs/${JOB}`, () => HttpResponse.json({ detail }, { status: 409 })));
    const { result } = renderHook(hook, { wrapper });
    await expect(result.current.mutateAsync(JOB)).resolves.toBeUndefined();
    detail = "Job is 'running', not cancellable";
    await expect(result.current.mutateAsync(JOB)).rejects.toMatchObject({ response: { status: 409 } });
  });
});
