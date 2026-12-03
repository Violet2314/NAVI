"""Opt-in live model adapter. Never starts main.py, collectors or desktop channels."""

import asyncio
import json
from pathlib import Path


async def run(case: dict, environment: Path) -> dict:
    from agent.loop import AgentLoop
    from agent.navi_provider import NaviLLMProvider
    from bus.events import InboundMessage
    from bus.queue import MessageBus
    from config.navi import NaviConfig

    frozen = json.loads((environment / "environment.json").read_text(encoding="utf-8"))
    config = NaviConfig(data_dir=str(environment / "data"), memory_dir=str(environment / "memory"),
                        layered_memory={"enabled": True, "semantic": False}, tracing={"enabled": True})
    agent = AgentLoop(bus=MessageBus(), provider=NaviLLMProvider(), workspace=environment,
                      model=frozen["model"], max_iterations=int(frozen.get("max_iterations", 8)),
                      restrict_to_workspace=True, runtime_config=config)
    # The supplied baseline adapter only exposes memory. Broader action benchmarks
    # must provide their own adapter with explicit frozen tool implementations.
    for name in list(agent.tools.tool_names):
        if name != "memory":
            agent.tools.unregister(name)
    for atom in frozen.get("atoms", []):
        agent.layered_memory.atoms.remember(atom["slot"], atom["content"], "snapshot")
    message = InboundMessage(channel="benchmark", sender_id="fixture", chat_id=case["id"], content=case["input"]["content"])
    try:
        response = await agent._process_message(message)
        if agent._background_tasks:
            await asyncio.gather(*list(agent._background_tasks), return_exceptions=True)
        if response is None:
            raise ValueError("Benchmark agent returned no final response")
        return {"output": response.content, "events": agent.trace_store.read(response.metadata["run_id"]),
                "model": frozen["model"]}
    finally:
        agent.sessions.end(message.session_key)
        await agent.close_mcp()
