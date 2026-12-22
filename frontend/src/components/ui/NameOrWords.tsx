import type { NameLabel } from "@/lib/nameLabels";

interface NameOrWordsProps {
  label: NameLabel;
  /** What the id is of, as the tooltip says it: `Group id <id>`. */
  kind: string;
  id: string;
}

/**
 * A thing's name, or the fixed words that stand where it belongs (issue #2152).
 * The words are gray and carry the id in their tooltip, for support, as the
 * Wiring tab's switch heading does; the id is never part of a name.
 */
export function NameOrWords({ label, kind, id }: NameOrWordsProps) {
  if (label.named) return <span>{label.text}</span>;
  return (
    <span className="text-gray-500 font-normal" title={`${kind} id ${id}`}>
      {label.text}
    </span>
  );
}
