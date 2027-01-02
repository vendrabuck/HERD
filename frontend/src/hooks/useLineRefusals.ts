import { useCallback, useRef } from "react";
import type {
  Connection,
  IsValidConnection,
  Node,
  NodeMouseHandler,
  OnConnectEnd,
  OnConnectStart,
} from "@xyflow/react";
import toast from "react-hot-toast";
import { connectionRefusal, type ConnectionRefusal } from "@/lib/canvasConnect";
import { isInstanceNode } from "@/lib/canvasNodes";
import type { CanvasNodeData } from "@/types/topology.types";

function toastRefusal({ message, toastId: id, className }: ConnectionRefusal): void {
  toast.error(message, className ? { id, className } : { id });
}

function nodeIdUnder(event: MouseEvent | TouchEvent): string | null | undefined {
  const { clientX, clientY } = "changedTouches" in event ? event.changedTouches[0] : event;
  const node = document.elementFromPoint(clientX, clientY)?.closest(".react-flow__node");
  return node?.getAttribute("data-id");
}

/**
 * What the canvas asks of a line a pointer draws, and what it says of one it refuses.
 * `takesLines` is false while the canvas takes no line (the page's `nodesConnectable`).
 */
export function useLineRefusals(nodes: Node<CanvasNodeData>[], takesLines: boolean) {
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
        toastRefusal(refusal);
        return false;
      }
      return true;
    },
    [nodes],
  );

  // React Flow asks isValidConnection about connectable handles only, and a
  // dynamic instance has none, so a line that ends on one is answered here
  // (TOPO-INST-6): once, where it ends, not while it passes over.
  const refuseInstance = useCallback(
    (fromId: string | null | undefined, toId: string | null | undefined) => {
      const from = nodes.find((n) => n.id === fromId);
      const to = nodes.find((n) => n.id === toId);
      if (!from || !to || !isInstanceNode(to)) return;
      const refusal = connectionRefusal(from, to);
      if (refusal) toastRefusal(refusal);
    },
    [nodes],
  );

  const clickedFrom = useRef<string | null>(null);

  // A drag: the node whose handle React Flow took, else the one under the pointer.
  const onConnectEnd: OnConnectEnd = useCallback(
    (event, { fromNode, toNode }) => {
      clickedFrom.current = null;
      refuseInstance(fromNode?.id, toNode?.id ?? nodeIdUnder(event));
    },
    [refuseInstance],
  );

  // Two clicks: one on a handle starts a line, and the next on another node is its end.
  // An instance answers it. Any other node, or a drag since, ends the wait, so that a later
  // click selects an instance in silence.
  const onClickConnectStart: OnConnectStart = useCallback((_event, { nodeId }) => {
    clickedFrom.current = nodeId;
  }, []);
  const onClickConnectEnd = useCallback(() => {
    clickedFrom.current = null;
  }, []);
  const onNodeClick: NodeMouseHandler<Node<CanvasNodeData>> = useCallback(
    (_event, node) => {
      // The click on the handle reaches the handle's own node too.
      if (node.id === clickedFrom.current) return;
      refuseInstance(clickedFrom.current, node.id);
      clickedFrom.current = null;
    },
    [refuseInstance],
  );

  return {
    isValidConnection,
    onConnectEnd,
    onClickConnectStart,
    onClickConnectEnd,
    // React Flow lets the pointer through to the pane on a node that can be neither
    // selected nor moved, unless it is given this: with it, a read-only canvas would
    // offer the fields its nodes hold (TOPO-UIFORK-18).
    onNodeClick: takesLines ? onNodeClick : undefined,
  };
}
