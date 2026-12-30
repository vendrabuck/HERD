import { ReadFailure, type FailableQuery } from "@/components/ui/ReadFailure";

/**
 * Said where an AI button or tab would stand when `GET /ai/status` failed
 * (AI-UI-1): whether AI is on is then not known, so the control is left out,
 * and this says why instead of leaving a gap that reads as "there is no AI".
 */
export function AIStatusFailure({
  query,
  className,
}: {
  query: FailableQuery<unknown>;
  className?: string;
}) {
  return (
    <ReadFailure
      what="the AI status"
      query={query}
      note="AI features stay hidden until it loads."
      className={className}
    />
  );
}
