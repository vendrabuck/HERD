import type { ReactNode } from "react";
import { cn } from "@/lib/cn";
import { PAGE_WORDS } from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";

/**
 * A name or a value exactly as it is stored: its spaces kept, wrapped, never shortened. It
 * stands in a box in the fixed-width font and is announced as a value, and no word of the
 * page is either, so a stored text that says "missing" cannot read as the page saying so
 * (AI-PLAN-20). An empty one is said in the page's words, since an empty box shows nothing.
 */
export function StoredText({ children }: { children: string }) {
  if (children === "") return <span className="text-gray-600">{PAGE_WORDS.emptyText}</span>;
  return (
    // `relative` keeps the hidden word inside the box it belongs to.
    <span
      data-stored
      className={cn("relative inline-block max-w-full px-1 rounded border border-gray-300 bg-white font-mono text-gray-900", BREAK_ANYWHERE_CLASS)}
    >
      <span className="sr-only">value </span>
      <bdi className={cn("whitespace-break-spaces", BREAK_ANYWHERE_CLASS)}>{children}</bdi>
    </span>
  );
}

const NOTE_TONES = { look: "bg-amber-100 text-amber-800", change: "bg-blue-100 text-blue-800" };

/** What the page says of the value above it: a list, which no stored text can put itself in. */
export function Notes({ children }: { children: ReactNode }) {
  return (
    <ul role="list" className="mt-1 space-y-1 empty:hidden">
      {children}
    </ul>
  );
}

export function Note({ tone, children }: { tone: keyof typeof NOTE_TONES; children: ReactNode }) {
  return (
    <li className={cn("w-fit text-xs font-normal px-1.5 py-0.5 rounded", BREAK_ANYWHERE_CLASS, NOTE_TONES[tone])}>{children}</li>
  );
}
