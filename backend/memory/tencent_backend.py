"""TencentDB Agent Memory v3 adapter, matching the upstream Python SDK wire API.

Reference: Tencent/TencentDB-Agent-Memory, sdk/memory-core/python/
tencentdb_agent_memory/v3/client.py and _v3_http.py. No upstream code is vendored.
"""

from __future__ import annotations

import os


class TencentMemoryBackend:
    def __init__(self, config: dict):
        self.endpoint = str(config.get("endpoint", "")).rstrip("/")
        self.api_key = os.getenv(config.get("api_key_env", "TENCENT_MEMORY_API_KEY"), "")
        self.service_id = config.get("service_id", "")
        self.scope = {key: config.get(key, "") for key in ("team_id", "agent_id", "user_id")}
        self.timeout = float(config.get("timeout_sec", 10))
        if not self.endpoint or not self.service_id or not self.api_key or not all(self.scope.values()):
            raise ValueError("Tencent memory requires endpoint, service_id, API key and team/agent/user ids")

    def _post(self, path: str, **payload) -> dict:
        import httpx
        response = httpx.post(
            f"{self.endpoint}/v3/{path}", json={**self.scope, **payload},
            headers={"Authorization": f"Bearer {self.api_key}", "x-tdai-service-id": self.service_id},
            timeout=self.timeout,
        )
        response.raise_for_status()
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("code") != 0:
            raise RuntimeError(f"Tencent Memory {path} failed: {envelope.get('message') if isinstance(envelope, dict) else 'invalid response'}")
        data = envelope.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError("Tencent memory data must be an object")
        return data

    def submit_conversation(self, session_id: str, messages: list[dict]) -> dict:
        if not session_id:
            raise ValueError("Writes require an explicit session_id")
        return self._post("conversation/add", session_id=session_id, messages=messages)

    def search(self, query: str, limit: int = 5) -> dict:
        # Omit session_id intentionally: L1 facts are recalled across sessions.
        return self._post("atomic/search", query=query, limit=limit)

    def catalog(self) -> dict:
        return self._post("scenario/ls", path_prefix="")

    def read_scenario(self, path: str) -> dict:
        return self._post("scenario/read", path=path)

    def read_persona(self) -> dict:
        return self._post("core/read")
