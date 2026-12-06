import { createElement, Fragment, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { Toast } from "react-hot-toast";

/** The toast a page test hands a message given as a render function; the messages under test read only its id. */
export const TEST_TOAST = { id: "toast-under-test" } as Toast;

/** What a message given as a render function renders, for the stand-in toast. */
export function renderedToast(message: unknown): ReactNode {
  return (message as (t: Toast) => ReactNode)(TEST_TOAST);
}

/**
 * The text a toast message shows: a string as given; a render function's
 * rendered text, its buttons (the Dismiss control) left out.
 */
export function toastText(message: unknown): string {
  if (typeof message !== "function") return String(message);
  const holder = document.createElement("div");
  holder.innerHTML = renderToStaticMarkup(createElement(Fragment, null, renderedToast(message)));
  holder.querySelectorAll("button").forEach((button) => button.remove());
  return holder.textContent ?? "";
}
