import { AxiosError, CanceledError, type AxiosResponse } from "axios";
import { describe, it, expect } from "vitest";

import { UNREADABLE_ANSWER_CODE } from "@/api/answerGuard";
import { isUsableApiTokenCreated } from "@/api/apiTokens";
import { isUsableWebhookCreated } from "@/api/webhooks";
import { REFUSES_WITH_4XX_OR_503, UnusableAnswerError } from "@/lib/removalOutcome";

// The failures of a create request that returns a one-time value, read as
// "the server refused and created nothing" or "it may have created it"
// (IAM-APITOK-13, INTEG-UI-8).

function answered(status: number, data: unknown = {}): AxiosError {
  return new AxiosError("failed", "ERR_BAD_RESPONSE", undefined, undefined, {
    status,
    data,
  } as AxiosResponse);
}

describe("REFUSES_WITH_4XX_OR_503", () => {
  // Every 4xx: both routes refuse before they write anything.
  const REFUSALS = Array.from({ length: 100 }, (_, i) => 400 + i);

  it.each(REFUSALS)("a %i is a refusal: nothing was created", (status) => {
    expect(REFUSES_WITH_4XX_OR_503(answered(status))).toBe(false);
  });

  it.each([
    ["a sentence", { detail: "The signing key could not be stored" }],
    ["a structured refusal", { detail: { error: "l3_config_unavailable" } }],
  ])("a 503 a service wrote, with %s, is a refusal", (_what, data) => {
    expect(REFUSES_WITH_4XX_OR_503(answered(503, data))).toBe(false);
  });

  // The gateway's own page, a proxy's, or a body cut short promises nothing.
  it.each([
    ["no body", undefined],
    ["an empty body", ""],
    ["the gateway's text", "no available server"],
    ["a page", "<html>Service Unavailable</html>"],
    ["JSON with no detail", { message: "Service Unavailable" }],
    ["a blank detail", { detail: "  " }],
    ["a null detail", { detail: null }],
  ])("a 503 with %s leaves the outcome unknown", (_what, data) => {
    expect(REFUSES_WITH_4XX_OR_503(answered(503, data))).toBe(true);
  });

  it.each([500, 501, 502, 504, 505, 507, 599])("a %i leaves the outcome unknown", (status) => {
    expect(REFUSES_WITH_4XX_OR_503(answered(status))).toBe(true);
  });

  // Only a 4xx or a 503 is a refusal; a status outside 4xx and 5xx that
  // reaches the caller as a failure is not one either route answers, so it
  // proves nothing was created. The edges of the 4xx range are here too.
  it.each([100, 101, 103, 199, 200, 204, 299, 300, 301, 302, 304, 307, 308, 399, 600, 0])(
    "a %i, neither a 4xx nor a 503, leaves the outcome unknown",
    (status) => {
      expect(REFUSES_WITH_4XX_OR_503(answered(status))).toBe(true);
    },
  );

  it.each([
    ["a network error", new AxiosError("Network Error", "ERR_NETWORK")],
    ["a timeout", new AxiosError("timeout", "ECONNABORTED")],
    ["a cancelled request", new CanceledError()],
    ["an answer the client could not read", new AxiosError("unreadable", UNREADABLE_ANSWER_CODE)],
    ["a 2xx without a usable value", new UnusableAnswerError()],
    ["an error that is not a request's", new Error("boom")],
    ["nothing at all", undefined],
  ])("%s leaves the outcome unknown", (_case, err) => {
    expect(REFUSES_WITH_4XX_OR_503(err)).toBe(true);
  });
});

describe("the usable-answer checks", () => {
  const TOKEN = { id: "t", name: "n", principal_id: "p", role: "user", expires_at: null, token: "raw" };
  const HOOK = {
    id: "w",
    target_url: "https://x",
    event_types: ["reservation.created"],
    is_active: true,
    description: null,
    created_by: null,
    created_at: "2030-01-01T00:00:00Z",
    secret: "key",
  };

  it("accept a full answer, an expiry string, and an absent description", () => {
    expect(isUsableApiTokenCreated(TOKEN)).toBe(true);
    expect(isUsableApiTokenCreated({ ...TOKEN, expires_at: "2031-01-01T00:00:00Z" })).toBe(true);
    expect(isUsableWebhookCreated(HOOK)).toBe(true);
    expect(isUsableWebhookCreated({ ...HOOK, description: "d" })).toBe(true);
    const { description: _d, ...noDescription } = HOOK;
    expect(isUsableWebhookCreated(noDescription)).toBe(true);
  });

  it.each([
    ["an empty object", {}],
    ["null", null],
    ["a list", [TOKEN]],
    ["a token that is not a string", { ...TOKEN, token: 42 }],
    ["an empty token", { ...TOKEN, token: "" }],
    ["no token", { ...TOKEN, token: undefined }],
    ["a name that is an object", { ...TOKEN, name: { text: "n" } }],
    ["a principal that is a number", { ...TOKEN, principal_id: 7 }],
    ["a role that is null", { ...TOKEN, role: null }],
    ["an expiry that is a number", { ...TOKEN, expires_at: 1 }],
  ])("a token answer with %s is refused", (_case, answer) => {
    expect(isUsableApiTokenCreated(answer)).toBe(false);
  });

  it.each([
    ["an empty object", {}],
    ["a key that is not a string", { ...HOOK, secret: 42 }],
    ["an empty key", { ...HOOK, secret: "" }],
    ["a URL that is an object", { ...HOOK, target_url: { href: "https://x" } }],
    ["events that are not a list", { ...HOOK, event_types: "reservation.created" }],
    ["an event that is not a string", { ...HOOK, event_types: [1] }],
    ["a description that is a number", { ...HOOK, description: 3 }],
  ])("a webhook answer with %s is refused", (_case, answer) => {
    expect(isUsableWebhookCreated(answer)).toBe(false);
  });
});
