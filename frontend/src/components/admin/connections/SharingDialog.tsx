import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";
import { Modal } from "@/components/ui/Modal";
import {
  useConnectionsByIds,
  useSharingChain,
  useUpdateConnectionSharing,
} from "@/api/connections";
import { readAdminReservationsByIds, useAdminReservationsByIds } from "@/api/reservations";
import {
  EXCLUSIVE_MEANING,
  SHARE_MEANING,
  chainReadErrorText,
  orderChain,
  readSharingRefusal,
  readShareabilityRefusal,
  refusalReservationIds,
  reservationLabel,
  sharingChangeErrorText,
  sharingRefusalText,
  type NameOf,
} from "@/lib/connectionSharing";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { Connection, ConnectionSharing } from "@/types/connection.types";
import type { Reservation } from "@/types/reservation.types";

export interface SharingDialogProps {
  /** The connection the admin chose; the change acts on its whole chain. */
  connectionId: string;
  /** The value the chain is to take. */
  target: ConnectionSharing;
  nameOf: NameOf;
  onClose: () => void;
}

/**
 * The one confirmation of a sharing change (ADR 0019 BB-SHARE-3). It reads the
 * chain when it opens, names every cable of it by devices and ports, says in
 * two sentences what the change means, and sends exactly the cable ids it
 * showed (TOPO-SHARE-7), so a chain that changed in between is refused rather
 * than changed unseen. A chain that cannot be shared says why and offers no
 * confirm. A refused change stays in the dialog in words (connectionSharing);
 * one that arrives after the dialog was closed is told in a toast instead.
 */
