import { useCallback, useEffect, useRef, useState } from "react";
import toast from "react-hot-toast";
import { proposeTemplate } from "@/api/devicePlans";
import { isFocusLoose } from "@/lib/looseFocus";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { EMPTY_TEMPLATE, formOfPlan, formOfProposal, isFormOf, proposalFailureText } from "@/lib/templateDrafts";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { TemplateDraft } from "@/lib/templateDrafts";
import type { PlannedTemplate } from "@/types/devicePlan.types";

/** What the page says beside a form that the assistant filled. */
export interface ProposalNotes {
  explanation: string;
  /** Lines of `text` that the assistant got only in part. */
  maskedLines: number[];
  text: string;
}

/**
 * The new template the person gives on Create with AI, for as long as the page is there: in this
 * state alone, as a table is (`useTableDraft`). A proposal replaces the structure in the form and
 * is kept nowhere else, so one that comes after the page was left is gone.
 */
export function useTemplateDraft() {
  const [draft, setDraft] = useState(EMPTY_TEMPLATE);
  // Another one for each form that takes the place of the last, and not for what the person changes in it.
  const [formNumber, setFormNumber] = useState(0);
  // The forms that another took the place of, and those a plan was made of, newest last.
  const [kept, setKept] = useState<readonly TemplateDraft[]>([]);
  const [text, setText] = useState("");
  const [notes, setNotes] = useState<ProposalNotes | null>(null);
  const [refusal, setRefusal] = useState<string | null>(null);
  const [isProposing, setIsProposing] = useState(false);
  const out = useRef<AbortController | null>(null);
  const isNew = useRef(false);
  useEffect(
    () => () => {
      out.current?.abort();
      out.current = null;
    },
    [],
  );

  /** `isHere` says, when the answer comes, whether the form is on screen. */
  const propose = async (isHere: () => boolean) => {
    if (out.current !== null) return;
    const mine = new AbortController();
    out.current = mine;
    setIsProposing(true);
    setRefusal(null);
    try {
      const proposal = await proposeTemplate(text, mine.signal);
      if (out.current !== mine) return;
      isNew.current = true;
      setKept((before) => [...before, draft]);
      setDraft((before) => formOfProposal(before, proposal));
      setFormNumber((before) => before + 1);
      setNotes({ explanation: proposal.explanation, maskedLines: proposal.masked_lines, text });
      if (!isHere()) toast.success("Create with AI: the assistant proposed a template. Correct it under Plan a new template.");
    } catch (err: unknown) {
      if (out.current !== mine) return;
      const said = proposalFailureText(err);
      setRefusal(said);
      if (!isHere()) toastErrorUntilDismissed(`Create with AI: ${said}`, { className: BREAK_ANYWHERE_CLASS });
    } finally {
      if (out.current === mine) {
        out.current = null;
        setIsProposing(false);
      }
    }
  };

  return {
    draft,
    /** Which form it is: what a plan of it was refused for is told on that one alone. */
    formNumber,
    change: setDraft,
    text,
    setText,
    notes,
    refusal,
    isProposing,
    propose,
    startOver: useCallback(() => {
      setDraft(EMPTY_TEMPLATE);
      setFormNumber((before) => before + 1);
      setText("");
      setNotes(null);
      setRefusal(null);
    }, []),
    /** A plan was made of this form, whose answers stay there to go back to. */
    keep: useCallback((planned: TemplateDraft) => setKept((before) => [...before, planned]), []),
    /** The form of a plan's template: the one it was made of, with its own answers, or one filled from the plan with every question open. */
    reopen: (template: PlannedTemplate) => {
      // A proposal still out was asked for the form as it was, and would replace this one.
      out.current?.abort();
      out.current = null;
      setIsProposing(false);
      if (isFormOf(draft, template)) return;
      setKept([...kept, draft]);
      setDraft([...kept].reverse().find((each) => isFormOf(each, template)) ?? formOfPlan(draft, template));
      setFormNumber(formNumber + 1);
      setNotes(null);
    },
    /** Whether a proposal just filled the form and the focus is to go to it. True once for each. */
    takeFocus: useCallback(() => {
      const isAsked = isNew.current;
      isNew.current = false;
      return isAsked && isFocusLoose();
    }, []),
  };
}

export type TemplateDrafting = ReturnType<typeof useTemplateDraft>;
