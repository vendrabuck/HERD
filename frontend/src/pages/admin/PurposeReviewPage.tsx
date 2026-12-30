import { useId, useMemo, useState } from "react";
import toast from "react-hot-toast";
import {
  useAcceptPurposeSuggestion,
  useBackfillPurposeClassification,
  useDismissPurposeSuggestion,
  usePurposeCategories,
  usePurposeReview,
} from "@/api/reservations";
import { useAllUsers } from "@/api/admin";
import { Card } from "@/components/ui/Card";
import { EmptyState } from "@/components/ui/EmptyState";
import { SkeletonRows } from "@/components/ui/Skeleton";
import { Pagination } from "@/components/ui/Pagination";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { PurposeCategoryTag } from "@/components/reservations/PurposeCategoryTag";
import { ValuesWithheldBadge } from "@/components/devices/ValuesWithheldBadge";
import {
  isCategoryAnswer,
  purposeCategoryChoices,
  purposeCategoryLabel,
} from "@/lib/purposeCategories";
import { suggestionDistribution, suggestionTopCategory } from "@/lib/purposeClassify";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import { NameOrWords } from "@/components/ui/NameOrWords";
import { userLabel, type NameLabel } from "@/lib/nameLabels";
import { loadState, type LoadableQuery } from "@/lib/loadState";
import type { PurposeCategoriesResponse, PurposeReviewItem } from "@/types/reservation.types";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";

const ACCEPT_ANSWER_LOST_TEXT = answerLostText("the suggestion may have been accepted");
const DISMISS_ANSWER_LOST_TEXT = answerLostText("the suggestion may have been dismissed");
const BACKFILL_ANSWER_LOST_TEXT = answerLostText("the reservations may have been marked for classification");

// Admin review surface for AI purpose suggestions (issue #646 phase 2, ADR
// 0013 point 10). Lists reservations that carry a suggestion still awaiting
// accept/dismiss, grouped by top suggested category.

const PAGE_SIZE = 20;

