import axios, { type AxiosInstance, type AxiosRequestConfig } from "axios";
import { http, HttpResponse } from "msw";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, beforeEach } from "vitest";
import { server } from "../mocks/server";
import { fakeJwt } from "../fixtures/jwt";
import apiClient from "@/api/client";
import { bodyAsBuilt, copiedByAxios } from "@/api/sendAsBuilt";
import { useSaveConfigSettings } from "@/api/config";
import { useAuthStore } from "@/stores/authStore";
import { useConfigStore } from "@/stores/configStore";

// Two access tokens of one account: a refresh keeps the account (IAM-UI-2).
const OLD_ACCESS = fakeJwt("user-1", "old");
const NEW_ACCESS = fakeJwt("user-1", "new");

// Every HERD JSON client sends a request body exactly as the caller built it
// (sendAsBuilt.ts): every own key with its value, keys named __proto__,
// constructor, and prototype included, in the order the object holds its keys.
// That order is the JavaScript engine's, not the order of the assignments: keys
// that are array indices ("0", "1") come first in ascending numeric order, then
// every other string key in the order it was added. The test server reads the
// raw text of each request.

/** The path a call names (apiClient prefixes /api) and the path the test server answers. */
const PATH = "/body-probe";
const URL = `/api${PATH}`;

/** Every key as an own property, defined so that __proto__ is a key like any other. */
function built(entries: readonly (readonly [string, unknown])[]): Record<string, unknown> {
  const object: Record<string, unknown> = {};
  for (const [key, value] of entries) {
    Object.defineProperty(object, key, { value, enumerable: true, writable: true, configurable: true });
  }
  return object;
}

const USER_KEYS = [
  "b",
  "constructor",
  "toString",
  "__proto__",
  "1",
  "0",
  "hasOwnProperty",
  "valueOf",
  "prototype",
  "Password",
  "password",
].map((key) => [key, `v-${key}`] as const);

/** The order the engine holds USER_KEYS in: array indices first, ascending, then insertion order. */
const ENGINE_ORDER = [
  "0",
  "1",
  "b",
  "constructor",
  "toString",
  "__proto__",
  "hasOwnProperty",
  "valueOf",
  "prototype",
  "Password",
  "password",
];

function captureBodies(method: "post" | "put" | "patch" | "delete") {
  const seen: { text: string; contentType: string | null; authorization: string | null }[] = [];
  server.use(
    http[method](URL, async ({ request }) => {
      seen.push({
        text: await request.text(),
        contentType: request.headers.get("content-type"),
        authorization: request.headers.get("authorization"),
      });
      return HttpResponse.json({ ok: true });
    }),
  );
  return seen;
}

/** A request as sent, with a multipart boundary (random per request) replaced by a fixed word. */
function withoutBoundary(sent: { text: string; contentType: string | null }): [string, string | null] {
  const boundary = /boundary=(.*)$/.exec(sent.contentType ?? "")?.[1];
  if (!boundary) return [sent.text, sent.contentType];
  return [sent.text.split(boundary).join("BOUNDARY"), (sent.contentType ?? "").split(boundary).join("BOUNDARY")];
}

beforeEach(() => {
  localStorage.clear();
  useAuthStore.setState({ accessToken: null, refreshToken: null, user: null, isAuthenticated: false });
});

