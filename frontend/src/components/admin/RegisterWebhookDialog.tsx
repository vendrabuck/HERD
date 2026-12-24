import { useEffect, useRef, useState } from "react";
import toast from "react-hot-toast";
import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import { useRegisterWebhook } from "@/api/webhooks";
import { Modal } from "@/components/ui/Modal";
import { OneTimeSecretPanel } from "@/components/admin/OneTimeSecretPanel";
import {
  OneTimeSecretLeaveGuard,
  type OneTimeSecretStage,
} from "@/components/admin/OneTimeSecretLeaveGuard";
import { errorDetail } from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { UNSAVED_WEBHOOK_KEY_SHOWN_TEXT, UNSAVED_WEBHOOK_REGISTERING_TEXT } from "@/lib/unsavedChanges";
import { WEBHOOK_EVENT_TYPES, webhookCreateBody, webhookFormProblem, webhookName } from "@/lib/webhooks";
import type { WebhookCreate, WebhookCreated } from "@/types/webhook.types";

/** The register request failed without a refusal from the server: the webhook may exist. */
const ANSWER_LOST_TEXT =
  "No usable answer came back, so the webhook may have been registered without its signing key being shown. Check the list before registering it again, and delete it if it is there.";

const FIELD_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400";

/**
 * The Register webhook dialog (INTEG-UI-7, INTEG-UI-8): a form, then, once
 * the server answers, the one-time display of the signing key.
 *
 * The key lives ONLY in the state of `RegisterWebhookFlow`, which is mounted
 * while the dialog is open and unmounted when it closes, so closing the
 * dialog (Done, the close button, or Escape) drops it; reopening starts an
 * empty form. The Modal itself stays mounted, so the browser's native dialog
 * returns focus to the control that opened it.
 *
 * While the register request is in flight the dialog's own close paths do
 * nothing. That does not keep the flow mounted: anything that unmounts the
 * page (Back, a sign-out, a reload) still drops it, and the server may
 * register the webhook anyway. So, while a request is in flight or a key is
 * on screen, the page asks before an in-app navigation leaves it and the
 * browser asks before a reload or a tab close (`OneTimeSecretLeaveGuard`);
 * and an answer that lands after the flow unmounted is never reported as a
 * success: the admin gets an error saying the webhook was registered but its
 * key was not shown, to delete it and register it again (a key cannot be
 * rotated otherwise, INTEG-HOOK-26). A failure that is not a refusal the
 * server wrote (`mayHaveBeenCreated`: no answer, an unreadable or unusable
 * one, a 500, 502, or 504, any status that is neither a 4xx nor a 503) says
 * the webhook may have been registered, and the list is refetched either
 * way. That toast and the late answer's stay until the admin dismisses them.
 * An answer that lands after a sign-out is dropped (IAM-UI-2).
 * A navigation the guard cannot hold (the signed-out redirect, a closed tab)
 * can still leave such a webhook, which the list then shows as Active.
 */
export function RegisterWebhookDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { register, isPending } = useRegisterWebhook();
  const [stage, setStage] = useState<OneTimeSecretStage>("form");

  const close = () => {
    if (isPending) return;
    setStage("form");
    onClose();
  };

  return (
    <>
      <Modal
        open={open}
        onClose={close}
        title={stage === "shown" ? "Webhook registered" : "Register webhook"}
        className="max-w-lg"
      >
        {open && (
          <RegisterWebhookFlow register={register} isPending={isPending} onStage={setStage} onClose={close} />
        )}
      </Modal>
      {open && (
        <OneTimeSecretLeaveGuard
          stage={stage}
          creatingText={UNSAVED_WEBHOOK_REGISTERING_TEXT}
          shownText={UNSAVED_WEBHOOK_KEY_SHOWN_TEXT}
        />
      )}
    </>
  );
}