export function PurposeReviewPage() {
  const [skip, setSkip] = useState(0);
  const [categoryFilter, setCategoryFilter] = useState("");
  // Optimistic per-row removal: a row hides the instant its action is
  // clicked, before the server confirms, and comes back if the call fails.
  const [removedIds, setRemovedIds] = useState<Record<string, boolean>>({});

  const reviewQuery = usePurposeReview(skip, PAGE_SIZE, categoryFilter || undefined);
  const { data } = reviewQuery;
  const categoriesQuery = usePurposeCategories();
  const categories = purposeCategoryChoices(categoriesQuery);
  const usersQuery = useAllUsers();

  const accept = useAcceptPurposeSuggestion();
  const dismiss = useDismissPurposeSuggestion();
  const backfill = useBackfillPurposeClassification();

  const items = (data?.items ?? []).filter((item) => !removedIds[item.reservation_id]);
  const state = loadState(reviewQuery, () => items.length === 0);
  const total = data?.total ?? 0;

  // Rows are grouped by the top category the answer shows. A row with none shown
  // goes under one of two fixed headings: "Suggestion not shown" when the answer
  // withheld part of its suggestion (RES-PURPOSE-17), "No suggestion" otherwise.
  // The map key carries a prefix so a category named like a fixed heading's key
  // never shares its group.
  const groups = useMemo(() => {
    const byKey = new Map<string, { heading: string; rows: PurposeReviewItem[] }>();
    for (const item of items) {
      const top = suggestionTopCategory(item.purpose_suggestion);
      const [key, heading] =
        top !== null
          ? [`category:${top}`, purposeCategoryLabel(top)]
          : item.purpose_suggestion_withheld === true
            ? ["withheld", "Suggestion not shown"]
            : ["none", "No suggestion"];
      const group = byKey.get(key);
      if (group) group.rows.push(item);
      else byKey.set(key, { heading, rows: [item] });
    }
    return Array.from(byKey.entries())
      .map(([key, group]) => ({ key, ...group }))
      .sort((a, b) => b.rows.length - a.rows.length);
  }, [items]);

  const hide = (id: string) => setRemovedIds((prev) => ({ ...prev, [id]: true }));
  const restore = (id: string) =>
    setRemovedIds((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });

  const handleAccept = async (id: string, purposeCategory: string | null) => {
    hide(id);
    try {
      await accept.mutateAsync({ id, purposeCategory });
      toast.success("Accepted");
    } catch (err) {
      restore(id);
      toastWriteFailure(err, ACCEPT_ANSWER_LOST_TEXT, "Failed to accept suggestion");
    }
  };

  const handleDismiss = async (id: string) => {
    hide(id);
    try {
      await dismiss.mutateAsync(id);
      toast.success("Dismissed");
    } catch (err) {
      restore(id);
      toastWriteFailure(err, DISMISS_ANSWER_LOST_TEXT, "Failed to dismiss suggestion");
    }
  };

  const handleBackfill = async () => {
    try {
      const result = await backfill.mutateAsync();
      toast.success(`Marked ${result.marked} reservations for classification`);
    } catch (err) {
      toastWriteFailure(err, BACKFILL_ANSWER_LOST_TEXT, "Failed to classify history");
    }
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8 space-y-4">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-gray-900">Purpose Review</h2>
          <button
            type="button"
            onClick={handleBackfill}
            disabled={backfill.isPending}
            className="text-sm px-3 py-1.5 rounded bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {backfill.isPending ? "Classifying..." : "Classify history"}
          </button>
        </div>

        <p className="text-sm text-gray-600">
          A finished reservation with no suggestion can be classified from its detail view on the
          Reservations page.
        </p>

        <div className="flex items-center gap-2">
          <label htmlFor="purpose-review-category" className="text-sm text-gray-600">
            Category
          </label>
          <select
            id="purpose-review-category"
            value={categoryFilter}
            onChange={(e) => {
              setCategoryFilter(e.target.value);
              setSkip(0);
            }}
            className="border border-gray-300 rounded-lg px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          >
            <option value="">All</option>
            {categories.map((c) => (
              <option key={c} value={c}>
                {purposeCategoryLabel(c)}
              </option>
            ))}
            <UnreadChoicesOption query={categoriesQuery} isValid={isCategoryAnswer} />
          </select>
        </div>
        <ReadFailure
          what="the purpose categories"
          query={categoriesQuery}
          isValid={isCategoryAnswer}
          note="The Category filter and Accept as... have no categories to choose from until they load."
        />

        <LoadErrorNotice what="the review queue" query={reviewQuery} className="mb-3" />
        {state === "loading" ? (
          <Card>
            <SkeletonRows rows={5} />
          </Card>
        ) : state === "error" ? (
          <LoadError
            what="the review queue"
            error={reviewQuery.error}
            onRetry={() => void reviewQuery.refetch()}
            retrying={reviewQuery.isFetching}
          />
        ) : state === "empty" ? (
          <Card>
            <EmptyState>Nothing to review</EmptyState>
          </Card>
        ) : (
          <div className="space-y-3">
            {groups.map((group) => (
              <details
                key={group.key}
                open
                className="bg-white rounded-lg border border-gray-200 shadow-sm overflow-hidden"
              >
                <summary className="px-4 py-3 border-b border-gray-200 cursor-pointer text-sm font-semibold text-gray-900 flex items-center justify-between list-none">
                  <span>{group.heading}</span>
                  <span className="text-xs font-normal text-gray-500">{group.rows.length}</span>
                </summary>
                <ul className="divide-y divide-gray-100">
                  {group.rows.map((item) => (
                    <PurposeReviewRow
                      key={item.reservation_id}
                      item={item}
                      categories={categories}
                      categoriesQuery={categoriesQuery}
                      owner={userLabel(item.user_id, usersQuery)}
                      onAccept={(category) => handleAccept(item.reservation_id, category)}
                      onDismiss={() => handleDismiss(item.reservation_id)}
                    />
                  ))}
                </ul>
              </details>
            ))}
          </div>
        )}

        <Pagination total={total} skip={skip} limit={PAGE_SIZE} onPageChange={setSkip} />
      </div>
    </div>
  );
}

