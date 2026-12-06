"""Task-local routing for tools shared by concurrent conversations."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agent.tools.base import Tool


@dataclass(frozen=True)
class ToolRoute:
    channel: str = ""
    chat_id: str = ""
    message_id: str | None = None
    session_key: str | None = None

    @property
    def key(self) -> str:
        return self.session_key or f"{self.channel}:{self.chat_id}"


class RoutedTool(Tool):
    def __init__(self, channel: str = "", chat_id: str = "", message_id: str | None = None):
        self._route: ContextVar[ToolRoute] = ContextVar(
            f"{type(self).__name__}_route", default=ToolRoute(channel, chat_id, message_id)
        )

    def set_context(self, channel: str, chat_id: str, message_id: str | None = None) -> None:
        self._route.set(ToolRoute(channel, chat_id, message_id))

    @contextmanager
    def bind_context(self, channel: str, chat_id: str, message_id: str | None = None,
                     *, session_key: str | None = None):
        token = self._route.set(ToolRoute(channel, chat_id, message_id, session_key))
        try:
            yield
        finally:
            self._route.reset(token)
