import { lazy, type ComponentType, type LazyExoticComponent } from "react";

/**
 * A routed page's chunk could not be fetched (issue #1340): a deploy replaced
 * the hashed files while this tab was open, or the network dropped. The
 * route boundary in AppLayout shows the reload state for it instead of the
 * generic render-failure state. The message names the page only; the
 * browser's own error stays on `cause` for the console.
 */
export class PageLoadError extends Error {
  readonly page: string;
  readonly cause: unknown;

  constructor(page: string, cause: unknown) {
    super(`The ${page} page could not be loaded`);
    this.name = "PageLoadError";
    this.page = page;
    this.cause = cause;
  }
}

/**
 * A page loaded on its first render rather than with the entry chunk (issue
 * #1340). `name` is the page's named export, so a typo fails the type check,
 * and it becomes the lazy component's `displayName` (React's dev tools and
 * warnings read it; so does pageScrollContainer.test.tsx). A rejected import
 * rejects with `PageLoadError`.
 *
 * React keeps the settled result of the first import for the life of the tab:
 * after a failure every later render of this page throws the same error, so
 * only a full page reload loads it again.
 */
export function lazyPage<K extends string>(
  name: K,
  load: () => Promise<{ [P in K]: ComponentType }>,
): LazyExoticComponent<ComponentType> & { displayName: K } {
  const page = lazy(async () => {
    let module: { [P in K]: ComponentType };
    try {
      module = await load();
    } catch (cause) {
      throw new PageLoadError(name, cause);
    }
    return { default: module[name] };
  });
  return Object.assign(page, { displayName: name });
}
