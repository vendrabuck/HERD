import { useState } from "react";
import { usePurposeCategories, useSetPurposeCategory } from "@/api/reservations";
import type { Reservation } from "@/types/reservation.types";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";

const CATEGORY_ANSWER_LOST_TEXT = answerLostText("the purpose category may have been changed", "the reservation");

export type PurposeCategoryEdit = ReturnType<typeof usePurposeCategoryEdit>;

/** The category of the reservation a dialog shows, and the change of it. */
export function usePurposeCategoryEdit(reservation: Reservation | null) {
  // Lab purpose classification (issue #646 phase 1). `value` is the optimistic
  // display value; it reverts on a failed PATCH. Keyed on reservation id
  // (adjusting state during render, not an effect) so switching to a
  // different reservation resets it to that reservation's server value,
  // while staying on the same one preserves an in-flight local edit across
  // unrelated prop refetches (e.g. another reservation's list invalidation).
  const [purposeCategoryState, setPurposeCategoryState] = useState(() => ({
    id: reservation?.id,
    value: reservation?.purpose_category ?? null,
  }));
  if (reservation && purposeCategoryState.id !== reservation.id) {
    setPurposeCategoryState({ id: reservation.id, value: reservation.purpose_category ?? null });
  }
  const localPurposeCategory = purposeCategoryState.value;
  const setLocalPurposeCategory = (value: string | null) =>
    setPurposeCategoryState((s) => ({ ...s, value }));
  const categoriesQuery = usePurposeCategories();
  const setPurposeCategory = useSetPurposeCategory();
  const change = async (value: string) => {
    if (!reservation) return;
    const next = value === "" ? null : value;
    const previous = localPurposeCategory;
    setLocalPurposeCategory(next);
    try {
      await setPurposeCategory.mutateAsync({ id: reservation.id, purposeCategory: next });
    } catch (err) {
      setLocalPurposeCategory(previous);
      toastWriteFailure(err, CATEGORY_ANSWER_LOST_TEXT, "Failed to update purpose category");
    }
  };
  return {
    value: localPurposeCategory,
    change,
    pending: setPurposeCategory.isPending,
    categoriesQuery,
  };
}
