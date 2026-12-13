from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from monitor_engine import (
    MonitorManager,
    codex_recency,
    codex_state,
    diagnose_workbuddy,
    doubao_events,
    enabled_platforms,
    evicted_ids,
    make_detail,
    normalize_config,
    project_name,
    rank_items,
    read_workbuddy_sessions,
    status_topic,
    validate_device_id,
    workbuddy_recency,
    workbuddy_state,
)
from doubao_reader import (
    WebSocketError,
    _advanced,
    _exe_from,
    cdp_targets,
    chat_targets,
    classify_probe,
    classify_text,
    conversation_title,
    debug_port_ready,
    doubao_exe_path,
    pick_chat_target,
    session_key,
)
import doubao_reader


class RecordingPublisher:
    device_id = "sdg-test-01"
    connected = True
    last_error = ""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def publish(self, payload: dict) -> bool:
        self.payloads.append(payload)
        return True


def make_workbuddy_db(folder: str, rows: list[tuple[str, str, int]]) -> Path:
    database = Path(folder) / "workbuddy.db"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, status TEXT, "
        "created_at INTEGER, updated_at INTEGER, last_activity_at INTEGER, deleted_at INTEGER)"
    )
    for task_id, status, stamp in rows:
        connection.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)",
            (task_id, r"C:\work\demo", f"Task {task_id}", status, stamp, stamp, stamp, None),
        )
    connection.commit()
    connection.close()
    return database


