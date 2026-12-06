import { http, HttpResponse } from "msw";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import {
  useAllUsers,
  usePaginatedUsers,
  useSetUserRole,
  useUpdateUserProfile,
} from "@/api/admin";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const USER = {
  id: "u1",
  email: "u@test",
  username: "u",
  role: "user",
};

describe("admin api hooks", () => {
  it("useAllUsers returns the items array", async () => {
    server.use(
      http.get("/api/auth/users", () =>
        HttpResponse.json({ items: [USER], total: 1, skip: 0, limit: 500 }),
      ),
    );
    const { result } = renderHook(() => useAllUsers(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([USER]);
  });

  it("useAllUsers respects enabled=false", () => {
    const { result } = renderHook(() => useAllUsers(false), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");
  });

  it("usePaginatedUsers returns the paginated envelope", async () => {
    server.use(
      http.get("/api/auth/users", () =>
        HttpResponse.json({ items: [USER], total: 5, skip: 0, limit: 50 }),
      ),
    );
    const { result } = renderHook(() => usePaginatedUsers(0, 50), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.total).toBe(5);
  });

  it("useSetUserRole PUTs the new role", async () => {
    let captured: unknown = null;
    server.use(
      http.put("/api/auth/users/u1/role", async ({ request }) => {
        captured = await request.json();
        return HttpResponse.json({ ...USER, role: "admin" });
      }),
    );
    const { result } = renderHook(() => useSetUserRole(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ userId: "u1", role: "admin" });
    });
    expect((captured as { role: string }).role).toBe("admin");
  });

  it("useUpdateUserProfile PATCHes the id route and leaves the cache of another user alone", async () => {
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    client.setQueryData(["currentUser"], { id: "admin", full_name: "Admin" });
    let captured: { path: string; body: unknown } | null = null;
    server.use(
      http.patch("/api/auth/users/u1/profile", async ({ request }) => {
        captured = { path: new URL(request.url).pathname, body: await request.json() };
        return HttpResponse.json({ ...USER, full_name: "U Person" });
      }),
    );
    const { result } = renderHook(() => useUpdateUserProfile(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(async () => {
      await result.current.mutateAsync({ userId: "u1", profile: { contact_email: null } });
    });
    expect(captured).toEqual({ path: "/api/auth/users/u1/profile", body: { contact_email: null } });
    expect(client.getQueryData(["currentUser"])).toEqual({ id: "admin", full_name: "Admin" });
  });
});
