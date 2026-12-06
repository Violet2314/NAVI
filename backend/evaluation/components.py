"""Offline component adapters. These fixtures do not claim end-to-end model quality."""

import json
from datetime import datetime
from pathlib import Path


def run(case: dict, environment: Path) -> dict:
    frozen = json.loads((environment / "environment.json").read_text(encoding="utf-8"))
    data = case["input"]
    component = data["component"]
    if component == "memory":
        from memory.layers import LayeredMemory
        memory = LayeredMemory(environment, environment / "memory", {"semantic": False})
        for atom in data.get("atoms", []):
            memory.atoms.remember(atom["slot"], atom["content"], "benchmark")
        for scenario in data.get("scenarios", []):
            memory.write_scenario(scenario["path"], scenario["content"])
        result = {"catalog": memory.catalog(), "context": memory.context_catalog()}
        if data.get("query"):
            result["hits"] = memory.search(data["query"])["local"]
        if "read" in data:
            try:
                result["body"] = memory.read_scenario(data["read"])
            except (ValueError, OSError) as exc:
                result["error"] = type(exc).__name__
        return result
    if component == "l0":
        from session.manager import SessionManager
        sessions = SessionManager(environment, persistent=False)
        session = sessions.get_or_create("benchmark")
        session.add_message("user", data["text"])
        sessions.save(session)
        snapshot = sessions.end("benchmark")
        return {"extracted_messages": len(snapshot), "next_history": sessions.get_or_create("benchmark").get_history(),
                "persisted_files": len(list(sessions.sessions_dir.glob("*.jsonl")))}
    if component == "gate":
        from proactive.gate import GateKeeper
        from proactive.triggers import Trigger
        from proactive.experience import ExperienceLearner
        now = datetime.fromisoformat(data.get("now", frozen["now"]))
        db_path = str(environment / "gate.sqlite3")
        options = {"quiet_hours": tuple(data.get("quiet_hours", [0, 0])), "base_threshold": 0.5,
                   "min_interval_minutes": 15, "max_daily_proactive": data.get("max_daily", 10)}
        gate = GateKeeper(db_path, clock=lambda: now, **options)
        if data.get("last_sent_at"):
            gate.record_proactive("long_work", "care", now=datetime.fromisoformat(data["last_sent_at"]))
        if data.get("feedback"):
            learner = ExperienceLearner(gate)
            learner.register_proactive_event("event", "long_work", "care")
            learner.process_feedback("event", data["feedback"])
        if data.get("restart"):
            gate = GateKeeper(db_path, clock=lambda: now, **options)
        passed, reason = gate.should_speak(Trigger(type="long_work", urgency=data.get("urgency", 0.9)), now=now)
        return {"passed": passed, "reason": reason, "offsets": gate.get_stats()["threshold_offsets"]}
    if component == "buffer":
        from proactive.thought_buffer import ThoughtBuffer
        from proactive.triggers import Trigger
        now = datetime.fromisoformat(frozen["now"])
        buffer = ThoughtBuffer()
        for item in data["triggers"]:
            buffer.add(Trigger(**item), now=now)
        size = buffer.size
        ready = buffer.is_ready(now=now)
        merged = buffer.force_flush()
        return {"unique_count": size, "ready_immediately": ready,
                "primary": merged.type if merged else None,
                "urgency": merged.urgency if merged else None, "empty_after": buffer.is_empty}
    if component == "voice":
        from voice.realtime import parse_deep_request
        try:
            return {"request": parse_deep_request(data["arguments"])}
        except (ValueError, TypeError) as exc:
            return {"error": type(exc).__name__}
    if component == "trace":
        from observability.trace import TraceStore, record
        store = TraceStore(environment / "traces")
        with store.run("benchmark", input="fixture") as trace:
            record("model_response", content="fixture model output")
            record("tool_call", name="memory", arguments={"api_key": "fixture-secret", "query": "茶"})
            record("tool_result", name="memory", output="fixture tool output")
            record("run_result", output="fixture final result")
        events = store.read(trace.run_id)
        return {"events": events, "sequence": [event["event"] for event in events]}
    raise ValueError(f"Unknown component: {component}")
