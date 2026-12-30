import { LoadErrorNotice } from "@/components/ui/LoadError";
import type { PortSideLoadError } from "./usePortAvailability";

/** The one notice for a failed refresh (CONVENTIONS, Load failures), for one device's ports. */
export function RefreshFailedNotice({ failure }: { failure: PortSideLoadError }) {
  return (
    <LoadErrorNotice
      what={failure.what}
      query={{
        data: true,
        isError: true,
        error: failure.error,
        isFetching: failure.retrying,
        refetch: failure.retry,
      }}
      className="m-2 flex-col items-start gap-2"
    />
  );
}
