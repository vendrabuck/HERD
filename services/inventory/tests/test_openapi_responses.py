"""Every inventory operation publishes the schema of its success answer.

A handler that returns a schema object answers the same body with or without
`response_model=`, but without it the OpenAPI document no longer names the
answer's schema, and a client generated from the document loses the type. The
tables below name, by hand, the success status and the schema of every operation in
the document: `NAMED` for an operation whose success answer names a schema, and
`UNNAMED`, with its status and the reason, for one whose answer names none (a
free-form object, a file, or an empty 204).

The table must cover the document exactly: a new route with no row fails
`test_the_table_covers_every_published_operation`, and so does a route that drops
out of the document. A route excluded from the document (`include_in_schema=False`)
fails `test_every_served_route_is_in_the_document`, which reads the served routes
through public attributes only: the `router` of every module in `app.routers` and the
routes declared on the app itself. A route on a router defined anywhere else is not
seen by that walk; a router nested inside one of those fails the walk's own check
instead of passing silently.
"""

import importlib
import pkgutil

import pytest
from app.main import app
from fastapi.routing import APIRoute

REF = "#/components/schemas/"

# (method, path): (success status, schema name, whether the answer is a list of it).
NAMED = {
    # devices
    ("get", "/devices"): ("200", "PaginatedDeviceResponse", False),
    ("post", "/devices"): ("201", "DeviceResponse", False),
    ("post", "/devices/internal"): ("201", "DeviceResponse", False),
    ("post", "/devices/internal/requests/{request_id}/close"): (
        "200",
        "InstanceRequestClosedResponse",
        False,
    ),
    ("get", "/devices/health-config"): ("200", "HealthConfigEntry", True),
    ("post", "/devices/resolve-by-name"): ("200", "ResolveByNameResponse", False),
    ("post", "/devices/batch"): ("200", "DeviceBatchResponse", False),
    ("get", "/devices/{device_id}"): ("200", "DeviceResponse", False),
    ("put", "/devices/{device_id}"): ("200", "DeviceResponse", False),
    ("post", "/internal/devices/batch"): ("200", "InternalDeviceBatchEntry", True),
    ("get", "/devices/{device_id}/internal"): ("200", "DeviceResponse", False),
    ("post", "/devices/{device_id}/status"): ("200", "DeviceResponse", False),
    ("post", "/devices/status/batch"): ("200", "DeviceStatusBatchResponse", False),
    # bulk
    ("post", "/devices/import"): ("200", "BulkImportReport", False),
    ("post", "/templates/import"): ("200", "BulkImportReport", False),
    ("post", "/import/rehearsal"): ("200", "BulkRehearsalReport", False),
    # config versions
    ("get", "/devices/{device_id}/config-versions"): (
        "200",
        "PaginatedDeviceConfigVersions",
        False,
    ),
    ("post", "/devices/{device_id}/config-versions"): ("201", "DeviceConfigVersionDetail", False),
    ("get", "/devices/{device_id}/config-versions/diff"): ("200", "DeviceConfigDiff", False),
    ("get", "/devices/{device_id}/config-versions/latest/internal"): (
        "200",
        "DeviceConfigVersionDetail",
        False,
    ),
    ("get", "/devices/{device_id}/config-versions/{version_id}"): (
        "200",
        "DeviceConfigVersionDetail",
        False,
    ),
    ("post", "/devices/{device_id}/config-versions/{version_id}/restore"): (
        "201",
        "DeviceConfigVersionDetail",
        False,
    ),
    ("post", "/devices/{device_id}/config-versions/{version_id}/apply"): (
        "200",
        "DeviceConfigApplyResponse",
        False,
    ),
    # apply jobs
    ("post", "/devices/{device_id}/config-versions/{version_id}/schedule"): (
        "201",
        "ApplyJobResponse",
        False,
    ),
    ("get", "/devices/{device_id}/apply-jobs"): ("200", "PaginatedApplyJobs", False),
    ("get", "/apply-jobs/{job_id}"): ("200", "ApplyJobResponse", False),
    ("post", "/apply-jobs/{job_id}/confirm"): ("201", "ApplyJobResponse", False),
    ("get", "/devices/{device_id}/apply-jobs/internal"): (
        "200",
        "ApplyJobsInternalSummary",
        False,
    ),
    # device groups
    ("post", "/device-groups"): ("201", "DeviceGroupResponse", False),
    ("get", "/device-groups"): ("200", "PaginatedDeviceGroupResponse", False),
    ("get", "/device-groups/device/{device_id}"): ("200", "DeviceGroupMembershipResponse", True),
    ("get", "/device-groups/{group_id}"): ("200", "DeviceGroupDetailResponse", False),
    ("put", "/device-groups/{group_id}"): ("200", "DeviceGroupResponse", False),
    ("post", "/device-groups/{group_id}/devices/bulk"): ("200", "BulkResult", False),
    ("post", "/device-groups/{group_id}/devices/bulk-remove"): ("200", "BulkRemoveResult", False),
    ("post", "/device-groups/{group_id}/permissions/bulk"): ("200", "BulkResult", False),
    ("post", "/device-groups/{group_id}/permissions/bulk-remove"): (
        "200",
        "BulkRemoveResult",
        False,
    ),
    # drivers
    ("get", "/drivers"): ("200", "PaginatedDriverResponse", False),
    ("post", "/drivers"): ("201", "DriverPackageInfo", False),
    ("get", "/drivers/{driver_id}"): ("200", "DriverPackageInfo", False),
    ("put", "/drivers/{driver_id}"): ("200", "DriverPackageInfo", False),
    ("put", "/drivers/{driver_id}/file"): ("200", "DriverPackageInfo", False),
    # hypervisors
    ("get", "/hypervisors"): ("200", "PaginatedHypervisorResponse", False),
    ("post", "/hypervisors"): ("201", "HypervisorResponse", False),
    ("get", "/hypervisors/{hypervisor_id}/internal"): ("200", "HypervisorInternalResponse", False),
    ("get", "/hypervisors/by-secret/{secret_id}/internal"): (
        "200",
        "HypervisorSecretRefResponse",
        True,
    ),
    ("get", "/hypervisors/{hypervisor_id}"): ("200", "HypervisorResponse", False),
    ("put", "/hypervisors/{hypervisor_id}"): ("200", "HypervisorResponse", False),
    # ports
    ("get", "/devices/{device_id}/ports"): ("200", "PortResponse", True),
    ("post", "/devices/{device_id}/ports"): ("201", "PortResponse", False),
    ("post", "/devices/{device_id}/ports/bulk"): ("201", "PortResponse", True),
    ("get", "/ports/{port_id}"): ("200", "PortResponse", False),
    ("put", "/ports/{port_id}"): ("200", "PortResponse", False),
    # templates
    ("get", "/templates"): ("200", "PaginatedTemplateResponse", False),
    ("post", "/templates"): ("201", "TemplateResponse", False),
    ("get", "/templates/{template_id}"): ("200", "TemplateResponse", False),
    ("put", "/templates/{template_id}"): ("200", "TemplateResponse", False),
    ("get", "/templates/{template_id}/internal"): ("200", "TemplateResponse", False),
    ("get", "/templates/{template_id}/recipe-hold/{hypervisor_id}/internal"): (
        "200",
        "TemplateRecipeHoldResponse",
        False,
    ),
    # service
    ("get", "/version"): ("200", "VersionResponse", False),
}