function RegisterWebhookFlow({
  register,
  isPending,
  onStage,
  onClose,
}: {
  register: (body: WebhookCreate) => Promise<WebhookCreated>;
  isPending: boolean;
  /**
   * Tells the dialog what is at stake. Each call sits in the same synchronous
   * block as the state change it reports, so the two land in one render and
   * the leave guard never reads a render with a key on screen as clean.
   */
  onStage: (stage: OneTimeSecretStage) => void;
  onClose: () => void;
}) {
  const [targetUrl, setTargetUrl] = useState("");
  const [events, setEvents] = useState<string[]>([]);
  const [description, setDescription] = useState("");
  const [created, setCreated] = useState<WebhookCreated | null>(null);

  // False once this flow has unmounted: an answer that lands after that has
  // nowhere to be shown.
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const toggleEvent = (name: string, on: boolean) => {
    setEvents((current) => (on ? [...current, name] : current.filter((e) => e !== name)));
  };

  const submit = async () => {
    const form = { target_url: targetUrl, event_types: events, description };
    const problem = webhookFormProblem(form);
    if (problem) {
      toast.error(problem);
      return;
    }
    onStage("creating");
    try {
      const answer = await register(webhookCreateBody(form));
      if (!mounted.current) {
        // The page went away while the request was out: the webhook exists
        // but nobody saw its key. Say so, without the key, instead of a success.
        // The name is operator text: isolated, and broken anywhere when long.
        // It asks for an action, so it stays until dismissed.
        toastErrorUntilDismissed(
          `Webhook "${isolated(webhookName(answer))}" was registered but its signing key could not be shown. Delete it and register it again.`,
          { className: BREAK_ANYWHERE_CLASS },
        );
        return;
      }
      setCreated(answer);
      onStage("shown");
      toast.success("Webhook registered");
    } catch (err: unknown) {
      onStage("form");
      // A refusal the server wrote registered nothing; any other failure may
      // have, and the list (refetched whatever the outcome) shows it. That
      // toast asks for an action, so it stays until dismissed.
      if (mayHaveBeenCreated(err)) toastErrorUntilDismissed(ANSWER_LOST_TEXT);
      else toast.error(errorDetail(err, "Failed to register webhook"));
    }
  };

  if (created) {
    return (
      <OneTimeSecretPanel label="Signing key" noun="signing key" value={created.secret} onDone={onClose}>
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
          <dt className="text-gray-500">Target URL</dt>
          <dd className="text-gray-900 font-mono text-xs break-all">{created.target_url}</dd>
          <dt className="text-gray-500">Events</dt>
          <dd className="text-gray-900 font-mono text-xs">{created.event_types.join(", ")}</dd>
          <dt className="text-gray-500">Description</dt>
          <dd className="text-gray-900 break-all">{created.description ?? "None"}</dd>
        </dl>
        <p className="text-xs text-gray-600">
          Every delivery carries the header{" "}
          <code className="font-mono">X-HERD-Signature: sha256=&lt;hex&gt;</code>, the HMAC-SHA256 of the
          request body keyed by this signing key. The receiver checks it to know the request came from HERD.
        </p>
      </OneTimeSecretPanel>
    );
  }

  return (
    <div className="space-y-4">
      <div>
        <label htmlFor="webhook-url" className="block text-sm font-medium text-gray-700 mb-1">
          Target URL
        </label>
        <input
          id="webhook-url"
          type="text"
          inputMode="url"
          value={targetUrl}
          onChange={(e) => setTargetUrl(e.target.value)}
          aria-describedby="webhook-url-hint"
          autoComplete="off"
          spellCheck={false}
          className={`${FIELD_CLASS} font-mono`}
        />
        <p id="webhook-url-hint" className="mt-1 text-xs text-gray-500">
          Where HERD sends each event as a POST. Starts with http:// or https://, at most 2048 characters.
          The server refuses a host that does not resolve to a public address, unless its allowed hosts
          setting names it.
        </p>
      </div>

      <fieldset>
        <legend className="block text-sm font-medium text-gray-700 mb-1">Events</legend>
        <div className="space-y-1">
          {WEBHOOK_EVENT_TYPES.map((name) => (
            <label key={name} className="flex items-center gap-2 text-sm text-gray-700">
              <input
                type="checkbox"
                checked={events.includes(name)}
                onChange={(e) => toggleEvent(name, e.target.checked)}
                className="rounded border-gray-300"
              />
              <span className="font-mono text-xs">{name}</span>
            </label>
          ))}
        </div>
        <p className="mt-1 text-xs text-gray-500">At least one. Only these events are delivered.</p>
      </fieldset>

      <div>
        <label htmlFor="webhook-description" className="block text-sm font-medium text-gray-700 mb-1">
          Description (optional)
        </label>
        <input
          id="webhook-description"
          type="text"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          aria-describedby="webhook-description-hint"
          autoComplete="off"
          className={FIELD_CLASS}
        />
        <p id="webhook-description-hint" className="mt-1 text-xs text-gray-500">
          At most 1024 characters. The list names the webhook by it, or by its URL when it is empty.
        </p>
      </div>

      <div className="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onClick={onClose}
          disabled={isPending}
          className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 disabled:opacity-50 transition-colors"
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={() => void submit()}
          disabled={isPending}
          className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
        >
          {isPending ? "Registering..." : "Register"}
        </button>
      </div>
    </div>
  );
}
