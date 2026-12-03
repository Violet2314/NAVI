"""Append-only JSONL traces. ContextVars keep concurrent runs isolated."""

from __future__ import annotations

import json
import asyncio
import logging
import re
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_current: ContextVar[RunTrace | None] = ContextVar("navi_trace", default=None)
_SECRET = re.compile(r"(^|_)(api_key|authorization|password|secret|token)$", re.I)


def _serializable(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, dict):
        return {str(k): "[redacted]" if _SECRET.search(str(k)) else _serializable(v)
                for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_serializable(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"\bBearer\s+[^\s\"']+", "Bearer [redacted]", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


class RunTrace:
    def __init__(self, directory: Path, kind: str, parent_id: str | None):
        self.run_id = uuid.uuid4().hex
        self.kind = kind
        self.parent_id = parent_id
        self.path = directory / f"{self.run_id}.jsonl"
        self._lock = threading.Lock()
        self._sequence = 0

    def emit(self, event: str, **data: Any) -> None:
        with self._lock:
            self._sequence += 1
            record = {
                "schema_version": 1, "run_id": self.run_id,
                "parent_run_id": self.parent_id, "kind": self.kind,
                "sequence": self._sequence,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": event, "data": _serializable(data),
            }
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                logger.exception("Cannot append execution trace %s", self.run_id)


def record(event: str, **data: Any) -> None:
    if trace := _current.get():
        trace.emit(event, **data)


class TraceStore:
    def __init__(self, directory: Path, enabled: bool = True):
        self.directory = Path(directory)
        self.enabled = enabled

    @contextmanager
    def run(self, kind: str, **input_data: Any):
        if not self.enabled:
            yield None
            return
        parent = _current.get()
        trace = RunTrace(self.directory, kind, parent.run_id if parent else None)
        token = _current.set(trace)
        trace.emit("run_started", **input_data)
        try:
            yield trace
        except BaseException as exc:
            trace.emit("run_finished", status="cancelled" if isinstance(exc, asyncio.CancelledError)
                       else "error", error=type(exc).__name__, message=str(exc))
            raise
        else:
            trace.emit("run_finished", status="completed")
        finally:
            _current.reset(token)

    def read(self, run_id: str) -> list[dict]:
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("Invalid run id")
        return [json.loads(line) for line in
                (self.directory / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines() if line]


def traced(kind: str):
    """Trace one async entry point on an object exposing trace_store."""
    def decorate(function):
        @wraps(function)
        async def wrapped(self, *args, **kwargs):
            with self.trace_store.run(kind, input=args, options=kwargs) as trace:
                result = await function(self, *args, **kwargs)
                record("run_result", output=result)
                if trace and hasattr(result, "metadata"):
                    result.metadata = {**result.metadata, "run_id": trace.run_id}
                return result
        return wrapped
    return decorate
