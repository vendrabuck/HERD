"""The rehearsal of a plan before it is stored (ADR 0020, ADM-2, issues #2592 and #2622): what
inventory says it would do with the rows, asked for in a request that writes nothing.

No plan is made unless inventory judged everything that was to be checked, and answered that it
would create and change nothing. Devices it refuses stay in the plan with its reason; a new
template it refuses makes no plan, so no stored plan holds one.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import httpx
from fastapi import status
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body

from app.services import device_plan_inventory as inventory
from app.services.committer import Outcome, outcome_of
from app.services.device_plan import PlanRefused
from app.services.device_plan_bodies import rehearsal_items
from app.services.device_plan_results import (
    NOT_REHEARSED_TEXT,
    ReportRow,
    is_database_failure,
    named,
    read_report,
    refusal_reason,
)
from app.services.device_plan_template import PlannedTemplate, import_row
from app.services.refusal_text import SENTENCE_MAX_LENGTH, bounded

logger = logging.getLogger(__name__)


async def rehearse_devices(
    token: str, rows: list[dict[str, Any]], template_name: str, topology_type: str
) -> dict[int, str]:
    """Inventory's own dry run of the rows: the reason of each row it refused. PlanRefused
    when it did not judge the rows, or said that it would change a device."""
    items = rehearsal_items(rows, template_name, topology_type)
    end = await inventory.send_import(token, items, dry_run=True, template=None)
    [report] = _rehearsed(end, "list", {None: [row["name"] for row in rows]})
    return _reasons(rows, report)


async def rehearse_template(
    token: str,
    planned: PlannedTemplate,
    rows: list[dict[str, Any]],
    topology_type: str | None,
) -> dict[int, str]:
    """Inventory's rehearsal of the template together with the devices on it, none among them:
    the reason of each device it refused, as `rehearse_devices`. It returns only when inventory
    would create the template, so no device is judged on a stored one of its name."""
    items = rehearsal_items(rows, planned.name, topology_type) if rows else []
    end = await inventory.send_rehearsal(token, [import_row(planned)], items)
    what = "template with its devices" if rows else "template"
    asked = {"templates": [planned.name], "devices": [row["name"] for row in rows]}
    [[answer], report] = _rehearsed(end, what, asked)
    _refuse_unless_created(planned, answer, what)
    return _reasons(rows, report)


def _reasons(rows: list[dict[str, Any]], report: list[ReportRow]) -> dict[int, str]:
    """The reason of each row the report refused, by row number."""
    judged = list(zip(rows, report, strict=True))
    changed = [row["name"] for row, answer in judged if answer.action in ("update", "skip")]
    if changed:
        logger.error("device_plan_create_only_not_honored", extra={"rows": len(changed)})
        raise PlanRefused(
            502,
            "create_only_not_honored",
            "The inventory would change devices that exist instead of refusing their names: "
            f"{named(changed)}. No plan was made and nothing was changed.",
        )
    return {
        row["number"]: NOT_REHEARSED_TEXT if is_database_failure(answer.reason) else answer.reason
        for row, answer in judged
        if answer.action == "reject"
    }


def _refuse_unless_created(planned: PlannedTemplate, answer: ReportRow, what: str) -> None:
    if answer.action == "create":
        return
    if answer.action != "reject":
        logger.error("device_plan_create_only_not_honored", extra={"rows": 1})
        raise PlanRefused(
            502,
            "create_only_not_honored",
            "The inventory would change a template that exists instead of refusing its name: "
            f"{planned.name}. No plan was made and nothing was changed.",
        )
    if is_database_failure(answer.reason):
        raise _not_checked("The inventory could not finish the check.", what)
    reason = bounded(answer.reason, SENTENCE_MAX_LENGTH)
    raise PlanRefused(
        422,
        "template_refused",
        f"The inventory refused the template, so no plan was made: {reason}",
    )


def _rehearsed(
    end: httpx.Response | Exception, what: str, asked: Mapping[str | None, list[str]]
) -> list[list[ReportRow]]:
    """The reports a rehearsal answered, or PlanRefused when it did not judge the rows. `asked`
    holds the names of the rows by the part of the answer that reports them, None for the whole
    of it; `what` is what was to be checked, for the sentence."""
    outcome = outcome_of(end)
    if outcome is Outcome.REFUSED:
        raise _not_checked(_why_refused(end), what)
    if outcome is not Outcome.DONE:
        raise _not_checked("The inventory did not answer.", what)
    try:
        body = read_json_body(end, expect=dict)
        return [
            read_report(body if part is None else body.get(part), names, dry_run=True)
            for part, names in asked.items()
        ]
    except UpstreamBodyUnusable as exc:
        logger.warning("device_plan_rehearsal_unusable", extra={"reason": exc.reason})
        raise _not_checked("The inventory's answer could not be read.", what) from exc


def _why_refused(resp: httpx.Response) -> str:
    if resp.status_code == status.HTTP_401_UNAUTHORIZED:
        return "Your sign-in ended before the check."
    reason = refusal_reason(resp)
    # `_not_checked` goes on with a sentence of its own, and most of inventory's have no period.
    end = "" if reason.rstrip().endswith((".", "!", "?")) else "."
    return f"The inventory refused the check: {reason.rstrip()}{end}"


def _not_checked(why: str, what: str) -> PlanRefused:
    return PlanRefused(
        502,
        "list_not_checked",
        f"{why} The {what} could not be checked, so no plan was made. Try again.",
    )
