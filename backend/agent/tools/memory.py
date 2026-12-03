"""Explicit, bounded reads into L1/L2/L3 memory."""

import asyncio
import json

from agent.tools.base import Tool


class MemoryTool(Tool):
    name = "memory"
    description = ("Search L1 user facts, read L2 scenario Markdown or L3 persona on demand. "
                   "Remember only explicit user facts with stable semantic slots; a new value replaces that slot.")
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["catalog", "search", "read_scenario", "read_persona", "remember", "write_scenario"]},
            "query": {"type": "string"}, "path": {"type": "string"},
            "source": {"type": "string", "enum": ["local", "tencent"]},
            "slot": {"type": "string"}, "content": {"type": "string"},
        },
        "required": ["action"],
    }

    def __init__(self, memory):
        self.memory = memory

    async def execute(self, action: str, query: str = "", path: str = "", source: str = "local",
                      slot: str = "", content: str = "") -> str:
        if action == "catalog":
            result = await self.memory.refresh_catalog()
        elif action == "search":
            result = await asyncio.to_thread(self.memory.search, query)
        elif action == "read_scenario":
            result = await asyncio.to_thread(self.memory.read_scenario, path, source)
        elif action == "read_persona":
            result = await asyncio.to_thread(self.memory.read_persona, path)
        elif action == "remember":
            result = await asyncio.to_thread(self.memory.atoms.remember, slot, content, "agent_tool")
        elif action == "write_scenario":
            result = await asyncio.to_thread(self.memory.write_scenario, path, content)
        else:
            raise ValueError(f"Unknown memory action: {action}")
        return json.dumps(result, ensure_ascii=False)[:self.memory.context_chars]
