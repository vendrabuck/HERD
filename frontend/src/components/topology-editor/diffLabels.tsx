import type { ReactNode } from "react";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";

/** Operator text (a port's or a device's name) in a diff line, in its own <bdi> (issue #1854). */
export function named(text: string): ReactNode {
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(text)}</bdi>;
}

/** A line of the canvas in a diff: its layer and its ports. */
export function edgeLabel(edge: { data?: unknown }): ReactNode {
  const data = edge.data as
    | { layer?: string; source_port_name?: string | null; target_port_name?: string | null }
    | undefined;
  // A stored name that is not text reads as its String() form, as the
  // template string this replaced read it. With neither name present (null
  // or absent, both valid stored shapes) the line reads "unnamed ports".
  const single = data?.source_port_name ?? data?.target_port_name;
  const ports =
    data?.source_port_name && data?.target_port_name ? (
      <>
        {named(String(data.source_port_name))} - {named(String(data.target_port_name))}
      </>
    ) : single == null ? (
      "unnamed ports"
    ) : (
      named(String(single))
    );
  return (
    <>
      {data?.layer ?? "?"}: {ports}
    </>
  );
}
