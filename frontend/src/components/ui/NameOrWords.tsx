import type { NameLabel } from "@/lib/nameLabels";

type NameOrWordsProps = {
  label: NameLabel;
  /** The words report a problem the reader should fix: amber, not gray. */
  warning?: boolean;
} & (
  | {
      /** What the id is of, as the tooltip says it: `Group id <id>`. */
      kind: string;
      id: string;
    }
  /** Words that stand for several things at once (`Deleted devices`) have no id. */
  | { kind?: undefined; id?: undefined }
);

/**
 * A thing's name, or the fixed words that stand where it belongs (issue #2152).
 * The words are gray (amber as a `warning`) and carry the id in their tooltip,
 * for support, as the Wiring tab's switch heading does; the id is never part of
 * a name.
 */
export function NameOrWords({ label, kind, id, warning = false }: NameOrWordsProps) {
  if (label.named) return <span>{label.text}</span>;
  return (
    <span
      className={`${warning ? "text-amber-600" : "text-gray-500"} font-normal`}
      title={id === undefined ? undefined : `${kind} id ${id}`}
    >
      {label.text}
    </span>
  );
}
