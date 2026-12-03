"""Promote a real trace to a benchmark case with prewritten criteria and a supplied snapshot."""

import argparse
import json
import os
import shutil
from pathlib import Path

from evaluation.runner import snapshot_digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--criteria", type=Path, required=True, help="JSON array of pass conditions written before replay")
    parser.add_argument("--output", type=Path, required=True, help="JSONL case file to append to")
    args = parser.parse_args()
    events = [json.loads(line) for line in args.trace.read_text(encoding="utf-8").splitlines() if line]
    start = next(event for event in events if event["event"] == "run_started")
    if start["kind"] != "agent":
        raise ValueError("Capture expects an agent trace, not a voice connection or memory worker trace")
    checks = json.loads(args.criteria.read_text(encoding="utf-8"))
    if not isinstance(checks, list) or not checks:
        raise ValueError("Non-empty passing criteria are required")
    run_id = start["run_id"]
    snapshot_digest(args.snapshot)  # Validate before copying.
    destination = args.output.parent / "snapshots" / run_id
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(args.snapshot, destination)
    inbound = start["data"]["input"][0]
    case = {"id": run_id, "provenance": {"kind": "captured_trace", "run_id": run_id},
            "adapter": "evaluation.agent_adapter:run", "input": {"content": inbound["content"]},
            "snapshot": Path(os.path.relpath(destination, args.output.parent)).as_posix(),
            "snapshot_sha256": snapshot_digest(destination), "checks": checks}
    with args.output.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"Captured {run_id}; model calls occur only when this case is explicitly run.")


if __name__ == "__main__":
    main()
