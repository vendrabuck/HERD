import { cn } from "@/lib/cn";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";

/** A port's name inside a sentence or a row the port picker writes (CONVENTIONS, Toasts). */
export function PortName({ name, className }: { name: string; className?: string }) {
  return <bdi className={cn(BREAK_ANYWHERE_CLASS, className)}>{containedText(name)}</bdi>;
}
