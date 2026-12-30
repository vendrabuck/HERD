import { http } from "msw";
import { renderHook } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useAIGenerate, useSuggestTemplateIdentity } from "@/api/ai";
import { useRegister } from "@/api/auth";
import { LONG_WRITE_LIMIT_MS, MODEL_LIMIT_MS, SETTINGS_SAVE_LIMIT_MS, WRITE_LIMIT_MS } from "@/api/boundWrites";
import { useApplyConfig, useSaveConfigSettings } from "@/api/config";
import { useApplyDeviceConfigVersion } from "@/api/deviceConfig";
import { useCreateDriver } from "@/api/drivers";
import { useDraftRecipe, useRefineRecipeDraft } from "@/api/recipes";
import { useClassifyPurpose, useRetryReservationWiring } from "@/api/reservations";
import { createQueryClient } from "@/lib/createQueryClient";
import { RESTART_WAIT_MS } from "@/lib/configRestart";
import { server } from "../mocks/server";

// A write whose honest answer takes longer than the common limit names a limit of its
// kind. Without it the page would say that the write may have been done while it runs.

const settle = async () => {
  for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
};

beforeEach(() => void vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] }));
afterEach(() => void vi.useRealTimers());

type Send = { mutateAsync: (variables: never) => Promise<unknown> };
const LIMITS: [string, () => Send, unknown, number][] = [
  ["a sign-up", useRegister, {}, SETTINGS_SAVE_LIMIT_MS],
  ["a save of the config page", useSaveConfigSettings, {}, WRITE_LIMIT_MS],
  ["a driver's upload", useCreateDriver, { name: "n", connection_type: "Management", file: new File(["x"], "x.zip") }, LONG_WRITE_LIMIT_MS],
  ["a push of a configuration", () => useApplyDeviceConfigVersion("d"), "v", LONG_WRITE_LIMIT_MS],
  ["a retry of the wiring", useRetryReservationWiring, "r", LONG_WRITE_LIMIT_MS],
  ["the config page's restart", useApplyConfig, undefined, RESTART_WAIT_MS],
  ["a topology proposal", useAIGenerate, { prompt: "p" }, MODEL_LIMIT_MS],
  ["a template's suggestion", useSuggestTemplateIdentity, {}, MODEL_LIMIT_MS],
  ["a recipe's draft", useDraftRecipe, {}, MODEL_LIMIT_MS],
  ["a recipe's second draft", useRefineRecipeDraft, { draft_id: "d", feedback: "f" }, MODEL_LIMIT_MS],
  ["Classify now", useClassifyPurpose, "r", MODEL_LIMIT_MS],
];

it.each(LIMITS)("%s ends at the limit of its kind and not before", async (_what, useHook, variables, ms) => {
  server.use(http.all("/api/*", () => new Promise<never>(() => {})));
  const client = createQueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
  const { result } = renderHook(useHook, { wrapper });
  let state = "out";
  result.current.mutateAsync(variables as never).catch(() => (state = "failed"));
  await settle();
  await vi.advanceTimersByTimeAsync(ms - 1);
  await settle();
  expect(state).toBe("out");
  await vi.advanceTimersByTimeAsync(1);
  await settle();
  expect(state).toBe("failed");
});