describe("apiClient sends every body exactly as built", () => {
  it("the probe object holds its keys in the engine's order", () => {
    expect(Object.keys(built(USER_KEYS))).toEqual(ENGINE_ORDER);
  });

  it.each([
    ["post", (body: unknown) => apiClient.post(PATH, body)],
    ["put", (body: unknown) => apiClient.put(PATH, body)],
    ["patch", (body: unknown) => apiClient.patch(PATH, body)],
    ["delete with a body", (body: unknown) => apiClient.delete(PATH, { data: body })],
    ["request", (body: unknown) => apiClient.request({ url: PATH, method: "post", data: body })],
  ] as const)(
    "%s: every user-chosen key arrives with its value, in the order built, at every depth and at the top",
    async (name, send) => {
      const method = name === "delete with a body" ? "delete" : name === "request" ? "post" : name;
      const seen = captureBodies(method);
      const entries = built(USER_KEYS);
      const body = built([
        ["name", "n"],
        ["data", entries],
        ["nested", { inner: built([["constructor", "deep"], ["prototype", "deeper"]]) }],
        ...USER_KEYS,
      ]);

      await send(body);

      expect(seen).toHaveLength(1);
      expect(seen[0].text).toBe(JSON.stringify(body));
      expect(seen[0].contentType).toBe("application/json");
      // JSON.parse defines every key, __proto__ included, as an own property.
      const sent = JSON.parse(seen[0].text) as { data: object; nested: { inner: object } };
      expect(Object.entries(sent.data)).toEqual(ENGINE_ORDER.map((key) => [key, `v-${key}`]));
      expect(Object.entries(sent.nested.inner)).toEqual([
        ["constructor", "deep"],
        ["prototype", "deeper"],
      ]);
      // At the top too: the array indices first, then name, data, nested, and the rest as added.
      expect(Object.keys(sent)).toEqual(["0", "1", "name", "data", "nested", ...ENGINE_ORDER.slice(2)]);
    },
  );

  it("a body of only __proto__, constructor, or prototype arrives with that entry", async () => {
    const seen = captureBodies("post");
    for (const key of ["__proto__", "constructor", "prototype"]) {
      await apiClient.post(PATH, { data: built([[key, "only"]]) });
    }
    expect(seen.map((s) => s.text)).toEqual([
      '{"data":{"__proto__":"only"}}',
      '{"data":{"constructor":"only"}}',
      '{"data":{"prototype":"only"}}',
    ]);
  });

  it("the token-refresh replay sends the same body as the first attempt", async () => {
    useAuthStore.getState().setTokens(OLD_ACCESS, "valid-refresh");
    const seen: { text: string; authorization: string | null }[] = [];
    server.use(
      http.post(URL, async ({ request }) => {
        seen.push({ text: await request.text(), authorization: request.headers.get("authorization") });
        return request.headers.get("authorization") === `Bearer ${OLD_ACCESS}`
          ? HttpResponse.json({ detail: "Unauthorized" }, { status: 401 })
          : HttpResponse.json({ ok: true });
      }),
      http.post("/api/auth/refresh", () => HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "r2" })),
    );
    const body = { data: built(USER_KEYS) };

    await apiClient.post(PATH, body);

    expect(seen.map((s) => s.authorization)).toEqual([`Bearer ${OLD_ACCESS}`, `Bearer ${NEW_ACCESS}`]);
    expect(seen[1].text).toBe(seen[0].text);
    expect(seen[0].text).toBe(JSON.stringify(body));
  });

  it("a body that cannot be written as JSON rejects the call's promise, as before, and sends nothing", async () => {
    const seen = captureBodies("post");
    const cyclic: Record<string, unknown> = { a: 1 };
    cyclic.self = cyclic;
    let call: Promise<unknown> | undefined;
    expect(() => {
      call = apiClient.post(PATH, cyclic);
    }).not.toThrow();
    await expect(call).rejects.toThrow();
    expect(seen).toHaveLength(0);
  });
});

