import { useState } from "react";
import { useOneSend } from "@/hooks/useOneSend";
import { createAnswerLostText } from "@/lib/connectionSharing";
import { errorDetail } from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { REFUSES_WITH_4XX_OR_503, toastWriteFailure } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { PortPickerState } from "@/components/topology-editor/wiring/usePortPicker";
import type { BulkConnectionResult, Connection, ConnectionCreate } from "@/types/connection.types";
import {
  applyBulkResult,
  buildBulkItems,
  lateRefusalText,
  markStored,
  storedText,
  type StagedLine,
} from "./bulkStaging";
import { useCablesReadAgain } from "./useCablesReadAgain";

/** One press of the batch dialog's button. */
export interface Batch {
  deviceAId: string;
  deviceBId: string;
  lines: StagedLine[];
  /** The connections of Device A as they were known when it was sent. */
  before: readonly Connection[];
  connectionType: string;
  notes: string;
}

interface BatchCreateOptions {
  picker: Pick<PortPickerState<StagedLine>, "setLines" | "selectLine" | "setReviewOpen" | "say">;
  saySummary: (text: string | null) => void;
  setSubmitting: (submitting: boolean) => void;
  onSubmit: (items: ConnectionCreate[]) => Promise<BulkConnectionResult>;
  onReadAgain: (deviceId: string) => Promise<Connection[]>;
  onSuccess: (created: number) => void;
  onClose: () => void;
}

/**
 * The send of the batch dialog and each way it ends (issue #2574): the lines created leave
 * the staging, the refused ones stay with their reason, and after an answer that does not
 * say what was stored the lines wait until the connections were read again. An end that
 * comes after the dialog was closed is told in a toast and changes nothing on screen.
 */
export function useBatchCreate({
  picker: { setLines, selectLine, setReviewOpen, say },
  saySummary,
  setSubmitting,
  onSubmit,
  onReadAgain,
  onSuccess,
  onClose,
}: BatchCreateOptions) {
  const oneSend = useOneSend();
  const check = useCablesReadAgain(onReadAgain);
  const [lostCount, setLostCount] = useState(0);

  const readWhatWasStored = ({ deviceAId, deviceBId, lines, before }: Batch) => {
    setLostCount(lines.length);
    // The reason of an earlier refusal is not about this batch.
    setLines((staged) => staged.map((line) => ({ ...line, error: null })));
    void check.readAgain(deviceAId, (cables) => {
      const mark = (staged: StagedLine[]) => markStored(staged, before, cables, deviceAId, deviceBId);
      setLines(mark);
      saySummary(storedText(mark(lines)));
      setReviewOpen(true);
    });
  };

  const finish = (lines: StagedLine[], result: BulkConnectionResult, isShown: boolean) => {
    const outcome = applyBulkResult(lines, result);
    if (outcome.remaining.length === 0) {
      onSuccess(result.created);
      if (!isShown) return;
      setLines([]);
      onClose();
    } else if (isShown) {
      // The created rows drop out of staging (sending them again would duplicate real
      // cabling, which the backend permits), and the rejected ones stay with their
      // reason, so a retry sends only failures.
      setLines(outcome.remaining);
      saySummary(outcome.summary);
      selectLine(null);
      setReviewOpen(true);
    } else {
      toastErrorUntilDismissed(lateRefusalText(outcome, lines.length), { className: BREAK_ANYWHERE_CLASS });
    }
  };

  const fail = (batch: Batch, err: unknown, isShown: boolean) => {
    const lost = REFUSES_WITH_4XX_OR_503(err);
    if (lost || !isShown) {
      toastWriteFailure(err, createAnswerLostText(batch.lines.length), "Failed to create connections");
    } else say(errorDetail(err, "Failed to create connections"));
    if (lost && isShown) readWhatWasStored(batch);
  };

  const send = (batch: Batch) =>
    void oneSend(async (isShown) => {
      setSubmitting(true);
      say(null);
      saySummary(null);
      const { lines, deviceAId, deviceBId, connectionType, notes } = batch;
      try {
        const result = await onSubmit(buildBulkItems(lines, deviceAId, deviceBId, connectionType, notes));
        finish(lines, result, isShown());
      } catch (err: unknown) {
        fail(batch, err, isShown());
      }
      setSubmitting(false);
    });

  return { send, check, lostCount };
}
