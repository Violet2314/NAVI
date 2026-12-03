"""Read local traces, inspect the memory catalog and explicitly end L0."""

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/api/runtime", tags=["Runtime"])


def _agent(request: Request):
    agent = getattr(request.app.state, "agent_loop", None)
    if agent is None:
        raise HTTPException(503, "Agent is not initialized")
    return agent


@router.get("/traces/{run_id}")
def read_trace(run_id: str, request: Request):
    try:
        return _agent(request).trace_store.read(run_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "Trace not found") from exc


@router.get("/memory/catalog")
async def memory_catalog(request: Request):
    memory = _agent(request).layered_memory
    if memory is None:
        raise HTTPException(409, "Layered memory is disabled")
    return await memory.refresh_catalog()


@router.post("/sessions/{chat_id}/end")
async def end_session(chat_id: str, request: Request):
    result = await _agent(request).end_session(f"local_ws:{chat_id}")
    return {"chat_id": chat_id, **result}
