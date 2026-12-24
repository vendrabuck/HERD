import { AxiosError, AxiosHeaders, CanceledError } from "axios";
import { describe, expect, it } from "vitest";
import { aiCommitFailure, commitOutcomeUnknown } from "@/lib/aiCommitFailure";

const SENTENCE = "A sentence of the service.";

function answered(status: number, data: unknown): AxiosError {
  const config = { headers: new AxiosHeaders() };
  return new AxiosError("x", "ERR_BAD_RESPONSE", config, null, {
    status,
    data,
    statusText: "",
    headers: {},
    config,
  });
}

const failure = (err: unknown) => aiCommitFailure(err, "Lab A", () => undefined);
const UNKNOWN = commitOutcomeUnknown("Lab A");

// Issue #2321, over the whole space: every status, with the service's sentence and without.
describe("aiCommitFailure", () => {
  it("says that a commit failed only when the server said so, for every status", () => {
    const wrong: string[] = [];
    for (let status = 100; status <= 599; status++) {
      const refused = (status >= 400 && status <= 499) || status === 503;
      const bare = failure(answered(status, "a gateway's page"));
      const said = failure(answered(status, { detail: SENTENCE }));
      const bareText = refused ? "Commit failed" : UNKNOWN.text;
      const saidText =
        status === 502 ? SENTENCE : status >= 400 ? `Commit failed: ${SENTENCE}` : UNKNOWN.text;
      if (bare.text !== bareText || bare.stays === refused) wrong.push(`${status} bare`);
      if (said.text !== saidText || said.stays !== (status < 400 || status === 502)) {
        wrong.push(`${status} with a sentence`);
      }
    }
    expect(wrong).toEqual([]);
  });

  it.each([
    ["a network error", new AxiosError("Network Error", "ERR_NETWORK")],
    ["a timeout in the browser", new AxiosError("timeout of 1ms exceeded", "ECONNABORTED")],
    ["a cancelled request", new CanceledError()],
    ["an answer that could not be read", new AxiosError("x", "ERR_UNREADABLE_ANSWER")],
    ["an error that is no request's", new TypeError("x")],
    ["nothing", undefined],
  ])("does not know the outcome after %s", (_case, err) => {
    expect(failure(err)).toEqual(UNKNOWN);
  });
});
