"""Spawn tool for creating background subagents."""

from typing import TYPE_CHECKING, Any

from agent.tools.routing import RoutedTool

if TYPE_CHECKING:
    from agent.subagent import SubagentManager


class SpawnTool(RoutedTool):
    """Tool to spawn a subagent for background task execution."""

    def __init__(self, manager: "SubagentManager"):
        super().__init__("cli", "direct")
        self._manager = manager

    @property
    def name(self) -> str:
        return "spawn"

    @property
    def description(self) -> str:
        return (
            "Spawn a subagent to handle a task in the background. "
            "Use this for complex or time-consuming tasks that can run independently. "
            "The subagent will complete the task and report back when done."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "The task for the subagent to complete",
                },
                "label": {
                    "type": "string",
                    "description": "Optional short label for the task (for display)",
                },
            },
            "required": ["task"],
        }

    async def execute(self, task: str, label: str | None = None, **kwargs: Any) -> str:
        """Spawn a subagent to execute the given task."""
        route = self._route.get()
        return await self._manager.spawn(
            task=task,
            label=label,
            origin_channel=route.channel,
            origin_chat_id=route.chat_id,
            session_key=route.key,
        )
