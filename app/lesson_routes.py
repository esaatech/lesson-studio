"""Lesson routes. The owner id comes from the sign-in token, never from the body."""

import re
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.auth import owner_id_from_authorization
from app.beat_redraw import RedrawFailed, redraw_lesson_beat
from app.beat_kind import parse_kind
from app.config import get_settings
from app.db import get_session
from app.export_service import ExportFailed, write_export
from app.lesson.page import rewrite_lesson_page
from app.lesson_store import (
    LessonCreate,
    LessonRecord,
    LessonStore,
    SqlLessonStore,
    insert_beat_after,
    new_beat_id,
)
from app.render_service import RenderFailed, run_queued_render, write_render
from app.script_queue import CloudTaskError, verify_worker
from app.script_service import ScriptFailed, run_queued_script, write_script

_MEDIA_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.mp3$")
_READY_TO_RENDER = {"draft", "render_failed", "rendered"}
_READY_TO_EXPORT = {"rendered", "exported", "export_failed"}

router = APIRouter()


def require_owner(authorization: str = Header(default="")) -> str:
    return owner_id_from_authorization(authorization)


def get_lesson_store(session: Session = Depends(get_session)) -> LessonStore:
    return SqlLessonStore(session)


@router.post("/v1/lessons", response_model=LessonRecord, status_code=201)
async def create_lesson(
    body: LessonCreate,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    status = "draft" if body.beats else "drafting"
    lesson = store.create(owner_id, body.topic, body.beats, status)
    if body.beats:
        return lesson
    return await _finish_script(store, lesson)


@router.post("/v1/lessons/{lesson_id}/script", response_model=LessonRecord)
async def rewrite_script(
    lesson_id: uuid.UUID,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "drafting":
        return JSONResponse(status_code=409, content={"error": "Script is already being written."})
    marked = store.mark_status(lesson_id, "drafting")
    if marked is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    return await _finish_script(store, marked)


class ScriptTask(BaseModel):
    lesson_id: uuid.UUID


@router.post("/internal/lessons/script")
async def draft_from_queue(
    body: ScriptTask,
    authorization: str = Header(default=""),
    x_cloudtasks_taskretrycount: str = Header(default="0"),
    store: LessonStore = Depends(get_lesson_store),
) -> JSONResponse:
    try:
        retry_count = verify_worker(authorization, x_cloudtasks_taskretrycount)
    except CloudTaskError as exc:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message})
    status_code, payload = await run_queued_script(store, body.lesson_id, retry_count)
    return JSONResponse(status_code=status_code, content=payload)


async def _finish_script(store: LessonStore, lesson: LessonRecord) -> LessonRecord | JSONResponse:
    try:
        return await write_script(store, lesson)
    except ScriptFailed as exc:
        return JSONResponse(status_code=502, content={"error": exc.message, "id": str(exc.lesson_id)})
    except CloudTaskError as exc:
        store.mark_status(lesson.id, "draft_failed")
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message, "id": str(lesson.id)})


