import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import type { PurposeCategoryEdit } from "@/hooks/usePurposeCategoryEdit";
import {
  isCategoryAnswer,
  purposeCategoryChoices,
  purposeCategoryLabel,
} from "@/lib/purposeCategories";
import { PurposeCategoryTag } from "./PurposeCategoryTag";

/** The reservation dialog's category: a select for who may change it, else a tag (RES-PURPOSE-2). */
export function PurposeCategoryRow({ edit, canEdit }: { edit: PurposeCategoryEdit; canEdit: boolean }) {
  const { value, change, pending, categoriesQuery } = edit;
  return (
    <>
      <div className="flex justify-between items-center">
        <span className="text-gray-500">Purpose category</span>
        {canEdit ? (
          <select
            aria-label="Purpose category"
            value={value ?? ""}
            disabled={pending}
            onChange={(e) => void change(e.target.value)}
            className="border border-gray-300 rounded-md px-2 py-1 text-xs focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50"
          >
            <option value="">Unclassified</option>
            {purposeCategoryChoices(categoriesQuery, value).map((c) => (
              <option key={c} value={c}>
                {purposeCategoryLabel(c)}
              </option>
            ))}
            <UnreadChoicesOption query={categoriesQuery} isValid={isCategoryAnswer} />
          </select>
        ) : (
          <PurposeCategoryTag category={value} />
        )}
      </div>
      {canEdit && (
        <ReadFailure
          what="the purpose categories"
          query={categoriesQuery}
          isValid={isCategoryAnswer}
          compact
        />
      )}
    </>
  );
}
