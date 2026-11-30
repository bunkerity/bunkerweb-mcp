"""Job management handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from ..schemas.jobs import JobItem, RunJobsRequest
from .paging import DEFAULT_JOBS_LIMIT, page_jobs

if TYPE_CHECKING:
    from .params import BunkerWebClientProtocol, JobsRunParams, ListJobsParams


def _serialize_response(response: BaseModel) -> dict[str, Any]:
    """Serialize a Pydantic response model to dict."""
    return response.model_dump(mode="json", exclude_none=True)


async def handle_list_jobs(
    client: BunkerWebClientProtocol, params: ListJobsParams
) -> dict[str, Any]:
    """List scheduler jobs and history, one page at a time.

    ``data`` maps job names to their run history and cache metadata; the page keeps upstream order
    and adds ``total``, ``returned`` and ``next_offset`` (None on the last page).
    """
    result = _serialize_response(await client.list_jobs())
    return page_jobs(
        result, limit=params.limit, offset=params.offset, default_limit=DEFAULT_JOBS_LIMIT
    )


async def handle_run_jobs(client: BunkerWebClientProtocol, params: JobsRunParams) -> dict[str, Any]:
    """Trigger one or more scheduler jobs."""
    jobs = [JobItem(plugin=job.plugin, name=job.name) for job in params.jobs]
    request = RunJobsRequest(jobs=jobs)
    response = await client.run_jobs(request)
    return _serialize_response(response)
