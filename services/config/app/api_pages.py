"""The API pages of the config service, without herd_common (issue #2335).

Every other service registers these through herd_common.api_pages, whose docstring says
why the pages name the description relative to their own address. The config image does
not contain that package, so this module is a copy of its code; tests/test_api_pages.py
fails when the two differ in anything but this docstring.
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