class MonitorEngineTests(unittest.TestCase):
    def _manager(self) -> MonitorManager:
        manager = MonitorManager({"identity": {"device_id": "sdg-test-01"}})
        manager.publisher = RecordingPublisher()  # skip any real broker
        return manager

    # ---- identity / display contract ----

    def test_identity_and_display_contract(self) -> None:
        self.assertEqual(status_topic("sdg-test-01"), "sdgoods/codex/v1/devices/sdg-test-01/status")
        with self.assertRaises(ValueError):
            validate_device_id("default")
        with self.assertRaises(ValueError):
            validate_device_id("REPLACE_ME")
        detail = make_detail("Workbuddy", "项目A", "整理任务", "worked", 0, 0, display_project="WB-REAL123")
        self.assertEqual(detail["display_message"], "WORKBUDDY | WB-REAL123 | COMPLETED")
        self.assertEqual(detail["project_raw"], "项目A")
        self.assertEqual(detail["task_name_raw"], "整理任务")

    def test_state_mapping(self) -> None:
        self.assertEqual(workbuddy_state("running"), "working")
        self.assertEqual(workbuddy_state("completed"), "worked")
        self.assertIsNone(workbuddy_state("archived"))
        self.assertEqual(codex_state({"status": "completed"}), "worked")
        self.assertEqual(codex_state({"status": "interrupted"}), "canceled")
        self.assertEqual(codex_state({"status": {"type": "notLoaded"}, "items": [{"type": "commandExecution"}]}), "working")
        self.assertEqual(codex_state({"status": "active", "items": [{"type": "commandExecution"}]}), "working")

    # ---- config ----

    def test_v1_channels_config_is_migrated(self) -> None:
        legacy = {
            "identity": {"device_id": "sdg-abc-01"},
            "mqtt": {"host": "10.0.0.9", "port": 8883},
            "channels": [
                {"id": "codex-main", "type": "codex", "enabled": True, "interval": 2.0},
                {"id": "workbuddy-main", "type": "workbuddy", "enabled": False, "database": "D:/wb.db"},
            ],
        }
        config = normalize_config(legacy)
        self.assertEqual(config["identity"]["device_id"], "sdg-abc-01")
        self.assertEqual(config["mqtt"]["host"], "10.0.0.9")
        self.assertTrue(config["watch"]["codex"]["enabled"])
        self.assertFalse(config["watch"]["workbuddy"]["enabled"])
        self.assertEqual(config["watch"]["codex"]["interval"], 2.0)
        self.assertEqual(enabled_platforms(config), ["codex"])

    def test_placeholder_device_id_is_dropped(self) -> None:
        self.assertEqual(normalize_config({"identity": {"device_id": "REPLACE_ME"}})["identity"]["device_id"], "")
        self.assertEqual(normalize_config(None)["watch"]["codex"]["max_tasks"], 1)
        self.assertEqual(normalize_config(None)["watch"]["workbuddy"]["max_tasks"], 1)

    def test_max_tasks_is_clamped(self) -> None:
        config = normalize_config({"watch": {"codex": {"max_tasks": 99}, "workbuddy": {"max_tasks": 0}}})
        self.assertEqual(config["watch"]["codex"]["max_tasks"], 10)
        self.assertEqual(config["watch"]["workbuddy"]["max_tasks"], 1)

    # ---- rolling window ----

    def test_window_keeps_newest_and_evicts_oldest(self) -> None:
        rows = [
            {"id": "old", "updated_at": 100},
            {"id": "mid", "updated_at": 200},
            {"id": "new", "updated_at": 300},
            {"id": "newest", "updated_at": 400},
        ]
        window = rank_items(rows, 3, workbuddy_recency)
        self.assertEqual([row["id"] for row in window], ["newest", "new", "mid"])
        self.assertEqual(evicted_ids(["old", "mid", "new"], ["newest", "new", "mid"]), ["old"])
        self.assertEqual(evicted_ids(["mid", "new"], ["newest", "new", "mid"]), [])

    def test_codex_window_prefers_recency_at(self) -> None:
        threads = [
            {"thread_id": "a", "recencyAt": 10, "updatedAt": 999},
            {"thread_id": "b", "recencyAt": 500, "updatedAt": 1},
        ]
        self.assertEqual(codex_recency(threads[0]), 999)
        self.assertEqual([t["thread_id"] for t in rank_items(threads, 1, codex_recency)], ["a"])

    # ---- regression: Workbuddy used to publish nothing for finished tasks ----

    def test_first_scan_publishes_finished_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [
                ("s1", "completed", 1000),
                ("s2", "completed", 2000),
                ("s3", "error", 3000),
                ("s4", "working", 4000),
                ("s5", "terminated", 5000),
            ])
            manager = self._manager()
            signatures: dict[str, tuple[str, int]] = {}
            dropped, published = manager._workbuddy_pass(database, 3, signatures)
            self.assertEqual(dropped, [])
            self.assertEqual(published, 3)
            ids = [payload["task_id"] for payload in manager.publisher.payloads]
            # s4 is the only session still running, so it takes the first slot
            # even though s5 was touched more recently.
            self.assertEqual(ids, ["s4", "s5", "s3"])
            completed = {payload["task_id"]: payload["detail"]["status"] for payload in manager.publisher.payloads}
            self.assertEqual(completed["s3"], "failed")
            self.assertEqual(completed["s5"], "canceled")

            # A second identical scan must not spam the broker.
            _, published_again = manager._workbuddy_pass(database, 3, signatures)
            self.assertEqual(published_again, 0)

    def test_new_task_enters_window_and_evicts_oldest(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [
                ("s1", "completed", 1000),
                ("s2", "completed", 2000),
                ("s3", "completed", 3000),
            ])
            manager = self._manager()
            signatures: dict[str, tuple[str, int]] = {}
            manager._workbuddy_pass(database, 3, signatures)

            connection = sqlite3.connect(database)
            connection.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)",
                ("s4", r"C:\work\demo", "Task s4", "working", 9000, 9000, 9000, None),
            )
            connection.commit()
            connection.close()

            dropped, published = manager._workbuddy_pass(database, 3, signatures)
            self.assertEqual(dropped, ["s1"])
            self.assertEqual(published, 1)
            self.assertNotIn("workbuddy:s1", manager._states)
            self.assertIn("workbuddy:s4", manager._states)

    def test_workbuddy_reader_is_read_only_and_uses_real_ids(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [("real-session", "running", 2)])
            rows = read_workbuddy_sessions(database)
            self.assertEqual(rows[0]["id"], "real-session")
            self.assertEqual(project_name(rows[0]["cwd"], rows[0]["title"]), "demo")

    def test_unknown_status_does_not_steal_the_only_slot(self) -> None:
        """Newest session with an unmapped status used to hide the running one."""
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [
                ("real", "working", 100),
                ("odd", "archived", 900),
            ])
            manager = self._manager()
            _, published = manager._workbuddy_pass(database, 1, {})
            self.assertEqual(published, 1)
            self.assertEqual([item["task_id"] for item in manager.publisher.payloads], ["real"])

    def test_older_schema_without_deleted_at_still_reads(self) -> None:
        """A client whose sessions table lacks deleted_at must not kill the channel."""
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "workbuddy.db"
            connection = sqlite3.connect(database)
            connection.execute(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, status TEXT, "
                "created_at INTEGER, updated_at INTEGER, last_activity_at INTEGER)"
            )
            connection.execute(
                "INSERT INTO sessions VALUES ('old','C:\\w','老库任务','working',1,2,3)"
            )
            connection.commit()
            connection.close()
            rows = read_workbuddy_sessions(database)
            self.assertEqual([row["id"] for row in rows], ["old"])
            self.assertEqual(rows[0]["status"], "working")

    def test_locked_database_falls_back_to_snapshot(self) -> None:
        """Workbuddy holding an exclusive lock must not leave the channel blind."""
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [("busy", "working", 5)])
            holder = sqlite3.connect(database)
            holder.execute("PRAGMA locking_mode=EXCLUSIVE")
            holder.execute("BEGIN EXCLUSIVE")
            try:
                rows = read_workbuddy_sessions(database)
            finally:
                holder.rollback()
                holder.close()
            self.assertEqual([row["id"] for row in rows], ["busy"])

    def test_unknown_status_is_reported_once(self) -> None:
        """A status the mapping does not know must say so instead of vanishing."""
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [("odd", "paused_by_user", 7)])
            logs: list[str] = []
            manager = MonitorManager({"identity": {"device_id": "sdg-test-01"}}, on_log=logs.append)
            manager.publisher = RecordingPublisher()
            manager._workbuddy_pass(database, 1, {})
            manager._workbuddy_pass(database, 1, {})
            hits = [line for line in logs if "paused_by_user" in line]
            self.assertEqual(len(hits), 1)

    def test_diagnose_reports_path_schema_and_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            database = make_workbuddy_db(folder, [("s1", "working", 9)])
            config = normalize_config({"identity": {"device_id": "sdg-test-01"}})
            config["watch"]["workbuddy"]["database"] = str(database)
            report = "\n".join(diagnose_workbuddy(config))
            self.assertIn(str(database), report)
            self.assertIn("working", report)
            self.assertIn("可发布任务", report)

    def test_diagnose_explains_a_missing_database(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = normalize_config({"identity": {"device_id": "sdg-test-01"}})
            config["watch"]["workbuddy"]["database"] = str(Path(folder) / "nope.db")
            report = "\n".join(diagnose_workbuddy(config))
            self.assertIn("文件不存在", report)

    # ---- Doubao channel ----

    def test_doubao_state_words(self) -> None:
        self.assertEqual(classify_text("ButtonControl\t停止生成"), "working")
        self.assertEqual(classify_text("正在生成中"), "working")
        self.assertEqual(classify_text("深度思考中"), "thinking")
        self.assertEqual(classify_text("正在阅读 3 篇资料"), "thinking")
        self.assertEqual(classify_text("历史对话\n最近对话"), "idle")
        self.assertEqual(classify_text(""), "idle")

    def test_doubao_identity_is_ascii_only(self) -> None:
        self.assertEqual(conversation_title("季度报告整理 - 豆包"), "季度报告整理")
        self.assertEqual(conversation_title("Weekly report - Doubao"), "Weekly report")
        self.assertEqual(conversation_title("豆包"), "豆包")
        # A Chinese title cannot ride in the single-line ASCII message, so the
        # id becomes a stable hash while the readable text stays in detail.*_raw.
        hashed = session_key("", "季度报告整理 - 豆包")
        self.assertTrue(hashed.isascii())
        self.assertEqual(hashed, session_key("", "季度报告整理 - 豆包"))
        self.assertEqual(session_key("https://www.doubao.com/chat/7412?x=1", "忽略"), "7412")
        self.assertEqual(session_key("", ""), "main")

    def test_doubao_target_prefers_the_chat_page(self) -> None:
        targets = [
            {"type": "page", "url": "https://www.doubao.com/", "webSocketDebuggerUrl": "ws://a"},
            {"type": "page", "url": "https://www.doubao.com/chat/9", "webSocketDebuggerUrl": "ws://b"},
            {"type": "service_worker", "url": "https://www.doubao.com/sw.js", "webSocketDebuggerUrl": "ws://c"},
        ]
        self.assertEqual(pick_chat_target(targets)["webSocketDebuggerUrl"], "ws://b")
        self.assertIsNone(pick_chat_target([{"type": "page", "url": "x"}]))

    def test_doubao_target_accepts_the_desktop_app_scheme(self) -> None:
        """The shipped client serves its chat on doubao://, never on https.

        Reading only http(s) targets — the rule that used to keep the
        background page out — matched nothing in the real client and left the
        CDP channel permanently empty.
        """
        targets = [
            {"type": "page", "url": "doubao://doubao-launcher/chat?viewId=101",
             "webSocketDebuggerUrl": "ws://launcher"},
            {"type": "page", "url": "doubao://doubao-background/",
             "webSocketDebuggerUrl": "ws://bg"},
            {"type": "page", "url": "chrome://doubao-chat/chat", "webSocketDebuggerUrl": "ws://chat"},
            {"type": "other", "url": "doubao://doubao-chat/cross-site-support/",
             "webSocketDebuggerUrl": "ws://frame"},
        ]
        ranked = [item["webSocketDebuggerUrl"] for item in chat_targets(targets)]
        self.assertEqual(ranked, ["ws://chat", "ws://launcher"])
        self.assertEqual(pick_chat_target(targets)["webSocketDebuggerUrl"], "ws://chat")

    def test_doubao_snapshot_merges_every_open_page(self) -> None:
        """A stop button in any renderer decides the state for the whole app."""
        targets = [
            {"type": "page", "url": "doubao://doubao-chat/chat", "webSocketDebuggerUrl": "ws://chat"},
            {"type": "page", "url": "doubao://doubao-launcher/chat?viewId=101",
             "webSocketDebuggerUrl": "ws://launcher"},
        ]
        probes = {
            "ws://chat": {"title": "豆包", "href": "chrome://doubao-chat/chat",
                          "labels": [], "tail": "有什么我能帮你的吗？"},
            "ws://launcher": {"title": "季度报告整理 - 豆包", "href": "chrome://doubao-launcher/chat",
                              "labels": ["停止生成"], "tail": "正在写第二段"},
        }
        original_targets, original_probe = doubao_reader.cdp_targets, doubao_reader._probe
        doubao_reader.cdp_targets = lambda port, timeout=0.8: targets
        doubao_reader._probe = lambda target, timeout=2.0: probes[target["webSocketDebuggerUrl"]]
        try:
            snap = doubao_reader.cdp_snapshot(19226)
        finally:
            doubao_reader.cdp_targets, doubao_reader._probe = original_targets, original_probe
        self.assertEqual(snap["state"], "working")
        self.assertEqual(snap["title"], "季度报告整理")
        self.assertEqual(snap["source"], "cdp")

    def test_doubao_work_mode_reads_its_elapsed_counter(self) -> None:
        """The 工作 UI has no stop button; the counter's verb carries the state.

        Captured from the real client: a running reply shows
        "已处理 2 分 22 秒" and flips to "共用时 3 分 2 秒" the moment it ends.
        """
        running = {"title": "豆包工作精灵 - 豆包", "lastTimer": "已处理 2 分 22 秒",
                   "timers": ["共用时 2 分 14 秒", "已处理 2 分 22 秒"],
                   "lastReply": "已处理 2 分 22 秒\n继续处理任务中", "labels": []}
        finished = {"title": "豆包工作精灵 - 豆包", "lastTimer": "共用时 3 分 2 秒",
                    "timers": ["共用时 3 分 28 秒", "共用时 3 分 2 秒"],
                    "lastReply": "共用时 3 分 2 秒\n已改成自动弹出", "labels": []}
        self.assertEqual(classify_probe(running), "working")
        self.assertEqual(classify_probe(finished), "idle")
        # An older finished reply must not keep the state pinned: only the
        # newest counter is consulted.
        stale = dict(finished, timers=["已处理 9 分 9 秒", "共用时 3 分 2 秒"])
        self.assertEqual(classify_probe(stale), "idle")

    def test_doubao_progress_counts_as_working(self) -> None:
        base = {"url": "chrome://doubao-chat/chat/1", "messages": 2, "prompts": 1,
                "timer": "已处理 1 分", "reply": 100}
        self.assertTrue(_advanced(base, dict(base, reply=180)))
        self.assertTrue(_advanced(base, dict(base, timer="已处理 1 分 5 秒")))
        self.assertTrue(_advanced(base, dict(base, messages=3)))
        self.assertFalse(_advanced(base, dict(base)))
        # A collapse shrinks the reply; that is not progress.
        self.assertFalse(_advanced(base, dict(base, reply=40)))
        # Another conversation is never growth.
        self.assertFalse(_advanced(base, dict(base, url="chrome://doubao-chat/chat/2", reply=999)))
        self.assertFalse(_advanced(None, base))

    def test_doubao_config_is_off_by_default(self) -> None:
        config = normalize_config({"version": 2, "identity": {"device_id": "sdg-abc-01"}})
        self.assertFalse(config["watch"]["doubao"]["enabled"])
        self.assertEqual(config["watch"]["doubao"]["port"], 19226)
        self.assertNotIn("max_tasks", config["watch"]["doubao"])
        self.assertEqual(enabled_platforms(config), ["codex", "workbuddy"])
        clamped = normalize_config({"watch": {"doubao": {"enabled": True, "port": 99999}}})
        self.assertEqual(clamped["watch"]["doubao"]["port"], 19226)
        self.assertTrue(clamped["watch"]["doubao"]["enabled"])
        self.assertEqual(enabled_platforms(clamped), ["codex", "workbuddy", "doubao"])

    def test_doubao_state_machine_reports_each_edge_once(self) -> None:
        self.assertEqual(doubao_events(None, None), (None, []))
        working = {"state": "working", "session": "7412", "title": "季度报告整理", "source": "cdp"}
        previous, events = doubao_events(None, working)
        self.assertEqual([state for state, _ in events], ["working"])
        self.assertEqual(events[0][1]["session"], "7412")
        # Same poll twice must not republish.
        previous, events = doubao_events(previous, working)
        self.assertEqual(events, [])
        idle = {"state": "idle", "session": "7412", "title": "季度报告整理", "source": "cdp"}
        previous, events = doubao_events(previous, idle)
        self.assertEqual([state for state, _ in events], ["worked"])
        # Idle is remembered so the next idle poll stays silent instead of
        # republishing the same completion forever.
        self.assertEqual(previous["state"], "idle")
        _, events = doubao_events(previous, idle)
        self.assertEqual(events, [])
        # Losing the source entirely also closes the conversation.
        previous, events = doubao_events({"state": "thinking", "session": "a", "title": "A"}, None)
        self.assertEqual([state for state, _ in events], ["worked"])
        self.assertIsNone(previous)

    def test_doubao_first_read_reports_idle_once(self) -> None:
        """Starting the watcher on an idle Doubao must still tell the device.

        Otherwise the device keeps the status from the last task, which is
        indistinguishable from a channel that never reads anything.
        """
        idle = {"state": "idle", "session": "main", "title": "豆包", "source": "cdp"}
        previous, events = doubao_events(None, idle)
        self.assertEqual([state for state, _ in events], ["worked"])
        self.assertEqual(events[0][1]["session"], "main")
        self.assertEqual(previous["state"], "idle")
        _, events = doubao_events(previous, idle)
        self.assertEqual(events, [])

    def test_doubao_title_rejects_urls_and_app_name(self) -> None:
        """The page reports its own location before a conversation opens."""
        self.assertEqual(conversation_title("doubao://doubao-chat/chat"), "")
        self.assertEqual(conversation_title("chrome://doubao-chat/chat"), "")
        self.assertEqual(conversation_title("季度报告整理"), "季度报告整理")
        # A URL title must not become the session id, and a bare app title is a
        # single conversation, not one session per launch.
        self.assertEqual(session_key("chrome://doubao-chat/chat", "doubao://doubao-chat/chat"), "main")
        self.assertEqual(session_key("", "豆包"), "main")
        self.assertEqual(session_key("chrome://doubao-chat/chat/38448583348352514", "豆包"), "38448583348352514")

    def test_doubao_payload_stays_single_line_ascii(self) -> None:
        manager = self._manager()
        manager._publish("Doubao", session_key("", "季度报告整理 - 豆包"), "季度报告整理", "季度报告整理", "working", {})
        payload = manager.publisher.payloads[0]
        self.assertTrue(payload["message"].isascii())
        self.assertNotIn("\n", payload["message"])
        self.assertEqual(payload["detail"]["project_raw"], "季度报告整理")
        self.assertEqual(payload["detail"]["status_label"], "WORKING")

    def test_doubao_exe_is_found_off_the_system_drive(self) -> None:
        """A bare folder, an exe and a quoted DisplayIcon all resolve to the exe."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            nested = root / "Doubao" / "app"
            nested.mkdir(parents=True)
            exe = nested / "Doubao.exe"
            exe.write_bytes(b"MZ")
            self.assertEqual(_exe_from(root), exe)
            self.assertEqual(_exe_from(f'"{root}",0'), exe)
            self.assertEqual(_exe_from(exe), exe)
            self.assertIsNone(_exe_from(root / "missing"))
            self.assertIsNone(_exe_from(""))

    def test_configured_doubao_exe_wins_and_is_kept_in_config(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / "Doubao.exe"
            exe.write_bytes(b"MZ")
            self.assertEqual(doubao_exe_path(exe), str(exe))
        # A wrong path must not stop the discovery fallbacks.
        self.assertNotEqual(doubao_exe_path(r"Z:\nowhere\Doubao.exe"), r"Z:\nowhere\Doubao.exe")
        config = normalize_config({"watch": {"doubao": {"executable": f" {exe} "}}})
        self.assertEqual(config["watch"]["doubao"]["executable"], str(exe))
        self.assertEqual(normalize_config({})["watch"]["doubao"]["executable"], "")

    def test_debug_port_probe_fails_fast(self) -> None:
        started = time.time()
        with self.assertRaises(WebSocketError) as caught:
            cdp_targets(1, timeout=0.2)  # port 1 is never a DevTools endpoint
        self.assertLess(time.time() - started, 1.5)
        self.assertIn("未开放", str(caught.exception))
        self.assertFalse(debug_port_ready(1, timeout=0.2))


if __name__ == "__main__":
    unittest.main()
