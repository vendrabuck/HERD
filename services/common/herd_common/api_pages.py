"""The API pages of a service, working at any public prefix (issue #2335).

The gateway sends `/api/<service>/...` to a service with the prefix cut off, so a
service does not know the address a browser reached it at. FastAPI's own pages name
the description by a path from the root of the host (`/openapi.json`), which the
gateway sends to the web app. The pages registered here name it relative to their own
address, so a browser asks for it under the prefix the page itself came from, and a
request that reaches the container directly works the same way.

The served description carries one `servers` entry, also relative (`.`, the directory
the description is in), so "Try it out" on the page calls `/api/<service>/<route>`.
`app.openapi()` does not carry it.

FastAPI's `root_path` is not used for this: its application parameter is deprecated,
the server flag that replaces it (`--root-path`) also puts the prefix into every
request's path, which the request log prints, and either one repeats a prefix that is
the gateway's to choose.

The pages take their paths from FastAPI's defaults, and no service sets its own. A
page two segments deep would need another relative address;
tests/unit/test_api_pages_wiring.py follows each service's pages under its real prefix.

Usage in a service's `app/main.py`:

    from herd_common.api_pages import add_api_pages

    app = FastAPI(..., openapi_url=None)
    add_api_pages(app)
"""

from fastapi import FastAPI, Request
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse

OPENAPI_PATH = "/openapi.json"

# Both are read by the browser relative to the address they came from: the pages and
# the description are siblings, one segment below the service's public prefix.
DESCRIPTION_FROM_A_PAGE = "openapi.json"
SERVER_FROM_THE_DESCRIPTION = "."


def add_api_pages(app: FastAPI) -> None:
    """Register the OpenAPI description, the Swagger UI page, and the ReDoc page on
    `app`, which must have been built with `openapi_url=None`."""
    if app.openapi_url is not None:
        raise RuntimeError(
            "build the app with FastAPI(openapi_url=None): FastAPI has registered its own "
            "API pages, and they would answer instead of these"
        )
    # What FastAPI would have set; a reader of the attribute finds the real path.
    app.openapi_url = OPENAPI_PATH

    async def description(_request: Request) -> JSONResponse:
        # A copy: app.openapi() is the app's one cached document, and it stays without
        # a server entry for every other reader (the published /api/v1 contract).
        return JSONResponse({**app.openapi(), "servers": [{"url": SERVER_FROM_THE_DESCRIPTION}]})

    async def swagger_page(_request: Request) -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url=DESCRIPTION_FROM_A_PAGE, title=f"{app.title} - Swagger UI"
        )

    async def swagger_oauth2_redirect(_request: Request) -> HTMLResponse:
        return get_swagger_ui_oauth2_redirect_html()

    async def redoc_page(_request: Request) -> HTMLResponse:
        return get_redoc_html(openapi_url=DESCRIPTION_FROM_A_PAGE, title=f"{app.title} - ReDoc")

    app.add_route(OPENAPI_PATH, description, include_in_schema=False)
    app.add_route(app.docs_url, swagger_page, include_in_schema=False)
    app.add_route(
        app.swagger_ui_oauth2_redirect_url, swagger_oauth2_redirect, include_in_schema=False
    )
    app.add_route(app.redoc_url, redoc_page, include_in_schema=False)
