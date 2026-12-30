import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ReadFailure, UnreadChoicesOption, type FailableQuery } from "@/components/ui/ReadFailure";

const failed = (over: Partial<FailableQuery<string[]>> = {}): FailableQuery<string[]> => ({
  data: undefined,
  isError: true,
  error: { response: { status: 503, data: { detail: "restarting" } } },
  isFetching: false,
  refetch: vi.fn(),
  errorUpdateCount: 1,
  dataUpdatedAt: 0,
  fetchStatus: over.isFetching ? "fetching" : "idle",
  ...over,
});
/** The same query while a new attempt is out: TanStack Query takes the error back. */
const askingAgain = (over: Partial<FailableQuery<string[]>> = {}) =>
  failed({ isError: false, error: null, isFetching: true, ...over });

const button = () => screen.getByRole("button", { name: /^(Retry loading things|Retrying\.\.\.)$/ });

describe("ReadFailure", () => {
  it("an attempt nobody asked for (a poll) leaves the strip and its button as they are", () => {
    const { rerender } = render(<ReadFailure what="things" query={failed()} />);
    const strip = screen.getByRole("alert");
    const before = strip.outerHTML;
    rerender(<ReadFailure what="things" query={askingAgain()} />);
    expect(screen.getByRole("alert")).toBe(strip);
    expect(strip.outerHTML).toBe(before);
  });

  it("Retry reads Retrying... until its own attempt ends, and not through the poll after it", () => {
    const query = failed();
    const { rerender } = render(<ReadFailure what="things" query={query} />);
    fireEvent.click(button());
    expect(query.refetch).toHaveBeenCalledTimes(1);
    rerender(<ReadFailure what="things" query={askingAgain()} />);
    expect(button()).toHaveTextContent("Retrying...");
    rerender(<ReadFailure what="things" query={failed({ errorUpdateCount: 2 })} />);
    expect(button()).toHaveTextContent("Retry");
    rerender(<ReadFailure what="things" query={askingAgain({ errorUpdateCount: 2 })} />);
    expect(button()).toHaveTextContent(/^Retry$/);
  });

  it("the refresh notice too stays as it is through a poll, and reads Retrying... for its own Retry only", () => {
    const stale = { data: ["x"], errorUpdateCount: 1 };
    const query = failed(stale);
    const { rerender } = render(<ReadFailure what="things" query={query} />);
    const strip = screen.getByRole("status");
    const before = strip.outerHTML;
    // With data the error stays while a new attempt is out.
    rerender(<ReadFailure what="things" query={failed({ ...stale, isFetching: true })} />);
    expect(strip.outerHTML).toBe(before);
    rerender(<ReadFailure what="things" query={query} />);
    fireEvent.click(button());
    expect(query.refetch).toHaveBeenCalledTimes(1);
    rerender(<ReadFailure what="things" query={failed({ ...stale, isFetching: true })} />);
    expect(button()).toHaveTextContent("Retrying...");
    rerender(<ReadFailure what="things" query={failed({ ...stale, errorUpdateCount: 2, isFetching: true })} />);
    expect(button()).toHaveTextContent(/^Retry$/);
  });

  it("an answer of another shape ends the wait of a Retry too", () => {
    const isValid = (data: string[]) => Array.isArray(data);
    const bad = { isError: false, error: null, data: {} as string[] };
    const { rerender } = render(
      <ReadFailure what="things" isValid={isValid} query={failed({ ...bad, dataUpdatedAt: 1 })} />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("The server's answer could not be read.");
    fireEvent.click(button());
    rerender(<ReadFailure what="things" isValid={isValid} query={failed({ ...bad, dataUpdatedAt: 1, isFetching: true })} />);
    expect(button()).toHaveTextContent("Retrying...");
    rerender(<ReadFailure what="things" isValid={isValid} query={failed({ ...bad, dataUpdatedAt: 2, isFetching: true })} />);
    expect(button()).toHaveTextContent(/^Retry$/);
  });

  it("another thing starts without the failure of the one before it", () => {
    const { rerender } = render(<ReadFailure what="things" of="a" query={failed()} />);
    rerender(<ReadFailure what="things" of="b" query={askingAgain()} />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("with an earlier answer on screen it is the refresh notice, and with a good one nothing", () => {
    const { rerender, container } = render(<ReadFailure what="things" query={failed({ data: ["x"] })} />);
    expect(screen.getByRole("status")).toHaveTextContent("Could not refresh things. restarting");
    rerender(<ReadFailure what="things" query={failed({ data: ["x"], isError: false, error: null })} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("UnreadChoicesOption", () => {
  it.each([
    ["out", { data: undefined, isError: false }, "Loading choices..."],
    ["failed", { data: undefined, isError: true }, "Choices could not be loaded"],
    ["read, and a later refresh failed", { data: ["x"], isError: true }, undefined],
    ["read and empty", { data: [], isError: false }, undefined],
  ])("a list that is %s", (_state, query, text) => {
    render(
      <select>
        <UnreadChoicesOption<string[]> query={query} />
      </select>,
    );
    const option = screen.queryByRole("option");
    if (text === undefined) expect(option).not.toBeInTheDocument();
    else {
      expect(option).toHaveTextContent(text);
      expect(option).toBeDisabled();
    }
  });
});
