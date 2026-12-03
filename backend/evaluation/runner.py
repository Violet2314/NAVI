"""Run versioned JSONL cases against isolated copies of hashed environment snapshots."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import inspect
import json
import re
import shutil
import tempfile
import time
from pathlib import Path


def snapshot_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Snapshots must contain regular files, not symlinks")
        if path.is_file():
            name = path.relative_to(directory).as_posix().encode("utf-8")
            body = path.read_bytes()
            digest.update(len(name).to_bytes(8, "big") + name + len(body).to_bytes(8, "big") + body)
    return digest.hexdigest()


def load_callable(reference: str):
    module, name = reference.split(":", 1)
    return getattr(importlib.import_module(module), name)


async def invoke(function, *args):
    value = function(*args)
    return await value if inspect.isawaitable(value) else value


def resolve(value, path: str):
    for part in path.split(".") if path else []:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def check_rule(observation: dict, check: dict) -> dict:
    kind = check["kind"]
    try:
        actual = resolve(observation, check.get("path", ""))
        expected = check.get("value")
        text = actual if isinstance(actual, str) else json.dumps(actual, ensure_ascii=False)
        if kind == "equals":
            passed = actual == expected
        elif kind == "contains":
            passed = str(expected) in text
        elif kind == "not_contains":
            passed = str(expected) not in text
        elif kind == "matches":
            passed = re.search(str(expected), text) is not None
        elif kind in ("tool_called", "tool_not_called"):
            names = [event["data"].get("name") for event in observation.get("events", [])
                     if event.get("event") == "tool_call"]
            passed = (expected in names) == (kind == "tool_called")
        else:
            raise ValueError(f"Unknown deterministic rule: {kind}")
        return {"kind": kind, "passed": passed, "actual": actual, "expected": expected}
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        return {"kind": kind, "passed": False, "error": str(exc)}


async def run_case(case: dict, case_dir: Path, adapter_override: str | None = None, judge=None) -> dict:
    started = time.monotonic()
    try:
        if not case.get("checks"):
            raise ValueError("Passing criteria must be written before execution")
        snapshot = (case_dir / case["snapshot"]).resolve()
        if not snapshot.is_dir() or snapshot_digest(snapshot) != case["snapshot_sha256"]:
            raise ValueError("Frozen environment snapshot is missing or its hash changed")
        adapter = load_callable(adapter_override or case.get("adapter", "evaluation.components:run"))
        with tempfile.TemporaryDirectory(prefix="navi-benchmark-") as temporary:
            environment = Path(temporary) / "environment"
            shutil.copytree(snapshot, environment)
            observation = await invoke(adapter, case, environment)
            checks = [check_rule(observation, check) for check in case["checks"] if check["kind"] != "llm_judge"]
            for check in (item for item in case["checks"] if item["kind"] == "llm_judge"):
                if not all(item["passed"] for item in checks):
                    checks.append({"kind": "llm_judge", "passed": False, "skipped": "deterministic_check_failed"})
                elif judge is None:
                    checks.append({"kind": "llm_judge", "passed": False, "error": "An explicit --judge callable is required"})
                else:
                    verdict = await invoke(judge, check["rubric"], case["input"], observation)
                    checks.append({"kind": "llm_judge", "passed": verdict.get("passed") is True,
                                   "reason": verdict.get("reason", "")})
            result = {"id": case["id"], "passed": all(check["passed"] for check in checks),
                      "checks": checks, "observation": observation}
    except Exception as exc:
        result = {"id": case.get("id", "unknown"), "passed": False, "error": str(exc)}
    return {**result, "duration_ms": round((time.monotonic() - started) * 1000)}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--adapter", help="module:function overriding the case adapter")
    parser.add_argument("--judge", help="Opt-in module:function returning {passed: bool, reason: str}")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    cases = [json.loads(line) for line in args.cases.read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = [case["id"] for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("Case ids must be unique")
    judge = load_callable(args.judge) if args.judge else None
    results = [await run_case(case, args.cases.parent, args.adapter, judge) for case in cases]
    regressions = []
    if args.baseline:
        previous = json.loads(args.baseline.read_text(encoding="utf-8"))
        passed_before = {case["id"] for case in previous["cases"] if case["passed"]}
        regressions = [case["id"] for case in results if case["id"] in passed_before and not case["passed"]]
    report = {"schema_version": 1, "total": len(results), "passed": sum(case["passed"] for case in results),
              "regressions": regressions, "cases": results}
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized, encoding="utf-8")
    print(serialized)
    return 0 if results and all(case["passed"] for case in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
