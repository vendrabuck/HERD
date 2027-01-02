import { useCallback } from "react";
import type { Connection, IsValidConnection, Node } from "@xyflow/react";
import toast from "react-hot-toast";
import { connectionRefusal } from "@/lib/canvasConnect";
import type { CanvasNodeData } from "@/types/topology.types";

/** What the canvas asks of a line a pointer draws, and what it says of one it refuses. */
export function useLineRefusals(nodes: Node<CanvasNodeData>[]) {
  // A true result no longer implies both endpoints are device nodes (ADR
  // 0012 "Attachments"): device-to-element is a valid connection too, and
  // skips the topology-type check since it only makes sense between two
  // devices. Callers branching on the result (the page's handleConnect) must
  // still check isNetworkElement themselves before reading either side's
  // `.device`.
  const isValidConnection: IsValidConnection = useCallback(
    (connection: Connection | { source: string; target: string }): boolean => {
      const sourceNode = nodes.find((n) => n.id === connection.source);
      const targetNode = nodes.find((n) => n.id === connection.target);

      if (!sourceNode || !targetNode) return false;

      // The refusal rules (a placeholder on either end; element-to-element,
      // ADR 0012 "Attachments"; a node with no device, issue #989; a topology
      // type mismatch) live in connectionRefusal, shared with the toolbar's
      // "Connect selected" (issue #1323). Device-to-element is allowed and
      // branches in handleConnect to ElementAttachDialog.
      const refusal = connectionRefusal(sourceNode, targetNode);
      if (refusal) {
        toast.error(refusal.message, { id: refusal.toastId });
        return false;
      }
      return true;
    },
    [nodes],
  );

  return { isValidConnection };
}
