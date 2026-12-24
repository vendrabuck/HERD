"""One path, one route: a service answers a route at that route's own path.

A route answers at the path it is defined at. A path that differs from it only by a
slash at the end is not a route, so the service answers 404 there, like for any other
path nobody defined. Only the collection root of the reservations service is defined
with a slash at its end (`/`); the gateway sends `/api/reservations` and
`/api/reservations/` to it alike.

One call covers every route of the app. An `APIRouter` taken in with `include_router`
is matched by the app's own router, so the same setting on it is not read. An app
mounted inside another (`app.mount`) has a router of its own and needs a call of its
own; tests/unit/test_exact_paths_wiring.py asks every route of every service, mounted
ones included.

Usage in a service's `app/main.py`:

    from herd_common.exact_paths import answer_exact_paths

    app = FastAPI(...)
    answer_exact_paths(app)
"""

from fastapi import FastAPI


def answer_exact_paths(app: FastAPI) -> None:
    """Make `app` answer a path at the route defined at exactly that path, else 404."""
    app.router.redirect_slashes = False
