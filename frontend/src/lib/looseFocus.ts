/**
 * Whether the focus is free to be taken to what just came: nothing has it, or a control that
 * is off and can use it no more. A person who went on to another control keeps it there.
 */
export function isFocusLoose(): boolean {
  const at = document.activeElement;
  return at === null || at === document.body || at.matches(":disabled");
}
