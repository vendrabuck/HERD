import { useRef, useState } from "react";
import toast from "react-hot-toast";
import { isAxiosError } from "axios";

import { Modal } from "@/components/ui/Modal";
import { useAIGenerate, useAIStatus } from "@/api/ai";
import {
  dailyAiLimitText,
  errorDetail,
  formatMixedTypesDetail,
  formatUnconnectableDetail,
  responseDetail,
  topologyMixedTypesDetail,
  topologyUnconnectableDetail,
} from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import { defaultWindowInputs } from "@/lib/localDateTimeInput";
import { generationWindowRefusal } from "@/lib/generationWindow";
import type { AIGenerateResponse } from "@/types/ai.types";

interface AIDialogProps {
  open: boolean;
  onClose: () => void;
  onProposal: (response: AIGenerateResponse) => void;
}

const ACCEPTED_EXTENSIONS = [".pdf", ".txt", ".md", ".json", ".xml", ".tgz", ".tar.gz"];
const MAX_FILES = 5;
const MAX_FILE_BYTES = 5 * 1024 * 1024;

function hasAcceptedExtension(name: string): boolean {
  const lower = name.toLowerCase();
  return ACCEPTED_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

export function AIDialog({ open, onClose, onProposal }: AIDialogProps) {
  const [prompt, setPrompt] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  // Issue #1948: the window to plan for, sent with the prompt so every device the
  // planner offers is free for the whole window. Defaults as the commit dialog's.
  const [times, setTimes] = useState(() => defaultWindowInputs(new Date()));
  const [windowTouched, setWindowTouched] = useState(false);
  const [wasOpen, setWasOpen] = useState(open);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const generate = useAIGenerate();
  // The bounds the service judges a window by (issue #1948), so a window it would
  // refuse is refused here first with its own sentence.
  const { data: aiStatus } = useAIStatus();

  // On each opening, untouched default times start again from now, so a dialog
  // opened long after the page loaded does not offer a window already begun.
  if (open !== wasOpen) {
    setWasOpen(open);
    if (open && !windowTouched) setTimes(defaultWindowInputs(new Date()));
  }

  const reset = () => {
    setPrompt("");
    setFiles([]);
    setTimes(defaultWindowInputs(new Date()));
    setWindowTouched(false);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const setWindowTime = (key: "start" | "end", value: string) => {
    setTimes((current) => ({ ...current, [key]: value }));
    setWindowTouched(true);
  };

  const handleFilesPicked = (picked: FileList | null) => {
    if (!picked) return;
    const next: File[] = [...files];
    // A file's name is the user's own text inside the toast's sentence, so it
    // goes through `isolated` (issue #1854).
    for (const f of Array.from(picked)) {
      if (!hasAcceptedExtension(f.name)) {
        toast.error(`Unsupported file type: ${isolated(f.name)}`, { className: BREAK_ANYWHERE_CLASS });
        continue;
      }
      if (f.size > MAX_FILE_BYTES) {
        toast.error(`${isolated(f.name)} exceeds 5 MB limit`, { className: BREAK_ANYWHERE_CLASS });
        continue;
      }
      if (next.length >= MAX_FILES) {
        toast.error(`Limit is ${MAX_FILES} files per request`);
        break;
      }
      if (!next.some((existing) => existing.name === f.name && existing.size === f.size)) {
        next.push(f);
      }
    }
    setFiles(next);
  };

  const removeFile = (idx: number) => {
    setFiles(files.filter((_, i) => i !== idx));
  };

  const handleSubmit = async () => {
    if (!prompt.trim()) {
      toast.error("Enter a prompt before generating");
      return;
    }
    const start = new Date(times.start);
    const end = new Date(times.end);
    if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
      toast.error("Enter a start time and an end time");
      return;
    }
    const refusal = generationWindowRefusal(start, end, new Date(), aiStatus?.generation_window);
    if (refusal) {
      toast.error(refusal);
      return;
    }
    try {
      const result = await generate.mutateAsync({
        prompt: prompt.trim(),
        files,
        start_time: start.toISOString(),
        end_time: end.toISOString(),
      });
      onProposal(result);
      reset();
      onClose();
    } catch (err) {
      // The generator refuses a proposal whose edges no available devices can
      // carry rather than returning it flagged, so this is a real outcome the
      // user has to act on: name the connections the lab cannot make.
      const unconnectable = topologyUnconnectableDetail(err);
      if (unconnectable) {
        toast.error(formatUnconnectableDetail(unconnectable), {
          style: { whiteSpace: "pre-line" },
          className: BREAK_ANYWHERE_CLASS,
        });
        return;
      }
      // Issue #1038: the proposal's devices resolved to physical and cloud
      // types, which one topology cannot hold; name the templates per type.
      const mixed = topologyMixedTypesDetail(err);
      if (mixed) {
        toast.error(formatMixedTypesDetail(mixed), {
          style: { whiteSpace: "pre-line" },
          className: BREAK_ANYWHERE_CLASS,
        });
        return;
      }
      if (isAxiosError(err)) {
        if (err.response?.status === 503) {
          toast.error(
            errorDetail(
              err,
              "AI features are not configured. Ask an administrator to configure an AI provider.",
            ),
          );
        } else if (err.response?.status === 400) {
          const detail = errorDetail(err, "Invalid upload");
          toast.error(`Upload rejected: ${detail}`);
        } else if (err.response?.status === 502) {
          const detail = errorDetail(err, "Upstream error");
          toast.error(`AI proposal rejected: ${detail}`);
        } else if (err.response?.status === 504) {
          // Issue #2034: the model did not answer within the service's bounds
          // (AI-GEN-22); the service's fixed sentence says so and what to do.
          toast.error(errorDetail(err, "The AI model did not answer in time. Retry the request."));
        } else if (err.response?.status === 429) {
          toast.error(dailyAiLimitText(responseDetail(err)));
        } else {
          // Issue #2338: any other status shows the server's own reason, as
          // text, when it gives one a person can read: the 409s of issue #1948,
          // a refused window or field, a failed file reader.
          toast.error(errorDetail(err, "Failed to generate topology"), {
            className: BREAK_ANYWHERE_CLASS,
          });
        }
      } else {
        toast.error("Failed to generate topology");
      }
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="Generate topology with AI" className="max-w-2xl">
      <div className="space-y-4">
        <p className="text-sm text-gray-600">
          Describe the topology you want. The AI will pick available devices from
          your inventory and return a proposal you can review before committing
          to the canvas. Only devices free for the whole window below are chosen.
        </p>
        <div>
          <label htmlFor="ai-prompt" className="block text-sm font-medium text-gray-700 mb-1">
            Prompt
          </label>
          <textarea
            id="ai-prompt"
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            rows={6}
            placeholder="e.g. Set up a two-firewall HA pair with a client behind it"
            className="w-full px-3 py-2 border border-gray-300 rounded-md text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>
        {/* Rendered only while open: the Modal keeps a closed dialog's body in the
            page, and the editor page's other dialogs have their own Start time and
            End time fields, which two sets of labels in the DOM would make ambiguous. */}
        {open && (
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="ai-start" className="block text-sm font-medium text-gray-700 mb-1">
                Start time
              </label>
              <input
                id="ai-start"
                type="datetime-local"
                required
                value={times.start}
                onChange={(e) => setWindowTime("start", e.target.value)}
                className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
            <div>
              <label htmlFor="ai-end" className="block text-sm font-medium text-gray-700 mb-1">
                End time
              </label>
              <input
                id="ai-end"
                type="datetime-local"
                required
                value={times.end}
                onChange={(e) => setWindowTime("end", e.target.value)}
                className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
          </div>
        )}
        <div>
          <label htmlFor="ai-files" className="block text-sm font-medium text-gray-700 mb-1">
            Reference files (optional)
          </label>
          <input
            id="ai-files"
            ref={fileInputRef}
            type="file"
            multiple
            accept={ACCEPTED_EXTENSIONS.join(",")}
            onChange={(e) => handleFilesPicked(e.target.files)}
            className="block w-full text-sm text-gray-700"
          />
          <p className="text-xs text-gray-500 mt-1">
            Accepted: {ACCEPTED_EXTENSIONS.join(", ")}. Up to {MAX_FILES} files, 5 MB each.
          </p>
          {files.length > 0 && (
            <ul className="mt-2 space-y-1">
              {files.map((f, idx) => (
                <li
                  key={`${f.name}-${idx}`}
                  className="flex items-center justify-between text-sm bg-gray-50 px-2 py-1 rounded"
                >
                  <span className="truncate">
                    <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(f.name)}</bdi> ({Math.ceil(f.size / 1024)} KB)
                  </span>
                  <button
                    type="button"
                    onClick={() => removeFile(idx)}
                    className="text-xs text-red-600 hover:text-red-800 ml-2"
                  >
                    Remove
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
        <div className="flex justify-end gap-2 pt-2">
          <button
            onClick={onClose}
            disabled={generate.isPending}
            className="px-4 py-2 text-sm text-gray-700 hover:bg-gray-100 rounded-md disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            onClick={handleSubmit}
            disabled={generate.isPending || !prompt.trim()}
            className="px-4 py-2 text-sm bg-blue-600 text-white hover:bg-blue-700 rounded-md disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {generate.isPending ? "Generating..." : "Generate"}
          </button>
        </div>
      </div>
    </Modal>
  );
}
