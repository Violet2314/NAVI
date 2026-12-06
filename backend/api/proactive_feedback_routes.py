"""Local desktop controls for message-specific feedback and temporary quiet mode."""

from typing import Literal
import os

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from bus.broadcaster import get_broadcaster

router = APIRouter(prefix="/api/proactive", tags=["Proactive feedback"])


def engine():
    from api.routes import _proactive_engine_ref
    if _proactive_engine_ref is None:
        raise HTTPException(503, "主动对话尚未就绪")
    return _proactive_engine_ref


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feedback: Literal["accept", "reject", "ignore"]
    quiet_hours: float | None = Field(default=None, gt=0, le=24, allow_inf_nan=False, strict=True)


class QuietRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_minutes: int = Field(default=120, ge=1, le=1440, strict=True)


@router.post("/events/{event_id}/seen")
async def seen(event_id: str):
    try:
        instance = engine()
        # A foreground page can stay open while its user is away. Reuse desktop
        # input-idle detection as a veto, never as positive evidence of reading.
        if os.name == 'nt':
            from collector.idle_detector import get_idle_seconds
            if get_idle_seconds() >= 120:
                return instance.experience.get_event(event_id)
        return instance.experience.seen(event_id, "local_ws", "__proactive__")
    except KeyError as exc:
        raise HTTPException(404, "找不到这条主动消息") from exc


@router.get("/events/{event_id}")
async def event(event_id: str):
    try:
        return engine().experience.get_event(event_id)
    except KeyError as exc:
        raise HTTPException(404, "找不到这条主动消息") from exc


@router.post("/events/{event_id}/feedback")
async def feedback(event_id: str, body: FeedbackRequest):
    try:
        result = engine().submit_feedback(event_id, body.feedback, quiet_hours=body.quiet_hours)
    except KeyError as exc:
        raise HTTPException(404, "找不到这条主动消息") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await get_broadcaster().broadcast({"type": "proactive.feedback", **result})
    return result


@router.get("/events")
async def events(limit: int = Query(default=30, ge=1, le=100)):
    return engine().experience.list_events(limit)


@router.post("/quiet")
async def quiet(body: QuietRequest):
    instance = engine()
    instance.set_quiet(body.duration_minutes / 60)
    result = instance.gate.get_stats()
    await get_broadcaster().broadcast({"type": "proactive.quiet", **result})
    return result


@router.delete("/quiet")
async def resume():
    instance = engine()
    instance.resume()
    result = instance.gate.get_stats()
    await get_broadcaster().broadcast({"type": "proactive.quiet", **result})
    return result
