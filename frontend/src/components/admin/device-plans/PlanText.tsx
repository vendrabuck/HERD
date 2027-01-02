import { useEffect, useRef, type ReactNode } from "react";
import { cn } from "@/lib/cn";
import { NO_SECRETS_TEXT, textLength } from "@/lib/devicePlans";
import { isFocusLoose } from "@/lib/looseFocus";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";

const TONES = {
  error: "border-red-200 bg-red-50 text-red-700",
  warning: "border-amber-200 bg-amber-50 text-amber-800",
};

/** A strip of the page that says how a request ended or what to look at. */
export function PlanNotice({ tone, children }: { tone: keyof typeof TONES; children: ReactNode }) {
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={cn("px-4 py-3 rounded-lg border text-sm", TONES[tone], BREAK_ANYWHERE_CLASS)}
    >
      {children}
    </div>
  );
}

/**
 * How a request the person sent ended without what they asked for. Its button is off while
 * the request is out, and a browser takes the focus from it then, so the focus comes here;
 * a person who went on to another control keeps it there. What it says can change while it
 * stays on screen, and with it its `tone`: the focus stays on it then.
 */
export function EndNotice({ tone = "error", children }: { tone?: keyof typeof TONES; children: ReactNode }) {
  const notice = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (isFocusLoose()) notice.current?.focus();
  }, []);
  return (
    <div ref={notice} tabIndex={-1} className="rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500">
      <PlanNotice tone={tone}>{children}</PlanNotice>
    </div>
  );
}

/**
 * A box for text the model reads: its label, what must not be pasted into it, and how much
 * of its limit is used. Text over the limit stays as typed and is never cut; the caller
 * holds its button (`isTooLong`).
 */
export function ModelTextBox({
  id,
  label,
  hint,
  warning = NO_SECRETS_TEXT,
  value,
  onChange,
  max,
  rows,
  disabled,
}: {
  id: string;
  label: string;
  hint: string;
  /** What must not be pasted, where the text does not go into a plan. */
  warning?: string;
  value: string;
  onChange: (value: string) => void;
  max: number;
  rows: number;
  disabled: boolean;
}) {
  const used = textLength(value);
  return (
    <div>
      <label htmlFor={id} className="block text-sm font-medium text-gray-700 mb-1">
        {label}
      </label>
      <p id={`${id}-hint`} className="text-xs text-gray-600 mb-1">
        {hint}
      </p>
      <p id={`${id}-secrets`} className="text-xs text-amber-800 mb-1">
        {warning}
      </p>
      <textarea
        id={id}
        rows={rows}
        value={value}
        disabled={disabled}
        spellCheck={false}
        autoComplete="off"
        aria-describedby={`${id}-secrets ${id}-hint ${id}-length`}
        aria-invalid={used > max || undefined}
        onChange={(e) => onChange(e.target.value)}
        className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100"
      />
      <p id={`${id}-length`} className={cn("text-xs", used > max ? "text-red-700" : "text-gray-500")}>
        {used} of {max} characters{used > max && ". Shorten the text to send it."}
      </p>
    </div>
  );
}

/** The lines the credential mask cut, with their text while the page still has it. */
export function MaskedLines({
  lines,
  text,
  of = "the plan",
}: {
  lines: readonly number[];
  text: string | null;
  /** What to compare the lines with. */
  of?: string;
}) {
  if (lines.length === 0) return null;
  const held = text?.split("\n");
  return (
    <PlanNotice tone="warning">
      <p>
        HERD hid a credential from the AI model, and with it the rest of {lines.length === 1 ? "its line" : "each line"}:{" "}
        {lines.length === 1 ? "line" : "lines"} {lines.join(", ")} of the text. Check what {of} says of{" "}
        {lines.length === 1 ? "it" : "them"}. Next time leave a password out, or put it last on its line.
      </p>
      {held && (
        <ul className="mt-2 font-mono text-xs">
          {lines.map((line) => (
            <li key={line} className="whitespace-pre-wrap">
              {line}: <bdi>{held[line - 1] ?? ""}</bdi>
            </li>
          ))}
        </ul>
      )}
    </PlanNotice>
  );
}
