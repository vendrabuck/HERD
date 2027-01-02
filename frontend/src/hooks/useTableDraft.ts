import { useCallback, useEffect, useRef, useState } from "react";
import { readTableColumns } from "@/api/devicePlans";
import { planFailureText } from "@/lib/devicePlans";
import {
  COLUMNS_LOST_TEXT,
  draftedOn,
  FILE_NOT_READ_TEXT,
  NO_TABLE,
  openFile,
  tableBytes,
  TABLE_BYTES_MAX,
  TABLE_TOO_LARGE_TEXT,
  withColumns,
  withMappingOf,
  withTable,
  withTemplate,
  type DraftTemplate,
  type TableDraft,
} from "@/lib/devicePlanTables";
import { isFocusLoose } from "@/lib/looseFocus";
import type { DevicePlan } from "@/types/devicePlan.types";

/**
 * The table the person gives on Create with AI, for as long as the page is there: in this
 * state alone, never in a cache, the address, or the browser's storage (AI-TABLE-20). Every
 * change that makes the columns on screen worthless goes through `restart`, which also drops
 * an answer and a file still on their way, so neither is ever shown for what stands there now.
 */
export function useTableDraft() {
  const [draft, setDraft] = useState<TableDraft>(NO_TABLE);
  const [refusal, setRefusal] = useState<string | null>(null);
  const [isReading, setIsReading] = useState(false);
  /** A chosen file is being read into memory: until it is there, nothing is sent in its place. */
  const [isOpening, setIsOpening] = useState(false);
  const [fileRefusal, setFileRefusal] = useState<string | null>(null);
  const out = useRef<AbortController | null>(null);
  const fileOut = useRef<object | null>(null);
  const plans = useRef(draft.plans);
  useEffect(() => {
    plans.current = draft.plans;
  }, [draft.plans]);
  // The columns take the focus when they come, from what asked for them or from nothing, and not
  // from another control the person went on to.
  const askedFrom = useRef<{ control: Element | null } | null>(null);

  const dropAnswers = useCallback(() => {
    out.current?.abort();
    out.current = null;
    fileOut.current = null;
  }, []);
  useEffect(() => dropAnswers, [dropAnswers]);

  const restart = useCallback(
    (change: (draft: TableDraft) => TableDraft) => {
      dropAnswers();
      setIsReading(false);
      setRefusal(null);
      setFileRefusal(null);
      setIsOpening(false);
      setDraft(change);
    },
    [dropAnswers],
  );

  const chooseFile = async (file: File) => {
    // Another file takes the place of what was there, also when it cannot be used.
    restart((before) => withTable(before, { file: null }));
    if (file.size > TABLE_BYTES_MAX) return setFileRefusal(TABLE_TOO_LARGE_TEXT);
    const mine = {};
    fileOut.current = mine;
    setIsOpening(true);
    const opened = await openFile(file);
    if (fileOut.current !== mine) return;
    setIsOpening(false);
    if (opened === null) setFileRefusal(FILE_NOT_READ_TEXT);
    else setDraft((before) => withTable(before, { file: opened }));
  };

  /** `on` is the template, or the id of a stored one; `headerLine` is the line the person named, 0 for none, or null for HERD's guess. */
  const readColumns = async (on: DraftTemplate | string, headerLine: number | null) => {
    if (out.current !== null) return;
    const mine = new AbortController();
    out.current = mine;
    const from = { control: document.activeElement };
    setIsReading(true);
    setRefusal(null);
    const request = { ...draftedOn(typeof on === "string" ? { id: on } : on), file: tableBytes(draft), separator: draft.separator, header_line: headerLine };
    try {
      const columns = await readTableColumns(request, mine.signal);
      if (out.current !== mine) return;
      askedFrom.current = from;
      setDraft((before) => withColumns(before, columns, headerLine !== null));
    } catch (err: unknown) {
      if (out.current === mine) setRefusal(planFailureText(err, COLUMNS_LOST_TEXT));
    } finally {
      if (out.current === mine) {
        out.current = null;
        setIsReading(false);
      }
    }
  };

  return {
    draft,
    refusal,
    fileRefusal,
    isOpening,
    isReading,
    chooseFile,
    readColumns,
    /** A change of what was given: the columns have to be read again. */
    give: useCallback((change: Parameters<typeof withTable>[1]) => restart((before) => withTable(before, change)), [restart]),
    templateChanged: useCallback(() => restart(withTemplate), [restart]),
    /** A change of what is done with the columns on screen. */
    change: setDraft,
    forget: useCallback(() => restart(() => NO_TABLE), [restart]),
    /**
     * A plan was written: if it was made of the columns on screen, the table has done its work and goes.
     * While another draft of it is out it stays, and for good: that draft can be refused, and its
     * plan can need another mapping.
     */
    planWritten: useCallback(
      (id: string, isDraftOut: boolean) => {
        if (!plans.current.has(id)) return;
        if (isDraftOut) setDraft((before) => ({ ...before, plans: new Set([...before.plans].filter((plan) => plan !== id)) }));
        else restart(() => NO_TABLE);
      },
      [restart],
    ),
    /** A plan was made of the columns on screen, so its mapping can be changed here. */
    planMade: useCallback((id: string) => setDraft((before) => ({ ...before, plans: new Set([...before.plans, id]) })), []),
    reopen: useCallback((plan: DevicePlan) => {
      const source = plan.source_table;
      if (source === undefined) return;
      askedFrom.current = { control: null };
      setDraft((before) => withMappingOf(before, source));
    }, []),
    /** Whether the columns just came and the focus is to go to them. True once for each time they come. */
    takeFocus: useCallback(() => {
      const from = askedFrom.current;
      askedFrom.current = null;
      return from !== null && (isFocusLoose() || document.activeElement === from.control);
    }, []),
  };
}

export type TableDrafting = ReturnType<typeof useTableDraft>;