@router.get("/v1/lessons", response_model=list[LessonRecord])
def list_lessons(
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> list[LessonRecord]:
    return store.list_for_owner(owner_id)


class BeatUpdate(BaseModel):
    text: str
    visual: str = ""
    kind: Literal["intro", "wording", "template", "concept"] = "concept"
    checkpoint: bool = False

    @field_validator("text")
    @classmethod
    def spoken_line_is_present(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Spoken line is required")
        return cleaned

    @field_validator("kind", mode="before")
    @classmethod
    def kind_is_current(cls, value: object) -> str:
        return parse_kind(value, "concept") or "concept"


class BeatCreate(BeatUpdate):
    after: str | None = None

    @field_validator("after")
    @classmethod
    def after_names_a_line(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


@router.post("/v1/lessons/{lesson_id}/beats", response_model=LessonRecord, status_code=201)
def create_beat(
    lesson_id: uuid.UUID,
    body: BeatCreate,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "rendering":
        return JSONResponse(status_code=409, content={"error": "The lesson is being made. Wait until it finishes to add a line."})
    if lesson.status == "exporting":
        return JSONResponse(status_code=409, content={"error": "The video is being made. Wait until it finishes to add a line."})
    from app.hold_beat import is_hold_beat

    spoken = [beat for beat in lesson.beats if not is_hold_beat(beat)]
    if len(spoken) >= 100:
        return JSONResponse(status_code=409, content={"error": "A lesson can have up to 100 lines."})
    beat = {
        "id": new_beat_id(lesson.beats),
        "text": body.text,
        "visual": body.visual.strip(),
        "kind": body.kind,
        "checkpoint": body.checkpoint,
    }
    placed = insert_beat_after(lesson.beats, body.after, beat)
    if placed is None:
        return JSONResponse(status_code=404, content={"error": "Line not found"})
    saved = store.save_beats(lesson_id, placed)
    if saved is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if saved.html_file.strip():
        rewrite_lesson_page(saved.html_file, saved.beats)
    return saved


@router.patch("/v1/lessons/{lesson_id}/beats/{beat_id}", response_model=LessonRecord)
def update_beat(
    lesson_id: uuid.UUID,
    beat_id: str,
    body: BeatUpdate,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "rendering":
        return JSONResponse(status_code=409, content={"error": "The lesson is being made. Wait until it finishes to edit a line."})
    if lesson.status == "exporting":
        return JSONResponse(status_code=409, content={"error": "The video is being made. Wait until it finishes to edit a line."})
    saved = store.update_beat(lesson_id, beat_id, body.text, body.visual.strip(), body.kind, body.checkpoint)
    if saved is None:
        return JSONResponse(status_code=404, content={"error": "Line not found"})
    return saved


class BeatLayout(BaseModel):
    piece: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
    x: float = Field(ge=-50, le=50)
    y: float = Field(ge=-50, le=50)


@router.post("/v1/lessons/{lesson_id}/beats/{beat_id}/redraw", response_model=LessonRecord)
async def redraw_beat(
    lesson_id: uuid.UUID,
    beat_id: str,
    body: BeatUpdate,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "rendering":
        return JSONResponse(status_code=409, content={"error": "The lesson is being made. Wait until it finishes to draw this picture."})
    if lesson.status == "exporting":
        return JSONResponse(status_code=409, content={"error": "The video is being made. Wait until it finishes to draw this picture."})
    if not lesson.html_file.strip():
        return JSONResponse(status_code=409, content={"error": "Approve the script before drawing one picture."})
    if not any(str(beat.get("id")) == beat_id for beat in lesson.beats):
        return JSONResponse(status_code=404, content={"error": "Line not found"})
    try:
        saved = await redraw_lesson_beat(
            store, lesson, beat_id, body.text, body.visual, body.kind, body.checkpoint
        )
    except RedrawFailed as exc:
        return JSONResponse(status_code=400, content={"error": exc.message})
    if saved.html_file.strip():
        rewrite_lesson_page(saved.html_file, saved.beats)
    return saved


@router.patch("/v1/lessons/{lesson_id}/beats/{beat_id}/layout", response_model=LessonRecord)
def update_beat_layout(
    lesson_id: uuid.UUID,
    beat_id: str,
    body: BeatLayout,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "rendering":
        return JSONResponse(status_code=409, content={"error": "The lesson is being made. Wait until it finishes to move a piece."})
    if lesson.status == "exporting":
        return JSONResponse(status_code=409, content={"error": "The video is being made. Wait until it finishes to move a piece."})
    saved = store.update_beat_layout(lesson_id, beat_id, body.piece, body.x, body.y)
    if saved is None:
        return JSONResponse(status_code=404, content={"error": "Line not found"})
    if saved.html_file.strip():
        rewrite_lesson_page(saved.html_file, saved.beats)
    return saved


@router.delete("/v1/lessons/{lesson_id}/beats/{beat_id}", response_model=LessonRecord)
def delete_beat(
    lesson_id: uuid.UUID,
    beat_id: str,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "rendering":
        return JSONResponse(status_code=409, content={"error": "The lesson is being made. Wait until it finishes to delete a line."})
    if lesson.status == "exporting":
        return JSONResponse(status_code=409, content={"error": "The video is being made. Wait until it finishes to delete a line."})
    from app.hold_beat import is_hold_beat

    if not any(str(beat.get("id")) == beat_id for beat in lesson.beats):
        return JSONResponse(status_code=404, content={"error": "Line not found"})
    spoken = [beat for beat in lesson.beats if not is_hold_beat(beat)]
    deleting_spoken = any(str(beat.get("id")) == beat_id for beat in spoken)
    if deleting_spoken and len(spoken) <= 1:
        return JSONResponse(status_code=409, content={"error": "A lesson needs at least one line."})
    saved = store.delete_beat(lesson_id, beat_id)
    if saved is None:
        return JSONResponse(status_code=404, content={"error": "Line not found"})
    if saved.html_file.strip():
        rewrite_lesson_page(saved.html_file, saved.beats)
    return saved


@router.post("/v1/lessons/{lesson_id}/render", response_model=LessonRecord)
async def render_lesson(
    lesson_id: uuid.UUID,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "rendering":
        return JSONResponse(status_code=409, content={"error": "The lesson is already being made."})
    if lesson.status not in _READY_TO_RENDER:
        return JSONResponse(status_code=409, content={"error": "Approve the script after it is ready."})
    from app.hold_beat import is_hold_beat

    if not lesson.beats:
        return JSONResponse(status_code=400, content={"error": "Generate a script before approving it."})
    if any(
        not str(beat.get("text") or "").strip() or not str(beat.get("visual") or "").strip()
        for beat in lesson.beats
        if not is_hold_beat(beat)
    ):
        return JSONResponse(
            status_code=400,
            content={"error": "Each line needs spoken words and an on-screen description."},
        )
    marked = store.mark_status(lesson_id, "rendering")
    if marked is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    return await _finish_render(store, marked)


class RenderTask(BaseModel):
    lesson_id: uuid.UUID


@router.post("/internal/lessons/render")
async def render_from_queue(
    body: RenderTask,
    authorization: str = Header(default=""),
    x_cloudtasks_taskretrycount: str = Header(default="0"),
    store: LessonStore = Depends(get_lesson_store),
) -> JSONResponse:
    audience = get_settings().cloud_tasks_render_target_url.strip() or None
    try:
        retry_count = verify_worker(authorization, x_cloudtasks_taskretrycount, audience)
    except CloudTaskError as exc:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message})
    status_code, payload = await run_queued_render(store, body.lesson_id, retry_count)
    return JSONResponse(status_code=status_code, content=payload)


@router.get("/v1/lessons/{lesson_id}/page", response_model=None)
def read_lesson_page(
    lesson_id: uuid.UUID,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> FileResponse | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    path = _owned_output(lesson.html_file if lesson else "")
    if lesson is None or path is None:
        return JSONResponse(status_code=404, content={"error": "The lesson page is not ready."})
    rewrite_lesson_page(str(path), lesson.beats)
    return FileResponse(path, media_type="text/html")


@router.get("/v1/lessons/{lesson_id}/media/{name}", response_model=None)
def read_lesson_media(
    lesson_id: uuid.UUID,
    name: str,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> FileResponse | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None or not _MEDIA_NAME.fullmatch(name):
        return JSONResponse(status_code=404, content={"error": "Audio not found."})
    path = _owned_output(str(Path(lesson.audio_dir) / name))
    if path is None:
        return JSONResponse(status_code=404, content={"error": "Audio not found."})
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


def _owned_output(raw: str) -> Path | None:
    if not raw.strip():
        return None
    root = Path(get_settings().output_dir).resolve()
    path = Path(raw).resolve()
    if not path.is_file() or not path.is_relative_to(root):
        return None
    return path


@router.post("/v1/lessons/{lesson_id}/export", response_model=LessonRecord)
async def export_lesson_video(
    lesson_id: uuid.UUID,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    if lesson.status == "exporting":
        return JSONResponse(status_code=409, content={"error": "The video is already being made."})
    if lesson.status not in _READY_TO_EXPORT:
        return JSONResponse(status_code=409, content={"error": "Make the lesson before exporting it."})
    if not lesson.html_file.strip():
        return JSONResponse(status_code=400, content={"error": "The lesson page is not ready."})
    marked = store.mark_status(lesson_id, "exporting")
    if marked is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    store.commit()
    return await _finish_export(store, marked)


@router.get("/v1/lessons/{lesson_id}/video", response_model=None)
def read_lesson_video(
    lesson_id: uuid.UUID,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> FileResponse | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    path = _owned_output(lesson.mp4_file if lesson else "")
    if lesson is None or path is None:
        return JSONResponse(status_code=404, content={"error": "The video is not ready."})
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"{path.stem}.mp4",
        headers={"Cache-Control": "no-store"},
    )


async def _finish_export(store: LessonStore, lesson: LessonRecord) -> LessonRecord | JSONResponse:
    try:
        return await write_export(store, lesson)
    except ExportFailed as exc:
        return JSONResponse(status_code=502, content={"error": exc.message, "id": str(exc.lesson_id)})


async def _finish_render(store: LessonStore, lesson: LessonRecord) -> LessonRecord | JSONResponse:
    try:
        return await write_render(store, lesson)
    except RenderFailed as exc:
        return JSONResponse(status_code=502, content={"error": exc.message, "id": str(exc.lesson_id)})
    except CloudTaskError as exc:
        store.mark_status(lesson.id, "render_failed")
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message, "id": str(lesson.id)})


@router.get("/v1/lessons/{lesson_id}", response_model=LessonRecord)
def read_lesson(
    lesson_id: uuid.UUID,
    owner_id: str = Depends(require_owner),
    store: LessonStore = Depends(get_lesson_store),
) -> LessonRecord | JSONResponse:
    lesson = store.get_for_owner(owner_id, lesson_id)
    if lesson is None:
        return JSONResponse(status_code=404, content={"error": "Lesson not found"})
    return lesson