describe("apiClient passes every other body through as before", () => {
  // The reference is a client made the way apiClient is, without sendBodiesAsBuilt:
  // what axios alone sends. Each body below must reach the server identically through both.
  const reference = axios.create({ baseURL: "/api", headers: { "Content-Type": "application/json" } });

  function formWith(name: string, value: string): FormData {
    const form = new FormData();
    form.append(name, value);
    return form;
  }

  const bodies: readonly (readonly [string, () => unknown, AxiosRequestConfig | undefined])[] = [
    ["FormData as multipart", () => formWith("constructor", "part"), { headers: { "Content-Type": "multipart/form-data" } }],
    ["URLSearchParams", () => new URLSearchParams({ constructor: "a b" }), undefined],
    ["a plain object under a form content type", () => ({ a: "1", b: "x y" }), { headers: { "Content-Type": "application/x-www-form-urlencoded" } }],
    ["a Blob", () => new Blob(['{"constructor":1}'], { type: "text/plain" }), { headers: { "Content-Type": "text/plain" } }],
    ["a typed array", () => new TextEncoder().encode("bytes"), undefined],
    ["an array holding objects", () => [built([["constructor", "in-array"], ["__proto__", "too"]])], undefined],
    ["JSON text", () => '{"constructor":"as text"}', undefined],
    ["text that is not JSON", () => "plain words ", undefined],
    ["no body", () => undefined, undefined],
    ["null", () => null, undefined],
    [
      "an ordinary object",
      () => ({ name: "x", tags: ["a", "b"], nested: { n: 1, flag: true, none: null }, text: "\u00e9\ud83d\ude00 \n", skipped: undefined }),
      undefined,
    ],
    ["an object with toJSON", () => ({ toJSON: () => ({ shown: "yes" }), hidden: "no" }), undefined],
  ];

  // Every call that carries a body, each through its own wrapper in sendAsBuilt.ts:
  // the body argument of post, put, patch, and query, and the config's data for
  // delete and request, which take the content type from that same config.
  type Send = (client: AxiosInstance, body: unknown, config: AxiosRequestConfig | undefined) => Promise<unknown>;
  const senders: readonly (readonly [string, Send])[] = [
    ["post", (client, body, config) => client.post(PATH, body, config)],
    ["put", (client, body, config) => client.put(PATH, body, config)],
    ["patch", (client, body, config) => client.patch(PATH, body, config)],
    ["query", (client, body, config) => client.query(PATH, body, config)],
    ["delete with the body in its config", (client, body, config) => client.delete(PATH, { ...config, data: body })],
    ["request", (client, body, config) => client.request({ ...config, url: PATH, method: "post", data: body })],
  ];
  const calls = senders.flatMap(([how, send]) => bodies.map(([name, body, config]) => [how, name, send, body, config] as const));

  it.each(calls)("%s: %s", async (_how, _name, send, body, config) => {
    const seen: { method: string; text: string; contentType: string | null }[] = [];
    server.use(
      http.all(URL, async ({ request }) => {
        seen.push({ method: request.method, text: await request.text(), contentType: request.headers.get("content-type") });
        return HttpResponse.json({ ok: true });
      }),
    );
    await send(reference, body(), config);
    await send(apiClient, body(), config);
    expect(seen).toHaveLength(2);
    expect(seen[1].method).toBe(seen[0].method);
    expect(withoutBoundary(seen[1])).toEqual(withoutBoundary(seen[0]));
  });

  it("each call above reaches the server with its own method", async () => {
    const methods: string[] = [];
    server.use(
      http.all(URL, ({ request }) => {
        methods.push(request.method);
        return HttpResponse.json({ ok: true });
      }),
    );
    for (const [, send] of senders) await send(apiClient, { a: 1 }, undefined);
    expect(methods).toEqual(["POST", "PUT", "PATCH", "QUERY", "DELETE", "POST"]);
  });

  it("the array's objects keep every key, since axios copies only the array", async () => {
    const seen = captureBodies("post");
    await apiClient.post(PATH, [built([["constructor", "in-array"], ["__proto__", "too"]])]);
    expect(seen[0].text).toBe('[{"constructor":"in-array","__proto__":"too"}]');
  });
});

describe("bodyAsBuilt", () => {
  it("writes exactly the objects axios copies, and leaves every other body alone", () => {
    expect(copiedByAxios({})).toBe(true);
    expect(copiedByAxios(Object.create(null))).toBe(true);
    expect(copiedByAxios([])).toBe(false);
    expect(copiedByAxios("{}")).toBe(false);
    expect(copiedByAxios(null)).toBe(false);
    expect(copiedByAxios(undefined)).toBe(false);
    expect(copiedByAxios(new FormData())).toBe(false);
    expect(copiedByAxios(new URLSearchParams())).toBe(false);
    expect(copiedByAxios(new Blob([]))).toBe(false);
    expect(copiedByAxios(new Date(0))).toBe(false);
    expect(copiedByAxios(new Uint8Array(1))).toBe(false);
    expect(bodyAsBuilt({ a: 1 })).toBe('{"a":1}');
    expect(bodyAsBuilt({ a: 1 }, { headers: { "Content-Type": "application/json; charset=utf-8" } })).toBe('{"a":1}');
    const object = { a: 1 };
    expect(bodyAsBuilt(object, { headers: { "content-type": "multipart/form-data" } })).toBe(object);
  });
});

describe("the config client sends every body exactly as built", () => {
  function wrapper({ children }: { children: ReactNode }) {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  it("a settings save carries every key it was given", async () => {
    useConfigStore.setState({ configToken: "t" });
    const seen: string[] = [];
    server.use(
      http.put("/api/config/settings", async ({ request }) => {
        seen.push(await request.text());
        return HttpResponse.json({ ok: true });
      }),
    );
    const values = built([
      ["constructor", "c"],
      ["AUTH_METHOD", "local"],
    ]) as Record<string, string>;
    const { result } = renderHook(() => useSaveConfigSettings(), { wrapper });

    result.current.mutate(values);

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(seen).toEqual(['{"values":{"constructor":"c","AUTH_METHOD":"local"}}']);
  });
});
