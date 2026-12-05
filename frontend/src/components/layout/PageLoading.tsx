import { SkeletonRows } from "@/components/ui/Skeleton";

/**
 * What AppLayout's main region shows while a lazy page's chunk loads (issue
 * #1340). It stands in for the page only: the header and navigation stay.
 * A named status region, so a screen reader hears that the page is loading.
 */
export function PageLoading() {
  return (
    <div role="status" aria-label="Loading page" className="h-full overflow-y-auto p-6">
      <p className="text-sm text-gray-500">Loading page...</p>
      <SkeletonRows rows={4} />
    </div>
  );
}
