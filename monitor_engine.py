"""Standalone Codex / Workbuddy / Doubao auto-watch engine with MQTT publication.

Design (v3): the user only supplies a device_id and ticks the platforms to
watch. Codex and Workbuddy are polled and their newest ``max_tasks`` tasks are
tracked; Doubao is read from its debug port (or, failing that, its window) and
reports the one conversation on screen. A task is published whenever it enters
the window or changes state. Older tasks are evicted automatically, so no
per-task locking is required.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable

from codex_reader import CodexReadError, CodexReader
from doubao_reader import DEFAULT_CDP_PORT, DoubaoReader, doubao_pids, launch_debug, port_open

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
# Single source of truth: the diagnostics report and the release script both
# read this, so a shipped build can never claim the wrong version.
APP_VERSION = "2.3.5"
RESERVED_IDS = {"default", "public", "unknown", "none", "replace_me", "replace-me"}
STATUS_TOPIC_PREFIX = "sdgoods/codex/v1/devices/"
SCHEMA = "sdgoods.codex.project-status.v1"
SOURCE = "codex-xiaozhi-bridge"
CONFIG_VERSION = 3
# Display order everywhere: the UI, the log line, the tracked summary.
PLATFORMS = ("codex", "workbuddy", "doubao")
# Platforms that track a rolling window of tasks. Doubao has a single live
# conversation on screen, so a window size would be meaningless there.
WINDOW_PLATFORMS = ("codex", "workbuddy")
PLATFORM_CODES = {"codex": "CODEX", "workbuddy": "WB", "doubao": "DB"}
# One task per channel by default: the device only shows one line, so tracking
# more than the newest task mostly adds churn. Users can raise it to 1-10 in the UI.
DEFAULT_MAX_TASKS = 1
# Written with a leading "~" so the same default resolves on Windows and macOS.
# Older configs may still hold "%USERPROFILE%\..." — expand_path accepts both.
DEFAULT_DATABASE = "~/.workbuddy/workbuddy.db"
STATUS_LABELS = {
    "thinking": "THINKING",
    "working": "WORKING",
    "responding": "RESPONDING",
    "waiting": "WAITING",
    "worked": "COMPLETED",
    "failed": "FAILED",
    "canceled": "CANCELED",
}
FINAL_STATES = {"worked", "failed", "canceled"}
ACTIVE_STATES = {"thinking", "working", "responding", "waiting"}
# Human wording for the log line that confirms the Doubao channel is readable.
DOUBAO_STATE_LABELS = {"idle": "空闲", "thinking": "思考中", "working": "执行中"}
# Minimum gap between two automatic Doubao relaunches. Every attempt closes the
# app the user may be typing in, so a failing relaunch must not turn into a loop.
RELAUNCH_BACKOFF = 180.0
WORKBUDDY_STATUS = {
    "pending": "thinking", "queued": "thinking", "created": "thinking",
    "running": "working", "working": "working", "processing": "working",
    "in_progress": "working", "inprogress": "working", "waiting": "waiting",
    "waiting_user": "waiting", "awaiting_approval": "waiting",
    "completed": "worked", "succeeded": "worked", "success": "worked", "done": "worked",
    "error": "failed", "failed": "failed", "failure": "failed",
    "terminated": "canceled", "cancelled": "canceled", "canceled": "canceled",
}
CODEX_FINAL = {
    "completed": "worked", "succeeded": "worked", "failed": "failed", "error": "failed",
    "interrupted": "canceled", "canceled": "canceled", "cancelled": "canceled",
}
CODEX_ACTIVE = {"active", "inprogress", "in_progress", "running", "started", "processing"}
# Threads listed by thread/list report {"type": "notLoaded"}; that is not a
# decision, so fall through to the item-level state instead of guessing.
CODEX_UNKNOWN = {"notloaded", "loaded", "unknown", "idle", "none"}
CODEX_ITEM_STATES = {
    "commandExecution": "working", "mcpToolCall": "working", "webSearch": "working",
    "fileChange": "working", "agentMessage": "responding", "reasoning": "thinking",
    "userMessage": "thinking",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "version": CONFIG_VERSION,
    "identity": {"device_id": ""},
    "mqtt": {
        "host": "117.72.43.16",
        "port": 1883,
        "tls": False,
        "username": "",
        "password": "",
        "qos": 1,
        "keepalive": 45,
        "reconnect_delay_seconds": 5,
    },
    "watch": {
        "codex": {
            "enabled": True,
            "max_tasks": DEFAULT_MAX_TASKS,
            "interval": 1.5,
            "executable": "codex",
        },
        "workbuddy": {
            "enabled": True,
            "max_tasks": DEFAULT_MAX_TASKS,
            "interval": 2.0,
            "database": DEFAULT_DATABASE,
        },
        # Doubao needs either a debug port or an open window, so it ships off:
        # a fresh install should not start with a channel that cannot read.
        "doubao": {
            "enabled": False,
            "interval": 2.0,
            "port": DEFAULT_CDP_PORT,
            # Empty means "find it": the running process, the installer's own
            # registry records, then every fixed drive are searched in turn.
            # Users with a portable/custom install can pin the path here.
            "executable": "",
            # Doubao restarts itself (update, crash, user reopening it) and comes
            # back WITHOUT the debug port, which silently turns the whole channel
            # into "unreadable". With this on, the watcher relaunches it in debug
            # mode instead of just complaining. Costs a Doubao restart, so it is
            # switchable from the UI.
            "auto_relaunch": True,
        },
    },
}


def validate_device_id(value: object) -> str:
    device_id = str(value or "").strip()
    if not device_id or device_id.lower() in RESERVED_IDS or device_id == "REPLACE_ME":
        raise ValueError("device_id 不能为空，且不能使用 default、public 或 REPLACE_ME")
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise ValueError("device_id 只能包含字母、数字、点、下划线和短横线，长度 3-64")
    return device_id


def status_topic(device_id: str) -> str:
    return f"{STATUS_TOPIC_PREFIX}{validate_device_id(device_id)}/status"


def safe_text(value: object, fallback: str = "") -> str:
    text = str(value or fallback).replace("\r", " ").replace("\n", " ").strip()
    return text[:120] or fallback


def ascii_label(value: object, fallback: str) -> str:
    text = safe_text(value)
    if any(ord(char) >= 127 for char in text):
        return fallback[:80]
    result = "".join(char if 32 <= ord(char) < 127 else "_" for char in text).strip("_")
    return (result[:80] or fallback)[:80]


def make_detail(platform: str, project: str, task_name: str, state: str, active_projects: int, active_tasks: int, *, display_project: str | None = None, display_task_name: str | None = None, **extra: Any) -> dict[str, Any]:
    project_raw = safe_text(project, "UNKNOWN PROJECT")
    project_display = ascii_label(project_raw, display_project or "PROJECT")
    task_raw = safe_text(task_name, project_raw)
    task_display = ascii_label(task_raw, display_task_name or project_display)
    label = STATUS_LABELS.get(state, safe_text(state, "UNKNOWN").upper())
    detail: dict[str, Any] = {
        "platform": safe_text(platform, "UNKNOWN"),
        "project": project_display,
        "project_raw": project_raw,
        "task_name": task_display,
        "task_name_raw": task_raw,
        "status": state,
        "status_label": label,
        "display_message": f"{safe_text(platform, 'UNKNOWN').upper()} | {project_display} | {label}",
        "active_projects": int(active_projects),
        "active_tasks": int(active_tasks),
    }
    detail.update(extra)
    return detail


def normalize_state(value: object) -> str | None:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return normalized or None


def workbuddy_state(value: object) -> str | None:
    return WORKBUDDY_STATUS.get(normalize_state(value) or "")


def codex_state(turn: dict[str, Any]) -> str:
    raw = turn.get("status")
    normalized = normalize_state(raw.get("type") if isinstance(raw, dict) else raw)
    if normalized in CODEX_FINAL:
        return CODEX_FINAL[normalized]
    if normalized in {"waiting", "waiting_on_approval", "awaiting_approval", "paused"}:
        return "waiting"
    if normalized in CODEX_ACTIVE or normalized in CODEX_UNKNOWN or not normalized:
        for item in reversed(turn.get("items") or []):
            if isinstance(item, dict) and item.get("type") in CODEX_ITEM_STATES:
                return CODEX_ITEM_STATES[str(item["type"])]
        return "thinking"
    return "thinking"


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def rank_items(items: Iterable[dict[str, Any]], limit: int, time_key: Callable[[dict[str, Any]], int]) -> list[dict[str, Any]]:
    """Newest-first window of at most ``limit`` items."""
    ordered = sorted(items, key=lambda item: time_key(item), reverse=True)
    return ordered[: max(1, int(limit or 1))]


def workbuddy_recency(row: dict[str, Any]) -> int:
    return max(_as_int(row.get("last_activity_at")), _as_int(row.get("updated_at")))


def codex_recency(thread: dict[str, Any]) -> int:
    return max(_as_int(thread.get("recencyAt")), _as_int(thread.get("updatedAt")))


def evicted_ids(previous: Iterable[str], current: Iterable[str]) -> list[str]:
    """Tracked ids that fell out of the current window."""
    current_set = set(current)
    return [key for key in previous if key not in current_set]


def normalize_config(raw: object) -> dict[str, Any]:
    """Coerce any historical config (including v1 ``channels``) into v2 ``watch``."""
    source = raw if isinstance(raw, dict) else {}
    config: dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))

    identity = source.get("identity")
    if isinstance(identity, dict):
        device_id = str(identity.get("device_id") or "").strip()
        # REPLACE_ME is a placeholder, not a real identity to carry over.
        config["identity"]["device_id"] = "" if device_id == "REPLACE_ME" else device_id

    mqtt = source.get("mqtt")
    if isinstance(mqtt, dict):
        for key in ("host", "port", "tls", "username", "password", "qos", "keepalive", "reconnect_delay_seconds"):
            if mqtt.get(key) is not None:
                config["mqtt"][key] = mqtt[key]

    watch = source.get("watch")
    if isinstance(watch, dict):
        for platform in PLATFORMS:
            section = watch.get(platform)
            if isinstance(section, dict):
                for key, value in section.items():
                    if value is not None:
                        config["watch"][platform][key] = value

    # v1 migration: a channel list becomes the enabled flags.
    channels = source.get("channels")
    if isinstance(channels, list) and channels and not isinstance(watch, dict):
        enabled = {"codex": False, "workbuddy": False}
        for channel in channels:
            if not isinstance(channel, dict) or not channel.get("enabled", True):
                continue
            kind = str(channel.get("type") or "").strip().lower()
            if kind not in enabled:
                continue
            enabled[kind] = True
            if kind == "workbuddy" and channel.get("database"):
                config["watch"]["workbuddy"]["database"] = channel["database"]
            if kind == "codex" and channel.get("executable"):
                config["watch"]["codex"]["executable"] = channel["executable"]
            try:
                if channel.get("interval"):
                    config["watch"][kind]["interval"] = max(0.2, float(channel["interval"]))
            except (TypeError, ValueError):
                pass
        for platform, flag in enabled.items():
            config["watch"][platform]["enabled"] = flag

    for platform in PLATFORMS:
        section = config["watch"][platform]
        # Doubao's default is None only if a hand-edited config dropped the key;
        # keep the shipped default (off) instead of switching it on by accident.
        default_enabled = bool(DEFAULT_CONFIG["watch"][platform]["enabled"])
        section["enabled"] = bool(section.get("enabled", default_enabled))
        if platform in WINDOW_PLATFORMS:
            raw_max = section.get("max_tasks")
            if raw_max is None or str(raw_max).strip() == "":
                value = DEFAULT_MAX_TASKS
            else:
                try:
                    value = int(raw_max)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    value = DEFAULT_MAX_TASKS
            section["max_tasks"] = max(1, min(10, value))
            section.pop("port", None)
        else:
            section.pop("max_tasks", None)
            try:
                port = int(section.get("port") or DEFAULT_CDP_PORT)
            except (TypeError, ValueError):
                port = DEFAULT_CDP_PORT
            section["port"] = port if 1 <= port <= 65535 else DEFAULT_CDP_PORT
            section["executable"] = str(section.get("executable") or "").strip()
        try:
            section["interval"] = max(0.2, float(section.get("interval") or 1.0))
        except (TypeError, ValueError):
            section["interval"] = 1.0
    config["version"] = CONFIG_VERSION
    return config


def enabled_platforms(config: dict[str, Any]) -> list[str]:
    watch = config.get("watch") or {}
    return [platform for platform in PLATFORMS if (watch.get(platform) or {}).get("enabled")]


def expand_path(value: object) -> Path:
    text = os.path.expandvars(str(value or "").strip())
    if text.startswith("%USERPROFILE%"):
        text = text.replace("%USERPROFILE%", str(Path.home()), 1)
    if os.name != "nt":
        # Configs carried over from Windows store backslash separators, and on
        # POSIX a backslash is a legal filename character — the path would
        # silently resolve to a file that cannot exist.
        text = text.replace("\\", "/")
    return Path(text).expanduser().resolve()


def open_workbuddy(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    return connection


# Fields the engine actually uses. Anything missing from an older client is
# simply not selected, so one schema change cannot take the whole channel down.
WORKBUDDY_FIELDS = ("id", "cwd", "title", "status", "created_at", "updated_at", "last_activity_at", "deleted_at")


class WorkbuddySchemaError(RuntimeError):
    """The file opens but is not a Workbuddy session database."""


def _select_sessions(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(sessions)")}
    if not {"id", "status"} <= columns:
        raise WorkbuddySchemaError("sessions 表里没有 id/status 列，这不是 Workbuddy 的会话库")
    picked = [name for name in WORKBUDDY_FIELDS if name in columns]
    statement = f"SELECT {','.join(picked)} FROM sessions"
    if "deleted_at" in columns:
        statement += " WHERE deleted_at IS NULL"
    return [dict(row) for row in connection.execute(statement).fetchall()]


def _snapshot_database(path: Path) -> Path:
    """Copy the database and its WAL sidecars so a locked file can be read."""
    folder = Path(tempfile.mkdtemp(prefix="wb-snapshot-"))
    target = folder / path.name
    shutil.copy2(path, target)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, str(target) + suffix)
    return target


def read_workbuddy_sessions(path: Path) -> list[dict[str, Any]]:
    """Read the session table, tolerating schema drift and an exclusive lock.

    Three things that are perfectly normal on a customer machine used to kill
    this channel outright: an older client whose ``sessions`` table has no
    ``deleted_at`` column, a database held under an exclusive lock, and a
    profile folder where the read-only connection may not create ``-shm``.
    The first is handled by building the SELECT from the real columns; the
    other two by falling back to a copy of the file.
    """
    target = Path(path)
    try:
        connection = open_workbuddy(target)
    except sqlite3.OperationalError:
        if not target.is_file():
            raise
        connection = None
    if connection is not None:
        try:
            return _select_sessions(connection)
        except sqlite3.OperationalError:
            pass  # locked / WAL without write access: try a snapshot instead
        finally:
            connection.close()
    copy = _snapshot_database(target)
    try:
        connection = open_workbuddy(copy)
        try:
            return _select_sessions(connection)
        finally:
            connection.close()
    finally:
        shutil.rmtree(copy.parent, ignore_errors=True)


def _inspect_workbuddy(path: Path) -> dict[str, Any]:
    """Everything the support report needs about one database file."""
    facts: dict[str, Any] = {"path": path, "open": "", "columns": [], "missing": [], "statuses": {}}
    try:
        rows = read_workbuddy_sessions(path)
    except Exception as exc:  # noqa: BLE001 - the reason IS the diagnosis
        facts["open"] = f"失败 —— {exc}"
        return facts
    facts["open"] = "成功"
    facts["rows"] = len(rows)
    for row in rows:
        key = str(row.get("status") or "(空)")
        facts["statuses"][key] = facts["statuses"].get(key, 0) + 1
    try:
        connection = open_workbuddy(path)
        try:
            facts["columns"] = [str(row[1]) for row in connection.execute("PRAGMA table_info(sessions)")]
        finally:
            connection.close()
    except sqlite3.Error:
        pass
    if facts["columns"]:
        facts["missing"] = [name for name in WORKBUDDY_FIELDS if name not in facts["columns"]]
    usable = [(row, workbuddy_state(row.get("status"))) for row in rows]
    usable = [(row, state) for row, state in usable if state]
    facts["usable"] = len(usable)
    facts["newest_stamp"] = max((workbuddy_recency(row) for row, _ in usable), default=0)
    if usable:
        newest = max(usable, key=lambda item: workbuddy_recency(item[0]))[0]
        facts["newest"] = (
            str(newest.get("title") or newest.get("cwd") or newest.get("id") or ""),
            str(newest.get("status") or ""),
            workbuddy_state(newest.get("status")) or "",
        )
    return facts


def _other_workbuddy_files(configured: Path) -> list[Path]:
    """Other places a client may be writing its own workbuddy.db."""
    candidates: list[Path] = []
    roots = [Path.home() / ".workbuddy"]
    for variable in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            roots.append(Path(base) / "WorkBuddy")
            roots.append(Path(base) / "Programs" / "WorkBuddy")
    for root in roots:
        if not root.is_dir():
            continue
        try:
            candidates.extend(item for item in root.glob("*.db") if item.is_file())
        except OSError:
            continue
    resolved = configured.resolve()
    return [item for item in candidates if item.resolve() != resolved]


def diagnose_workbuddy(config: dict[str, Any]) -> list[str]:
    """Plain-text report of every place the Workbuddy channel can go silent."""
    report: list[str] = [f"诊断时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"]
    section = (config.get("watch") or {}).get("workbuddy") or {}
    channels = enabled_platforms(config)
    report.append(f"已勾选渠道：{'、'.join(channels) if channels else '（一个都没勾）'}")
    report.append(f"Workbuddy 渠道：{'已勾选' if section.get('enabled') else '未勾选 —— 不勾选就不会读数据库'}")
    device_id = str((config.get("identity") or {}).get("device_id") or "").strip()
    report.append(f"Device ID：{device_id or '（空 —— 不填无法发布，启动监听会直接报错）'}")
    report.append(f"跟踪任务数：{section.get('max_tasks')}（设备只显示一行，默认只跟踪最新 1 个）")

    path = expand_path(section.get("database"))
    report.append(f"数据库路径：{path}")
    if not path.is_file():
        report.append("  文件不存在 —— 程序打开的不是 Workbuddy 正在写的那个库")
        others = _other_workbuddy_files(path)
        for item in others:
            report.append(f"  但在别处发现：{item}（{item.stat().st_size / 1024:.0f} KB）")
        return report

    size = path.stat().st_size
    report.append(f"  大小：{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"  大小：{size / 1024:.0f} KB")
    for suffix, label in (("-wal", "WAL"), ("-shm", "SHM")):
        side = Path(str(path) + suffix)
        report.append(f"  {label}：{f'{side.stat().st_size / 1024:.0f} KB' if side.is_file() else '无（Workbuddy 没在写，或库不是 WAL 模式）'}")

    facts = _inspect_workbuddy(path)
    report.append(f"  打开：{facts['open']}")
    if facts["open"] != "成功":
        report.append("  → 这一步失败就是通道不通的原因，把这段发给维护者")
        return report
    if facts["columns"]:
        report.append(f"  表结构：sessions 共 {len(facts['columns'])} 列；缺少 {facts['missing'] or '无'}")
    report.append(f"  会话数：{facts['rows']}（已排除已删除）")
    if facts["statuses"]:
        spread = "、".join(f"{key}×{count}" for key, count in sorted(facts["statuses"].items(), key=lambda kv: -kv[1]))
        report.append(f"  状态分布：{spread}")
    unknown = [key for key in facts["statuses"] if not workbuddy_state(key)]
    if unknown:
        report.append(f"  未识别的状态：{'、'.join(unknown)} —— 这些会话会被跳过且不报错")
    if not facts["rows"]:
        report.append("  库里一个会话都没有 —— 这个账户下 Workbuddy 还没跑过任务，或者这不是它正在写的库")
        for item in _other_workbuddy_files(path):
            report.append(f"  但别处还有：{item}（{item.stat().st_size / 1024:.0f} KB）")
    elif not facts["usable"]:
        report.append("  没有任何可发布的任务（状态全都不认识）")
    else:
        title, raw, mapped = facts["newest"]
        report.append(f"  可发布任务：{facts['usable']} 个；最新一个「{title[:30]}」{raw} → {mapped.upper()}")
    newest_stamp = int(facts.get("newest_stamp") or 0)
    if newest_stamp > 0:
        seconds = newest_stamp / 1000 if newest_stamp > 10**11 else newest_stamp
        age = max(0, int(time.time() - seconds))
        if age >= 86400:
            span = f"{age // 86400} 天前"
        elif age >= 3600:
            span = f"{age // 3600} 小时前"
        else:
            span = f"{age // 60} 分钟前"
        report.append(f"  最新活动：{time.strftime('%Y-%m-%d %H:%M', time.localtime(seconds))}（{span}）")
        if age > 86400:
            report.append("  → 这个库一天以上没动过：位置对，但它不是 Workbuddy 正在写的那个库")
    return report


def _basename(raw: str) -> str:
    """Last path segment, accepting Windows separators on any host.

    A session created on Windows keeps a backslash path even when the database
    is read on macOS, and POSIX treats "\\" as an ordinary filename character —
    Path(raw).name would then return the whole string. Normalising only when
    the string has backslashes and no forward slashes keeps real POSIX
    filenames that legally contain a backslash intact.
    """
    if not raw:
        return ""
    text = raw
    if "\\" in text and "/" not in text:
        text = text.replace("\\", "/")
    return Path(text).name


def project_name(cwd: object, title: object = None) -> str:
    raw = str(cwd or "").strip().rstrip("\\/")
    if _basename(raw):
        return _basename(raw)
    return safe_text(title, "workbuddy")


def active_counts(states: Iterable[tuple[str, str, str]]) -> tuple[int, int]:
    active = [state for state in states if state[2] in ACTIVE_STATES]
    return len({item[1] for item in active}), len(active)


def doubao_events(
    previous: dict[str, str] | None,
    snap: dict[str, Any] | None,
) -> tuple[dict[str, str] | None, list[tuple[str, dict[str, str]]]]:
    """State machine for the single Doubao conversation on screen.

    Returns ``(new_previous, events)`` where each event is ``(state, info)``.
    The first successful read is always published, idle included: without it the
    device keeps showing whatever status Doubao had hours ago, which reads
    exactly like a channel that never works. Every later poll that finds the
    same state publishes nothing, so the device stays quiet.
    """
    if snap is None:
        # Unreadable counts as "not working any more" -- the alternative is a
        # device stuck on WORKING until the next task.
        return (None, [("worked", previous)] if previous else [])
    state = str(snap.get("state") or "idle")
    info = {
        "session": str(snap.get("session") or "main"),
        "title": str(snap.get("title") or "豆包"),
        "source": str(snap.get("source") or ""),
    }
    same = bool(previous) and previous.get("session") == info["session"]
    if state in ACTIVE_STATES:
        current = dict(info, state=state)
        if same and previous.get("state") == state:
            return previous, []
        return current, [(state, info)]
    # Idle: report it once per conversation so the device shows "nothing running"
    # with a fresh timestamp, then stay silent until the next task starts.
    idle = dict(info, state="idle")
    if same and previous.get("state") not in ACTIVE_STATES:
        return previous, []
    return idle, [("worked", info)]


class MQTTOutput:
    """Non-blocking publisher with a replaceable Broker configuration."""

    def __init__(self, config: dict[str, Any], device_id: str, logger: logging.Logger, callback: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.device_id = validate_device_id(device_id)
        self.config = dict(config)
        self.log = logger
        self.topic = status_topic(self.device_id)
        self.callback = callback
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: Any = None
        self._connected = False
        self._last_error = ""

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str:
        return self._last_error

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, name="monitor-mqtt", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        deadline = time.monotonic() + 3
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.05)
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=4)
        self._disconnect()
        self._thread = None

    def publish(self, payload: dict[str, Any]) -> bool:
        try:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._queue.put_nowait(data)
            return True
        except queue.Full:
            self.log.warning("MQTT 发布队列已满")
            return False

    def _run(self) -> None:
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self._last_error = "未安装 paho-mqtt，请运行 install.bat"
            self.log.error(self._last_error)
            return
        client_id = f"codex-status-monitor-{self.device_id}-{uuid.uuid4().hex[:8]}"
        try:
            client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)
        except TypeError:
            client = mqtt.Client(client_id=client_id)
        username = str(self.config.get("username") or "")
        if username:
            client.username_pw_set(username, str(self.config.get("password") or ""))
        if bool(self.config.get("tls")):
            client.tls_set()
        self._client = client
        delay = max(1.0, float(self.config.get("reconnect_delay_seconds") or 5))
        while not self._stop.is_set():
            if not self._connected:
                try:
                    client.connect(str(self.config.get("host") or "117.72.43.16"), int(self.config.get("port") or 1883), max(10, int(self.config.get("keepalive") or 45)))
                    self._connected = True
                    self._last_error = ""
                    self.log.info("MQTT 已连接 %s:%s，主题=%s", self.config.get("host"), self.config.get("port"), self.topic)
                except Exception as exc:
                    self._last_error = str(exc)
                    self._stop.wait(delay)
                    continue
            try:
                if client.loop(timeout=0.2) != mqtt.MQTT_ERR_SUCCESS:
                    self._connected = False
                    continue
                while True:
                    try:
                        data = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    info = client.publish(self.topic, data, qos=max(0, min(int(self.config.get("qos") or 1), 2)))
                    if getattr(info, "rc", 0) != 0:
                        self._connected = False
                        self._queue.put(data)
                        break
                    if self.callback:
                        try:
                            self.callback(json.loads(data.decode("utf-8")))
                        except Exception:
                            pass
            except Exception as exc:
                self._last_error = str(exc)
                self._connected = False
                try:
                    client.disconnect()
                except Exception:
                    pass
                self._stop.wait(delay)

    def _disconnect(self) -> None:
        client, self._client = self._client, None
        self._connected = False
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass


class MonitorManager:
    """Auto-discovers the newest tasks per platform and publishes their state."""

    def __init__(self, config: dict[str, Any], on_log: Callable[[str], None] | None = None, on_observation: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.config = normalize_config(config)
        self.on_log = on_log or (lambda message: None)
        self.on_observation = on_observation or (lambda item: None)
        self.log = logging.getLogger("codex-status-monitor")
        self.log.setLevel(logging.INFO)
        if not self.log.handlers:
            self.log.addHandler(logging.NullHandler())
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._readers: list[CodexReader] = []
        self._states: dict[str, tuple[str, str, str]] = {}
        self._tracked: dict[str, dict[str, dict[str, str]]] = {}
        self._lock = threading.Lock()
        # Last read of the Doubao channel, so the UI can tell "listening and
        # idle" apart from "cannot read it at all" — with only edge publishing
        # an idle Doubao produces no output whatsoever.
        self._doubao_status: dict[str, Any] = {}
        # Statuses the mapping does not know about, and whether the empty-database
        # warning was already shown, so a silent database is explained once.
        self._wb_unknown: set[str] = set()
        self._wb_empty_warned = False
        self.publisher: MQTTOutput | None = None

    @property
    def running(self) -> bool:
        return any(thread.is_alive() for thread in self._threads)

    def start(self) -> None:
        if self.running:
            return
        device_id = validate_device_id((self.config.get("identity") or {}).get("device_id"))
        platforms = enabled_platforms(self.config)
        if not platforms:
            raise ValueError("请至少勾选一个监听渠道（Codex、Workbuddy 或豆包）")
        self._stop.clear()
        self.publisher = MQTTOutput(self.config.get("mqtt") or {}, device_id, self.log, lambda payload: self._emit("outgoing", "mqtt", payload))
        self.publisher.start()
        workers = {"codex": self._watch_codex, "workbuddy": self._watch_workbuddy, "doubao": self._watch_doubao}
        for platform in platforms:
            worker = threading.Thread(target=workers[platform], name=f"watch-{platform}", daemon=True)
            self._threads.append(worker)
            worker.start()
        detail = "、".join(
            f"{platform}(最近 {self.config['watch'][platform]['max_tasks']} 个)"
            if platform in WINDOW_PLATFORMS else f"{platform}"
            for platform in platforms
        )
        self._emit_log(f"已启动监听：{detail}；主题 {self.publisher.topic}")

    def stop(self) -> None:
        self._stop.set()
        for reader in list(self._readers):
            reader.close()
        for thread in self._threads:
            thread.join(timeout=2)
        self._threads.clear()
        self._readers.clear()
        if self.publisher:
            self.publisher.stop()
            self.publisher = None
        with self._lock:
            self._states.clear()
            self._tracked.clear()
        self._emit_log("监听已停止")

    def tracked_summary(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._tracked))

    def doubao_status(self) -> dict[str, Any]:
        """What the last Doubao poll saw: state, title, source or error."""
        with self._lock:
            return dict(self._doubao_status)

    def _note_doubao(self, snap: dict[str, Any] | None, error: str = "") -> None:
        with self._lock:
            self._doubao_status = {
                "ok": snap is not None,
                "state": (snap or {}).get("state", ""),
                "title": (snap or {}).get("title", ""),
                "source": (snap or {}).get("source", ""),
                "error": error,
                "at": time.time(),
            }

    # ---------------- discovery preview ----------------

    def preview(self, platform: str) -> list[dict[str, Any]]:
        """Read-only look at what would be tracked right now."""
        section = (self.config.get("watch") or {}).get(platform) or {}
        if platform == "doubao":
            snap = DoubaoReader(int(section.get("port") or DEFAULT_CDP_PORT), self.log).snapshot()
            if not snap:
                raise RuntimeError(
                    "读不到豆包：请用 --remote-debugging-port 启动豆包，或让豆包窗口保持打开"
                )
            return [{
                "task_id": snap.get("session"),
                "title": snap.get("title"),
                "project": snap.get("title") or "豆包",
                "status": snap.get("state"),
                "state": snap.get("state"),
                "source": snap.get("source"),
            }]
        limit = int(section.get("max_tasks") or DEFAULT_MAX_TASKS)
        if platform == "workbuddy":
            rows = read_workbuddy_sessions(expand_path(section.get("database")))
            window = rank_items(rows, limit, workbuddy_recency)
            return [
                {
                    "task_id": row.get("id"),
                    "title": row.get("title"),
                    "project": project_name(row.get("cwd"), row.get("title")),
                    "status": row.get("status"),
                    "state": workbuddy_state(row.get("status")),
                    "updated_at": workbuddy_recency(row),
                }
                for row in window
            ]
        reader = CodexReader(str(section.get("executable") or "codex"), self.log)
        try:
            threads = reader.list_threads(limit=max(10, limit * 4))
        finally:
            reader.close()
        window = rank_items(threads, limit, codex_recency)
        return [
            {
                "task_id": thread.get("thread_id"),
                "title": thread.get("name"),
                "project": thread.get("project"),
                "status": thread.get("status"),
                "state": "unknown",
                "updated_at": codex_recency(thread),
            }
            for thread in window
        ]

    # ---------------- workers ----------------

    def _watch_codex(self) -> None:
        section = self.config["watch"]["codex"]
        limit = int(section.get("max_tasks") or DEFAULT_MAX_TASKS)
        delay = max(0.2, float(section.get("interval") or 1.5))
        reader = CodexReader(str(section.get("executable") or "codex"), self.log)
        self._readers.append(reader)
        signatures: dict[str, tuple[str, str, str]] = {}
        announced = False
        while not self._stop.is_set():
            try:
                threads = reader.list_threads(limit=max(10, limit * 4))
                window = rank_items(threads, limit, codex_recency)
                keep = [str(thread.get("thread_id") or "") for thread in window]
                dropped = evicted_ids(list(signatures), keep)
                for thread_id in dropped:
                    signatures.pop(thread_id, None)
                    self._forget("Codex", thread_id)
                for thread in window:
                    thread_id = str(thread.get("thread_id") or "")
                    if not thread_id:
                        continue
                    try:
                        turn = reader.latest_turn(thread_id)
                    except LookupError:
                        continue
                    state = codex_state(turn)
                    signature = (str(turn.get("id") or ""), state, str(turn.get("status")))
                    if signatures.get(thread_id) == signature:
                        continue
                    project = str(thread.get("project") or "") or thread_id
                    title = str(thread.get("name") or project)
                    self._emit("incoming", "codex", {
                        "platform": "Codex", "thread_id": thread_id, "turn_id": turn.get("id"),
                        "status": turn.get("status"), "project": project, "title": title,
                    })
                    self._publish("Codex", thread_id, project, title, state, {"thread_id": thread_id, "turn_id": turn.get("id")})
                    signatures[thread_id] = signature
                if dropped:
                    self._emit_log(f"Codex 已顶掉较早任务：{', '.join(item[:8] for item in dropped)}")
                if not announced and window:
                    announced = True
                    self._emit_log(f"Codex 正在跟踪最新 {len(window)} 个任务")
            except CodexReadError as exc:
                self._emit_log(f"Codex 读取失败，稍后重试：{exc}")
                reader.close()
                self._stop.wait(delay)
            except Exception as exc:  # noqa: BLE001
                self._emit_log(f"Codex 通道重试：{exc}")
                reader.close()
                self._stop.wait(delay)
            self._stop.wait(delay)
        reader.close()

    def _watch_workbuddy(self) -> None:
        section = self.config["watch"]["workbuddy"]
        database = expand_path(section.get("database"))
        limit = int(section.get("max_tasks") or DEFAULT_MAX_TASKS)
        delay = max(0.2, float(section.get("interval") or 2.0))
        signatures: dict[str, tuple[str, int]] = {}
        announced = False
        while not self._stop.is_set():
            try:
                dropped, _ = self._workbuddy_pass(database, limit, signatures)
                if dropped:
                    self._emit_log(f"Workbuddy 已顶掉较早任务：{', '.join(item[:8] for item in dropped)}")
                if not announced and signatures:
                    announced = True
                    self._emit_log(f"Workbuddy 正在跟踪最新 {len(signatures)} 个会话")
            except Exception as exc:  # noqa: BLE001
                self._emit_log(f"Workbuddy 通道重试：{exc}")
            self._stop.wait(delay)

    def _workbuddy_pass(self, database: Path, limit: int, signatures: dict[str, tuple[str, int]]) -> tuple[list[str], int]:
        """One scan of the Workbuddy database. Returns (evicted ids, publish count).

        The window is ranked *after* dropping rows whose status is unknown: with
        ``max_tasks=1`` a single unrecognised status used to take the only slot
        and leave the channel publishing nothing at all, silently.
        """
        rows = read_workbuddy_sessions(database)
        usable: list[tuple[dict[str, Any], str]] = []
        unknown: dict[str, int] = {}
        for row in rows:
            state = workbuddy_state(row.get("status"))
            if state:
                usable.append((row, state))
            else:
                key = str(row.get("status") or "(空)")
                unknown[key] = unknown.get(key, 0) + 1
        for value in sorted(unknown):
            if value in self._wb_unknown:
                continue
            self._wb_unknown.add(value)
            self._emit_log(
                f"Workbuddy 忽略状态「{value}」（{unknown[value]} 个会话）：程序里没有这个状态，"
                "既不发布也不报错。如果这正是任务进行中的状态，请把这行反馈给维护者"
            )
        if not usable:
            if not self._wb_empty_warned:
                self._wb_empty_warned = True
                if rows:
                    self._emit_log(
                        f"Workbuddy：数据库里有 {len(rows)} 个会话，但状态都不在识别范围内，暂时没有可发布的任务"
                    )
                else:
                    self._emit_log(
                        "Workbuddy：数据库里没有任何会话。要么这个账户还没跑过任务，"
                        "要么程序打开的不是 Workbuddy 正在写的那个 workbuddy.db"
                    )
            return [], 0
        self._wb_empty_warned = False

        def priority(item: tuple[dict[str, Any], str]) -> tuple[int, int, int]:
            row, state = item
            # A running task must win the single slot even when an idle chat was
            # touched more recently; playground chats only break ties.
            return (
                0 if state in ACTIVE_STATES else 1,
                1 if _as_int(row.get("is_playground")) else 0,
                -workbuddy_recency(row),
            )

        window = sorted(usable, key=priority)[: max(1, int(limit or 1))]
        keep = [str(row.get("id") or "") for row, _ in window]
        dropped = evicted_ids(list(signatures), keep)
        for task_id in dropped:
            signatures.pop(task_id, None)
            self._forget("Workbuddy", task_id)
        published = 0
        for row, state in window:
            task_id = str(row.get("id") or "").strip()
            if not task_id:
                continue
            signature = (str(row.get("status") or ""), _as_int(row.get("updated_at")))
            if signatures.get(task_id) == signature:
                continue
            project = project_name(row.get("cwd"), row.get("title"))
            title = str(row.get("title") or "") or project
            self._emit("incoming", "workbuddy", {
                "platform": "Workbuddy", "task_id": task_id, "status": row.get("status"),
                "project": project, "task_name": title,
            })
            self._publish("Workbuddy", task_id, project, title, state, {
                "workbuddy_session_id": task_id,
                "workbuddy_status": str(row.get("status") or ""),
            })
            signatures[task_id] = signature
            published += 1
        return dropped, published

    def _watch_doubao(self) -> None:
        """Doubao shows one conversation at a time, so there is no window here.

        The first successful read is published (idle included) and every entry
        into an active state after that; a poll that finds the same state stays
        quiet so the device does not flap.

        Doubao is single-instance and only accepts the debug flag at launch, so
        any restart of its own (update, crash, the user reopening it) drops the
        port and leaves the channel blind. When that is detected the watcher
        relaunches it in debug mode itself instead of reporting "unreadable"
        forever.
        """
        section = self.config["watch"]["doubao"]
        port = int(section.get("port") or DEFAULT_CDP_PORT)
        delay = max(0.5, float(section.get("interval") or 2.0))
        auto_relaunch = bool(section.get("auto_relaunch", True))
        exe_hint = section.get("executable") or ""
        reader = DoubaoReader(port, self.log)
        current: dict[str, str] | None = None
        announced = False
        warned = False
        confirmed = False
        relaunch_after = 0.0
        relaunch_failures = 0
        gave_up = False
        while not self._stop.is_set():
            try:
                snap = reader.snapshot()
            except Exception as exc:  # noqa: BLE001
                snap = None
                reader.last_error = str(exc)
            self._note_doubao(snap, "" if snap else (reader.last_error or "读不到豆包"))
            if snap and not confirmed:
                # One positive line on the first successful read: without it an
                # idle Doubao looks exactly like a broken channel, because idle
                # publishes only once.
                confirmed = True
                warned = False
                source = "调试端口" if snap.get("source") == "cdp" else "窗口读取"
                self._emit_log(f"豆包已读到（{source}），当前 {DOUBAO_STATE_LABELS.get(snap.get('state'), snap.get('state'))}")

            # A readable window is NOT a working channel: UIA only sees control
            # names, and the 工作 transcript is drawn inside a WebView, so the
            # fallback reports "idle" for a task that is actually running. The
            # debug port is the only honest source, so keep pushing for it even
            # when the window read "succeeds".
            if auto_relaunch and time.time() >= relaunch_after and relaunch_failures < 3:
                if not port_open(port, timeout=0.3) and doubao_pids():
                    relaunch_after = time.time() + RELAUNCH_BACKOFF
                    self._emit_log(
                        f"豆包在运行但没开调试端口 {port}（窗口读取只能看出空闲，读不到执行中），"
                        "正在以调试模式重启它（界面里可关闭「没端口时自动重启」）…"
                    )
                    try:
                        message = launch_debug(port, exe_hint, allow_restart=True, wait=30)
                        self._emit_log(message)
                        reader = DoubaoReader(port, self.log)
                        if self._stop.is_set():
                            break
                        snap = reader.snapshot()
                        self._note_doubao(snap, "" if snap else (reader.last_error or "读不到豆包"))
                        if snap and not confirmed:
                            confirmed = True
                            source = "调试端口" if snap.get("source") == "cdp" else "窗口读取"
                            self._emit_log(
                                f"豆包已读到（{source}），当前 "
                                f"{DOUBAO_STATE_LABELS.get(snap.get('state'), snap.get('state'))}"
                            )
                        if port_open(port, timeout=0.5):
                            relaunch_failures = 0
                        else:
                            relaunch_failures += 1
                    except Exception as exc:  # noqa: BLE001 - keep the loop alive
                        relaunch_failures += 1
                        self._emit_log(f"自动重启豆包失败（{relaunch_failures}/3）：{exc}")
            elif relaunch_failures >= 3 and not gave_up:
                gave_up = True
                self._emit_log(
                    "已经连续 3 次没能把豆包切到调试端口，先不再自动重启。"
                    "请手动点「用调试端口启动豆包」，或确认豆包允许带参数启动。"
                )

            current, events = doubao_events(current, snap)
            for state, info in events:
                extra = {
                    "doubao_session": info["session"],
                    "doubao_title": info["title"],
                    "read_via": info.get("source", ""),
                }
                if state != "worked":
                    self._emit("incoming", "doubao", {
                        "platform": "Doubao", "session": info["session"],
                        "title": info["title"], "state": state, "source": info.get("source", ""),
                    })
                self._publish("Doubao", info["session"], info["title"], info["title"], state, extra)
                if state != "worked" and not announced:
                    announced = True
                    source = "调试端口" if info.get("source") == "cdp" else "窗口读取"
                    self._emit_log(f"豆包已在跟踪（{source}）")
            if snap is None and not warned:
                warned = True
                # The reader already explains which of the three cases it hit
                # (not running / running without the port / page unreadable);
                # appending generic advice on top of it only muddles that.
                self._emit_log(f"豆包暂不可读：{reader.last_error or '未知原因'}")
            elif snap is not None:
                warned = False
            self._stop.wait(delay)

    # ---------------- publishing ----------------

    def _forget(self, platform: str, task_id: str) -> None:
        with self._lock:
            self._states.pop(f"{platform.lower()}:{task_id}", None)
            tracked = self._tracked.get(platform.lower()) or {}
            tracked.pop(task_id, None)

    def _publish(self, platform: str, task_id: str, project: str, task_name: str, state: str, extra: dict[str, Any]) -> None:
        if not self.publisher:
            return
        key = f"{platform.lower()}:{task_id}"
        with self._lock:
            self._states[key] = (platform, project, state)
            active_projects, active_tasks = active_counts(list(self._states.values()))
            tracked = self._tracked.setdefault(platform.lower(), {})
            tracked[task_id] = {"project": project, "task_name": task_name, "state": state}
        fallback = f"{PLATFORM_CODES.get(platform.lower(), 'TASK')}-{task_id[:8].upper()}"
        detail = make_detail(platform, project, task_name, state, active_projects, active_tasks, display_project=fallback, display_task_name=fallback, **extra)
        payload = {
            "schema": SCHEMA,
            "event": "project_status",
            "device_id": self.publisher.device_id,
            "task_id": task_id,
            "message": detail["display_message"],
            "beep": False,
            "ts": time.time(),
            "source": SOURCE,
            "detail": detail,
        }
        self.publisher.publish(payload)

    def _emit(self, direction: str, channel_id: object, payload: dict[str, Any]) -> None:
        try:
            self.on_observation({"direction": direction, "channel_id": str(channel_id), "payload": payload, "ts": time.time()})
        except Exception:
            pass

    def _emit_log(self, message: str) -> None:
        self.on_log(message)
        self.log.info(message)