// Why Accept is disabled on a row whose answer shows no top category.
const ACCEPT_UNAVAILABLE_REASON = "The suggested category is not shown";

function PurposeReviewRow({
  item,
  categories,
  categoriesQuery,
  owner,
  onAccept,
  onDismiss,
}: {
  item: PurposeReviewItem;
  categories: string[];
  categoriesQuery: LoadableQuery<PurposeCategoriesResponse>;
  owner: NameLabel;
  onAccept: (category: string | null) => void;
  onDismiss: () => void;
}) {
  const distribution = suggestionDistribution(item.purpose_suggestion).slice(0, 3);
  const rationale = item.purpose_suggestion?.rationale;
  // Accept takes the suggestion's own top category, read on the server from the
  // stored row (RES-PURPOSE-10). An answer with keys withheld (RES-PURPOSE-17)
  // that holds no top category has nothing the admin saw to accept, so only an
  // explicit category (Accept as...) or Dismiss is offered.
  const acceptable = suggestionTopCategory(item.purpose_suggestion) !== null;
  // The reason a disabled Accept gives is shown as text in the row and named by
  // its aria-describedby: a keyboard user never reaches a disabled button's title.
  const acceptReasonId = useId();
  const start = new Date(item.start_time).toLocaleDateString();
  const end = new Date(item.end_time).toLocaleDateString();

  return (
    <li className="px-4 py-3 space-y-2">
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="text-sm text-gray-900">{item.purpose || "-"}</p>
          <p className="text-xs text-gray-500">
            <NameOrWords label={owner} kind="User" id={item.user_id} /> - {start} to {end} - {item.device_count} device
            {item.device_count === 1 ? "" : "s"}
          </p>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <StatusBadge status={item.status} />
          {item.purpose_category && <PurposeCategoryTag category={item.purpose_category} />}
          {item.purpose_suggestion_withheld === true && <ValuesWithheldBadge />}
        </div>
      </div>
      {distribution.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5" title={rationale}>
          {distribution.map((d, i) => (
            <span
              key={d.category}
              className={`text-xs px-1.5 py-0.5 rounded ${
                i === 0 ? "bg-blue-100 text-blue-800 font-medium" : "bg-blue-50 text-blue-700"
              }`}
            >
              {purposeCategoryLabel(d.category)} {Math.round(d.probability * 100)}%
            </span>
          ))}
        </div>
      )}
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={() => onAccept(null)}
          disabled={!acceptable}
          title={acceptable ? undefined : ACCEPT_UNAVAILABLE_REASON}
          aria-describedby={acceptable ? undefined : acceptReasonId}
          className="text-xs px-2.5 py-1 rounded bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed disabled:hover:bg-blue-600"
        >
          Accept
        </button>
        <select
          aria-label="Accept a different category"
          defaultValue=""
          onChange={(e) => {
            if (e.target.value) onAccept(e.target.value);
          }}
          className="text-xs border border-gray-300 rounded px-1.5 py-1 focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          <option value="">Accept as...</option>
          {categories.map((c) => (
            <option key={c} value={c}>
              {purposeCategoryLabel(c)}
            </option>
          ))}
          <UnreadChoicesOption query={categoriesQuery} isValid={isCategoryAnswer} />
        </select>
        <button
          type="button"
          onClick={onDismiss}
          className="text-xs px-2.5 py-1 rounded border border-gray-300 text-gray-600 hover:bg-gray-50"
        >
          Dismiss
        </button>
        {!acceptable && (
          <span id={acceptReasonId} className="text-xs text-gray-500">
            {ACCEPT_UNAVAILABLE_REASON}
          </span>
        )}
      </div>
    </li>
  );
}