export function SharingDialog({ connectionId, target, nameOf, onClose }: SharingDialogProps) {
  const chainQuery = useSharingChain(connectionId);
  const chain = chainQuery.data;
  const cableQueries = useConnectionsByIds(chain?.connection_ids ?? []);
  const update = useUpdateConnectionSharing();
  const queryClient = useQueryClient();
  const [changeError, setChangeError] = useState<unknown>(null);
  // True once the dialog is gone (closed by its close button or Escape while
  // the change is in flight, or the page left), so the answer is told in a
  // toast and does not close a dialog opened since.
  const closed = useRef(false);
  useEffect(() => {
    closed.current = false;
    return () => {
      closed.current = true;
    };
  }, []);

  const refusal = changeError ? readSharingRefusal(changeError) : null;
  const reservationIds = refusalReservationIds(refusal);
  const reservationQueries = useAdminReservationsByIds(reservationIds);
  const reservationById = new Map<string, Reservation>();
  reservationIds.forEach((id, i) => {
    const found = reservationQueries[i]?.data;
    if (found) reservationById.set(id, found);
  });
  const reservationOf: NameOf = (id) => reservationLabel(reservationById.get(id), id);

  const cables = cableQueries.map((q) => q.data).filter((c): c is Connection => !!c);
  const cablesFailed = cableQueries.some((q) => q.isError);
  // Every cable of the chain is read and nothing is being read again (a
  // refusal reads the chain and its cables anew): only then is the list shown
  // and Confirm offered, so the admin confirms exactly the chain that is sent.
  const rereading = chainQuery.isFetching || cableQueries.some((q) => q.isFetching);
  const cablesReady =
    !!chain && cables.length === chain.connection_ids.length && !rereading;
  const steps = chain && cablesReady ? orderChain(cables, chain.end_device_ids) : [];

  const cannotShare = target === "shared" && !!chain && !chain.shareable;
  let cannotShareText: string | null = null;
  if (cannotShare) {
    const why = readShareabilityRefusal(chain?.refusal);
    cannotShareText = why
      ? sharingRefusalText(why, nameOf, reservationOf)
      : "This chain cannot be shared.";
  }
  const ready = cablesReady && !cannotShare;

  const title = target === "shared" ? "Share chain" : "Make chain exclusive";
  const confirmLabel = target === "shared" ? "Share chain" : "Make exclusive";

  const handleConfirm = async () => {
    if (!chain || !ready) return;
    setChangeError(null);
    try {
      await update.mutateAsync({
        id: connectionId,
        body: { sharing: target, connection_ids: chain.connection_ids },
      });
      toast.success(target === "shared" ? "Chain shared" : "Chain made exclusive");
      if (!closed.current) onClose();
    } catch (err: unknown) {
      if (closed.current) {
        void toastLateRefusal(err);
        return;
      }
      // The hook reads the connections again on any failure, the chain
      // included, so a chain that changed is shown anew.
      setChangeError(err);
    }
  };

  const toastLateRefusal = async (err: unknown) => {
    const found = await readAdminReservationsByIds(
      queryClient,
      refusalReservationIds(readSharingRefusal(err)),
    );
    toast.error(
      sharingChangeErrorText(err, nameOf, (id) => reservationLabel(found.get(id), id)),
    );
  };

  let body;
  if (chainQuery.isError && !chain) {
    body = (
      <div className="space-y-2">
        <p className="text-sm text-red-600" role="alert">
          {chainReadErrorText(chainQuery.error)}
        </p>
        <button
          type="button"
          onClick={() => void chainQuery.refetch()}
          className="text-sm text-blue-600 hover:text-blue-800"
        >
          Retry
        </button>
      </div>
    );
  } else if (cannotShareText) {
    body = (
      <p className="text-sm text-gray-700" role="alert">
        {cannotShareText}
      </p>
    );
  } else if (cablesFailed) {
    body = (
      <div className="space-y-2">
        <p className="text-sm text-red-600" role="alert">
          HERD could not read every cable of the chain. Try again.
        </p>
        <button
          type="button"
          onClick={() => cableQueries.forEach((q) => q.isError && void q.refetch())}
          className="text-sm text-blue-600 hover:text-blue-800"
        >
          Retry
        </button>
      </div>
    );
  } else if (!cablesReady) {
    body = <p className="text-sm text-gray-500">Reading the chain...</p>;
  } else {
    body = (
      <div className="space-y-3">
        <p className="text-sm text-gray-700">
          {steps.length === 1
            ? "This cable is the whole chain:"
            : `The change acts on all ${steps.length} cables of this chain together:`}
        </p>
        <ul className="text-sm text-gray-900 space-y-1" aria-label="Cables of the chain">
          {steps.map((s) => (
            <li key={s.id} className={BREAK_ANYWHERE_CLASS}>
              <bdi className="font-medium">{containedText(nameOf(s.fromDevice))}</bdi>{" "}
              <bdi className="font-mono text-xs text-gray-600">{containedText(s.fromPort)}</bdi>
              {" to "}
              <bdi className="font-medium">{containedText(nameOf(s.toDevice))}</bdi>{" "}
              <bdi className="font-mono text-xs text-gray-600">{containedText(s.toPort)}</bdi>
            </li>
          ))}
        </ul>
        <p className="text-sm text-gray-700">{target === "shared" ? SHARE_MEANING : EXCLUSIVE_MEANING}</p>
      </div>
    );
  }

  return (
    <Modal open onClose={onClose} title={title} className="max-w-lg">
      <div className="space-y-4">
        {body}
        {changeError !== null && (
          <p className="text-sm text-red-600" role="alert" data-testid="sharing-change-error">
            {sharingChangeErrorText(changeError, nameOf, reservationOf)}
          </p>
        )}
        <div className="flex justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={onClose}
            disabled={update.isPending}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 disabled:opacity-50 transition-colors"
          >
            Cancel
          </button>
          {!cannotShare && (
            <button
              type="button"
              onClick={() => void handleConfirm()}
              disabled={!ready || update.isPending}
              className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
            >
              {update.isPending ? "Saving..." : confirmLabel}
            </button>
          )}
        </div>
      </div>
    </Modal>
  );
}
