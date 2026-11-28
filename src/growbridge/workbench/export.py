"""The two download routes of the result export.

The zip is built in a worker thread and fully written before the answer starts, so a slow pack
leaves other requests alone and a failure is an error answer, never half a zip.
"""

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from growbridge.export.service import ExportService, ZipResult
from growbridge.ports import Actor
from growbridge.workbench.rounds import Dependency, PathId
from growbridge.workbench.scope import project_read
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService

CHUNK_BYTES = 65536
Lang = Literal["en", "zh"]


def _download(result: ZipResult) -> StreamingResponse:
    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Content-Length": str(result.size),
    }
    return StreamingResponse(
        iter(lambda: result.file.read(CHUNK_BYTES), b""),
        media_type="application/zip",
        headers=headers,
        background=BackgroundTask(result.file.close),
    )


def add_export_routes(
    router: APIRouter,
    operator: Dependency,
    service: ExportService,
    workflow: WorkflowService,
    access: Access | None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/rounds/{round_id}/export")
    async def export_round(round_id: PathId, actor: Operator, lang: Lang = "en"):
        project_id = workflow.store.round(round_id).project_id  # unknown round: refused
        project_read(access, actor, project_id, lambda: denials.unknown("round", round_id))
        return _download(await asyncio.to_thread(service.round_zip, round_id, lang))

    @router.get("/projects/{project_id}/export")
    async def export_project(project_id: PathId, actor: Operator, lang: Lang = "en"):
        project_read(access, actor, project_id, lambda: denials.unknown("project", project_id))
        result = await asyncio.to_thread(service.project_zip, project_id, lang, actor.id)
        return _download(result)
