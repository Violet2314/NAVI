"""Local desktop controls for message-specific feedback and temporary quiet mode."""

from typing import Literal
import os
from datetime import datetime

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


class TopicRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool


class ActivityRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    seconds: int = Field(default=20, ge=1, le=300)


class FollowupRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    title: str = Field(min_length=1, max_length=500)
    due_at: str = Field(min_length=1, max_length=60)
    chat_id: str = Field(default='__proactive__', min_length=1, max_length=160)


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


@router.get('/events/{event_id}/history')
async def feedback_history(event_id: str):
    try:
        return engine().experience.feedback_history(event_id)
    except KeyError as exc:
        raise HTTPException(404, '找不到这条主动消息') from exc


@router.get('/preferences')
async def preferences():
    return engine().gate.list_topic_preferences()


@router.put('/preferences/{topic}')
async def preference(topic: str, body: TopicRequest):
    try:
        result = engine().set_topic_preference(topic, body.enabled)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await get_broadcaster().broadcast({'type': 'proactive.preferences', **result})
    return result


@router.post('/activity', status_code=204)
async def activity(body: ActivityRequest):
    engine().note_typing(body.seconds)


def candidate_view(instance, row):
    decision = row['decision'] or {}
    result = {key: row[key] for key in ('candidate_id', 'trigger_type', 'status', 'reason', 'observed_at', 'expires_at')}
    result.update(content=row['prepared_message'], suggested_task=decision.get('suggested_task', ''),
                  user_benefit=decision.get('user_benefit', ''))
    if row['event_id']:
        try:
            result['feedback'] = instance.experience.get_event(row['event_id'])
        except KeyError:
            # A recovered uncertain registration may lack a desktop delivery.
            # Listing the queue must still work; it cannot authorize feedback.
            result['feedback'] = None
    return result


@router.get('/opportunities')
async def opportunities(status: Literal['queued','processing','feed','delivered','cancelled','expired','dropped'] | None = None,
                        limit: int = Query(default=30, ge=1, le=100)):
    instance = engine()
    return [candidate_view(instance, row) for row in instance.opportunities.list(status=status, limit=limit)]


@router.get('/inbox')
async def inbox():
    instance = engine()
    return [candidate_view(instance, row) for row in instance.opportunities.list(status='feed')]


@router.delete('/opportunities/{candidate_id}')
async def withdraw(candidate_id: str):
    instance = engine()
    try:
        return candidate_view(instance, instance.opportunities.withdraw(candidate_id))
    except KeyError as exc:
        raise HTTPException(404, '找不到这条建议') from exc


@router.get('/decisions')
async def decisions(limit: int = Query(default=100, ge=1, le=500)):
    return engine().opportunities.decisions(limit)


@router.post('/followups', status_code=201)
async def followup(body: FollowupRequest):
    try:
        return engine().opportunities.create_followup(body.title, datetime.fromisoformat(body.due_at), chat_id=body.chat_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/followups')
async def followups():
    return engine().opportunities.list_followups()


@router.delete('/followups/{task_id}')
async def cancel_followup(task_id: str):
    try:
        return engine().opportunities.resolve_followup(task_id)
    except KeyError as exc:
        raise HTTPException(404, '找不到这个跟进事项') from exc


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
