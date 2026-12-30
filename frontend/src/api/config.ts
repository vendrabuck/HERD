import axios from "axios";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useConfigStore } from "@/stores/configStore";
import { rejectUnreadableAnswer } from "./answerGuard";
import { RESTART_WAIT_MS } from "@/lib/configRestart";
import { boundWrites } from "./boundWrites";
import { sendBodiesAsBuilt } from "./sendAsBuilt";

const configClient = axios.create({
  baseURL: "/api/config",
  headers: { "Content-Type": "application/json" },
});

// Every body is sent exactly as the caller built it (`sendAsBuilt.ts`).
sendBodiesAsBuilt(configClient);

// Every write ends within its limit (`boundWrites.ts`).
boundWrites(configClient);

// A 2xx the caller cannot read as JSON is an error, never data (issue #1320).
configClient.interceptors.response.use(rejectUnreadableAnswer);

configClient.interceptors.request.use((config) => {
  const token = useConfigStore.getState().configToken;
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// -- Types --

export interface ConfigField {
  key: string;
  label: string;
  type: "string" | "password" | "number" | "boolean" | "dropdown";
  required: boolean;
  group: string;
  secret: boolean;
  description: string;
  default?: string | number | boolean;
  options?: string[];
  // A number field is a whole number; min and max are the bounds every service
  // reading it holds it to (OPS-CONFIG-36), where it has one.
  min?: number;
  max?: number;
}

export interface ConfigStatus {
  configured: boolean;
  password_changed: boolean;
}

export interface RestartResult {
  restarted: string[];
  errors: string[];
}

// The config service's record of the last restart it started (GET /apply/last,
// issue #1433): no run yet, one running, or one done with its result and the UTC
// time it was recorded (ISO 8601 with its offset).
export interface LastRestart {
  id: string | null;
  state: "none" | "running" | "done";
  result: RestartResult | null;
  finished_at: string | null;
}

export async function fetchLastRestart(signal?: AbortSignal): Promise<LastRestart> {
  const { data } = await configClient.get("/apply/last", { signal });
  return data as LastRestart;
}

// -- Queries --

export function useConfigStatus(enabled = true) {
  return useQuery<ConfigStatus>({
    enabled,
    queryKey: ["configStatus"],
    queryFn: async () => {
      const { data } = await configClient.get("/status");
      return data;
    },
    staleTime: 10_000,
    retry: 1,
  });
}

export function useConfigSchema() {
  return useQuery<ConfigField[]>({
    queryKey: ["configSchema"],
    queryFn: async () => {
      const { data } = await configClient.get("/schema");
      return data.fields;
    },
    staleTime: 60_000,
  });
}

export function useConfigSettings() {
  const token = useConfigStore((s) => s.configToken);
  return useQuery<Record<string, string | number | boolean>>({
    queryKey: ["configSettings"],
    queryFn: async () => {
      const { data } = await configClient.get("/settings");
      return data.values;
    },
    enabled: !!token,
    staleTime: 5_000,
  });
}

// -- Mutations --

export function useConfigLogin() {
  const setConfigToken = useConfigStore((s) => s.setConfigToken);
  return useMutation({
    mutationFn: async (password: string) => {
      const { data } = await configClient.post("/login", { password });
      return data as { token: string; password_changed: boolean };
    },
    onSuccess: (data) => {
      setConfigToken(data.token, data.password_changed);
    },
  });
}

// A change ends every session opened before it, the one that made it included; the
// answer carries the token this page goes on with (OPS-CONFIG-40).
export function useChangeConfigPassword() {
  const setConfigToken = useConfigStore((s) => s.setConfigToken);
  return useMutation({
    mutationFn: async (newPassword: string) => {
      const { data } = await configClient.post("/change-password", {
        new_password: newPassword,
      });
      return data as { message: string; token: string };
    },
    onSuccess: (data) => {
      setConfigToken(data.token, true);
    },
  });
}

export function useSaveConfigSettings() {
  return useMutation({
    mutationFn: async (values: Record<string, string | number | boolean>) => {
      const { data } = await configClient.put("/settings", { values });
      return data;
    },
  });
}

export function useApplyConfig() {
  return useMutation({
    mutationFn: async () => {
      const { data } = await configClient.post("/apply", undefined, {
        limitMs: RESTART_WAIT_MS,
      });
      return data as RestartResult;
    },
  });
}
