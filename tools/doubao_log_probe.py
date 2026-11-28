#!/usr/bin/env python3
"""Read Doubao's own agent_infra log to see what the 工作 runtime is doing.

Doubao's desktop client keeps a plain-text, append-only log of every tool call
the 工作 (work) agent makes.  Unlike the renderer DOM -- which exposes no
"generating" text at all -- this log carries the conversation id, a monotonic
task id, the tool name, the duration and whether it succeeded.

Read-only: nothing here touches Doubao, it only stats and tails a file.

Usage:
    python tools/doubao_log_probe.py            # one snapshot
    python tools/doubao_log_probe.py --watch 20 # sample every 20s
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any

LOG_ROOT = Path(os.environ.get("LOCALAPPDATA", "")) / "Doubao" / "User Data" / "sdk_storage" / "log"
AGENT_DIR = LOG_ROOT / "agent_infra"

# [2026-11-28T11:03:53.495+08:00](16328|26188)[I][local_runtime_module_file.cpp:301] message
LINE_RE = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+08:00)\]"
    r"\((?P<pid>\d+)\|(?P<tid>\d+)\)"
    r"\[(?P<level>[IWE])\]"
    r"\[(?P<src>[^\]]+)\]"
    r"\s*(?P<msg>.*)$"
)
INVOKE_RE = re.compile(r"agent_infra invoke, method=(?P<method>[a-z_:]+)")
RESULT_RE = re.compile(
    r"agent_infra invoke result, task_id=(?P<task>\d+), result_bytes=(?P<bytes>\d+), "
    r"ok=(?P<ok>true|false)"
)
CONV_RE = re.compile(r'"conversation_id":"(?P<conv>[^"]+)"')
TASK_RE = re.compile(r"task_id=(?P<task>\d+)")


def active_log() -> Path | None:
    """The log of the process still holding the runtime open."""
    if not AGENT_DIR.is_dir():
        return None
    files = [p for p in AGENT_DIR.glob("agent_infra_*.log") if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def tail_events(path: Path, max_bytes: int = 400_000) -> list[dict[str, Any]]:
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > max_bytes:
            handle.seek(size - max_bytes)
            handle.readline()  # drop the partial first line
        raw = handle.read().decode("utf-8", "replace")

    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        found = LINE_RE.match(line)
        if not found:
            continue
        msg = found.group("msg")
        event: dict[str, Any] = {
            "ts": found.group("ts"),
            "level": found.group("level"),
            "msg": msg,
        }
        invoke = INVOKE_RE.search(msg)
        if invoke:
            event["event"] = "invoke"
            event["method"] = invoke.group("method")
        result = RESULT_RE.search(msg)
        if result:
            event["event"] = "result"
            event["task_id"] = int(result.group("task"))
            event["ok"] = result.group("ok") == "true"
            event["bytes"] = int(result.group("bytes"))
        conv = CONV_RE.search(msg)
        if conv:
            event["conversation"] = conv.group("conv")
        task = TASK_RE.search(msg)
        if task and "task_id" not in event:
            event["task_id"] = int(task.group("task"))
        # "local_runtime:..." is a tool namespace, not a lifecycle message, so
        # match the few explicit sentences instead of the bare word.
        if "shutdown requested" in msg or "sdk runtime: stopped" in msg or "sdk runtime: shutting down" in msg:
            event["event"] = "lifecycle"
        events.append(event)
    return events


def snapshot(quiet_seconds: float = 20.0, path: Path | None = None) -> dict[str, Any]:
    """Current reading: is the agent runtime writing right now, and what was last?"""
    path = path or active_log()
    if not path:
        return {"source": "log", "ok": False, "error": "没有找到 agent_infra 日志目录"}

    stat = path.stat()
    age = time.time() - stat.st_mtime
    events = tail_events(path)
    calls = [e for e in events if e.get("event") in ("invoke", "result")]
    last = calls[-1] if calls else None
    conversations = sorted({e["conversation"] for e in events if e.get("conversation")})
    methods = [e["method"] for e in events if e.get("event") == "invoke"]

    return {
        "source": "log",
        "ok": True,
        "file": path.name,
        "size": stat.st_size,
        "quiet_seconds": round(age, 1),
        # Doubao writes nothing at all while idle, so a recent write is a
        # strong (if slightly laggy) "a task is running" signal.
        "busy": age <= quiet_seconds,
        "last_event": last,
        "last_method": methods[-1] if methods else "",
        "tool_calls": len([e for e in events if e.get("event") == "invoke"]),
        "conversations": conversations[-3:],
        "max_task_id": max((e["task_id"] for e in calls if e.get("task_id")), default=0),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", type=float, default=0, help="重复采样的间隔秒数")
    ap.add_argument("--quiet", type=float, default=20.0, help="多久没写入算空闲")
    ap.add_argument("--file", default="", help="指定的日志文件（默认取最新的那个）")
    ap.add_argument("--timeline", action="store_true", help="打印工具调用时间线")
    args = ap.parse_args()

    target = Path(args.file) if args.file else None
    if args.timeline:
        path = target or active_log()
        if not path:
            print("没有日志")
            return 1
        for event in tail_events(path):
            if event.get("event") in ("invoke", "lifecycle"):
                conv = (event.get("conversation") or "")[-6:]
                print(f"{event['ts']}  {event.get('method') or event['msg'][:50]}  conv=…{conv}")
        return 0

    while True:
        print(json.dumps(snapshot(args.quiet, target), ensure_ascii=False, indent=1))
        if args.watch <= 0:
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    raise SystemExit(main())
