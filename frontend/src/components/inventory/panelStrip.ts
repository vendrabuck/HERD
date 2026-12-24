import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";

// The device information panel is a narrow column, so its load strips (the
// health badge's and the device groups') stack the text over Retry. The width
// bound keeps them inside the Device page's 240px card and keeps a long reason
// from widening the panel in the Inventory list's row; a reason with a long
// unbroken word breaks inside the strip.
export const PANEL_STRIP_CLASS = `flex-col items-start gap-2 max-w-52 px-3 py-2 text-xs ${BREAK_ANYWHERE_CLASS}`;
