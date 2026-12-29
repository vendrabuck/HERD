import { HttpResponse } from "msw";

/**
 * Every kind of answer to a topology Save or Restore that is no usable one, as
 * [name, the answer]. `answered` is the topology a usable answer would hold: the
 * kinds that are nearly one are made from it.
 */
export function lostTopologyAnswers(answered: Record<string, unknown>): Array<[string, () => Response]> {
  const { revision: _revision, ...withoutRevision } = answered;
  const { canvas_data: _canvas, ...withoutCanvas } = answered;
  return [
    ["a 500", () => HttpResponse.json({ detail: "Internal Server Error" }, { status: 500 })],
    ["a gateway 502", () => HttpResponse.json({}, { status: 502 })],
    ["a 503", () => HttpResponse.json({ detail: "Service unavailable" }, { status: 503 })],
    ["a gateway 504", () => HttpResponse.json({}, { status: 504 })],
    ["no answer (a dropped connection)", () => HttpResponse.error()],
    [
      "an unreadable answer (HTML with a 200)",
      () => new HttpResponse("<html></html>", { headers: { "content-type": "text/html" } }),
    ],
    ["a 200 with an empty body", () => new HttpResponse(null, { status: 200 })],
    ["a 204", () => new HttpResponse(null, { status: 204 })],
    ["a 200 of null", () => HttpResponse.json(null)],
    ["a 200 of a list", () => HttpResponse.json([answered])],
    ["a JSON answer that is not a topology", () => HttpResponse.json({ ok: true })],
    // A topology answer is usable only with a whole-number revision, which the
    // next Save names (TOPO-UI-37).
    ["a topology answer with no revision", () => HttpResponse.json(withoutRevision)],
    [
      "a topology answer whose revision is text",
      () => HttpResponse.json({ ...answered, revision: String(answered.revision) }),
    ],
    [
      "a topology answer whose revision is not a whole number",
      () => HttpResponse.json({ ...answered, revision: 4.5 }),
    ],
    ["a topology answer whose revision is null", () => HttpResponse.json({ ...answered, revision: null })],
    ["a topology answer with no canvas field", () => HttpResponse.json(withoutCanvas)],
    ["a topology answer whose canvas is a list", () => HttpResponse.json({ ...answered, canvas_data: [] })],
    ["a topology answer whose canvas is text", () => HttpResponse.json({ ...answered, canvas_data: "{}" })],
    ["a topology answer with no id", () => HttpResponse.json({ ...answered, id: undefined })],
  ];
}