# (method, path): success status, for an answer that names no schema; the comments say why.
UNNAMED = {
    # A file in the requested format (JSON or CSV), built by hand.
    ("get", "/devices/export"): "200",
    ("get", "/templates/export"): "200",
    # The archive bytes.
    ("get", "/drivers/{driver_id}/download"): "200",
    ("get", "/drivers/{driver_id}/internal-download"): "200",
    # Free-form objects: `{device_ids}`, the config schema, and the health probe.
    ("get", "/device-groups/visible-devices"): "200",
    ("get", "/drivers/{driver_id}/config-schema"): "200",
    ("get", "/health"): "200",
    # Deletes and the job cancel answer 204 with no body.
    ("delete", "/apply-jobs/{job_id}"): "204",
    ("delete", "/device-groups/{group_id}"): "204",
    ("delete", "/devices/{device_id}"): "204",
    ("delete", "/devices/{device_id}/internal"): "204",
    ("delete", "/drivers/{driver_id}"): "204",
    ("delete", "/hypervisors/{hypervisor_id}"): "204",
    ("delete", "/ports/{port_id}"): "204",
    ("delete", "/templates/{template_id}"): "204",
}


@pytest.fixture(scope="module")
def document() -> dict:
    app.openapi_schema = None  # rebuild from the routes, not a cached copy
    return app.openapi()


def _operations(document: dict) -> set[tuple[str, str]]:
    return {(method, path) for path, ops in document["paths"].items() for method in ops}


def _success(operation: dict) -> dict[str, dict]:
    """The operation's 2xx responses by status."""
    return {code: body for code, body in operation["responses"].items() if code.startswith("2")}


def _served() -> set[tuple[str, str]]:
    """(method, path) of every route the app's routers and the app itself declare."""
    package = importlib.import_module("app.routers")
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    for module in pkgutil.iter_modules(package.__path__, prefix=f"{package.__name__}."):
        routes += importlib.import_module(module.name).router.routes
    served = set()
    for route in routes:
        assert isinstance(route, APIRoute), f"not a plain route, extend this walk: {route!r}"
        served |= {(method.lower(), route.path) for method in route.methods}
    return served


def test_every_served_route_is_in_the_document(document):
    assert sorted(_served() ^ _operations(document)) == []


def test_the_table_covers_every_published_operation(document):
    assert not set(NAMED) & set(UNNAMED)
    published = _operations(document)
    assert sorted(published - set(NAMED) - set(UNNAMED)) == [], "operation with no table row"
    assert sorted((set(NAMED) | set(UNNAMED)) - published) == [], "row with no operation"


@pytest.mark.parametrize(("method", "path"), sorted(NAMED))
def test_an_operation_names_the_schema_of_its_success_answer(document, method, path):
    status, name, is_list = NAMED[(method, path)]
    success = _success(document["paths"][path][method])
    assert list(success) == [status]
    schema = success[status]["content"]["application/json"]["schema"]
    if is_list:
        assert schema["type"] == "array"
        schema = schema["items"]
    assert schema == {"$ref": REF + name}
    assert name in document["components"]["schemas"]


@pytest.mark.parametrize(("method", "path"), sorted(UNNAMED))
def test_an_operation_without_a_schema_is_listed_with_its_status(document, method, path):
    success = _success(document["paths"][path][method])
    assert list(success) == [UNNAMED[(method, path)]]
    content = success[UNNAMED[(method, path)]].get("content", {})
    assert "$ref" not in str(content)
