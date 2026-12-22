/**
 * The HERD logo on the sign-in pages: the same file as the tab icon. `#on-light`
 * pins the dark green, since these pages have a white card whatever the reader's
 * colour scheme. `?v=2`, as in `index.html`, is a URL that no browser holds the logo
 * from before issue #2180 under (`frontend/nginx.conf` says why). Decorative: the
 * product's name or the page's status stands beside it.
 */
export function HerdMark() {
  return <img src="/herd.svg?v=2#on-light" alt="" className="w-12 h-12 shrink-0" />;
}
