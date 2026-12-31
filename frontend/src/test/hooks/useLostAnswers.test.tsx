import type { ReactNode } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { expect, it } from "vitest";
import { DEVICE_PLANS_KEY, devicePlanKey } from "@/api/devicePlans";
import { useLostAnswers } from "@/hooks/useLostAnswers";
import { createQueryClient } from "@/lib/createQueryClient";
import { plan } from "../fixtures/devicePlans";

it("the page knows every plan it has read, in any page of the list or alone (AI-PLAN-25)", () => {
  const client = createQueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  client.setQueryData([...DEVICE_PLANS_KEY, "list", 0, 20], { items: [plan({ id: "listed" })], total: 21, skip: 0, limit: 20 });
  client.setQueryData([...DEVICE_PLANS_KEY, "list", 20, 20], { items: [plan({ id: "on page two" })], total: 21, skip: 20, limit: 20 });
  client.setQueryData(devicePlanKey("opened"), plan({ id: "opened" }));
  const { result } = renderHook(() => useLostAnswers("opened"), { wrapper });
  expect([...result.current.knownPlans()].sort()).toEqual(["listed", "on page two", "opened"]);
});
