import { useSharingScan } from "@/api/connections";
import { orderChain, type NameOf } from "@/lib/connectionSharing";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { Connection, ConnectionSharing } from "@/types/connection.types";

export interface ShareableChainsPanelProps {
  /** The connections of the page the admin is on. */
  connections: Connection[];
  nameOf: NameOf;
  /** Opens the confirmation for the chain of this connection. */
  onOpen: (connectionId: string, target: ConnectionSharing) => void;
}

/**
 * The switch-to-switch chains the connections of this page lie on (ADR 0019
 * BB-SHARE-3): each chain that may be shared, or already is, named by its
 * cables, with the action that changes it. The check reads each chain from
 * cabling, which applies the rules (TOPO-SHARE-2, TOPO-SHARE-3); this panel
 * decides nothing itself. It does not ask execution, so a chain listed here
 * can still be refused when it is shared (a port whose wiring is not
 * released, a live reservation that wires it).
 */
export function ShareableChainsPanel({ connections, nameOf, onOpen }: ShareableChainsPanelProps) {
  const scan = useSharingScan(connections, true);

  let content;
  if (connections.length === 0) {
    content = <p className="text-sm text-gray-500">No connections on this page to check.</p>;
  } else if (scan.isLoading) {
    content = <p className="text-sm text-gray-500">Checking the connections on this page...</p>;
  } else if (scan.isError || !scan.data) {
    content = <p className="text-sm text-red-600">HERD could not check the connections on this page.</p>;
  } else if (scan.data.chains.length === 0) {
    content = (
      <p className="text-sm text-gray-500">No connection on this page lies on a chain that can be shared.</p>
    );
  } else {
    content = (
      <ul className="divide-y divide-gray-100" aria-label="Chains that can be shared">
        {scan.data.chains.map(({ chain, cables }) => {
          const shared = cables.every((c) => c.sharing === "shared");
          const steps = orderChain(cables, chain.end_device_ids);
          const first = chain.connection_ids[0];
          return (
            <li key={chain.connection_ids.join(",")} className="flex items-start justify-between gap-4 py-2">
              <div className={`text-sm text-gray-900 min-w-0 ${BREAK_ANYWHERE_CLASS}`}>
                {steps.map((s, i) => (
                  <span key={s.id}>
                    {i > 0 && <span className="text-gray-400">, then </span>}
                    <bdi className="font-medium">{containedText(nameOf(s.fromDevice))}</bdi>{" "}
                    <bdi className="font-mono text-xs text-gray-600">{containedText(s.fromPort)}</bdi>
                    {" to "}
                    <bdi className="font-medium">{containedText(nameOf(s.toDevice))}</bdi>{" "}
                    <bdi className="font-mono text-xs text-gray-600">{containedText(s.toPort)}</bdi>
                  </span>
                ))}
              </div>
              <div className="flex items-center gap-3 shrink-0">
                <span className="text-xs text-gray-500">{shared ? "Shared" : "Can be shared"}</span>
                <button
                  type="button"
                  onClick={() => onOpen(first, shared ? "exclusive" : "shared")}
                  className="text-xs text-blue-600 hover:text-blue-800"
                >
                  {shared ? "Make exclusive" : "Share"}
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    );
  }

  const failed = scan.data?.failed ?? 0;
  return (
    <section
      className="mb-4 bg-white rounded-lg border border-gray-200 px-4 py-3"
      aria-label="Shareable chains"
    >
      <h3 className="text-sm font-semibold text-gray-900">Switch-to-switch chains on this page</h3>
      <p className="text-xs text-gray-500 mb-2">
        A chain joins two Layer 2 switches, directly or through devices with no driver such as patch
        panels. Shared, any number of reservations use it at once.
      </p>
      {content}
      {failed > 0 && (
        <div className="flex items-center gap-3 mt-2">
          <p className="text-xs text-red-600">
            {failed === 1
              ? "1 connection could not be checked."
              : `${failed} connections could not be checked.`}
          </p>
          <button
            type="button"
            onClick={() => void scan.refetch()}
            className="text-xs text-blue-600 hover:text-blue-800"
          >
            Retry
          </button>
        </div>
      )}
    </section>
  );
}
