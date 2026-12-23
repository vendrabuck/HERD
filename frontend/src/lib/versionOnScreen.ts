/**
 * Why Save, Save as Template, and Reserve Topology do nothing while a stored version is
 * on screen (TOPO-UI-41, issues #2241 and #2242): the reason, and the two ways on.
 */
export function versionOnScreenText(versionNumber: number): string {
  return `Not available while you view v${versionNumber}. Exit the preview first, or restore v${versionNumber}.`;
}
