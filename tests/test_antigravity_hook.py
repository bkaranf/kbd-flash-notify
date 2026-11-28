"""Unit tests for toast.py, antigravity_hook.py, and setup_windows.py."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

# Allow running directly without editable install.
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from kbd_flash_notify import antigravity_hook, setup_windows, toast


def _create_mock_summaries_db(agy_dir: Path, rows: list[tuple[str, str, str]]) -> Path:
    """Create a mock conversation_summaries.db with (conversation_id, parent_id, title)."""
    db_path = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, "
            "parent_conversation_id TEXT NOT NULL DEFAULT '', "
            "title TEXT NOT NULL DEFAULT '')"
        )
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, parent_conversation_id, title) "
            "VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _create_mock_wpn_db(path: Path, s_toast: int, s_banner: int = 1, s_audio: int = 1) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE NotificationHandler ("
            "RecordId INTEGER PRIMARY KEY, PrimaryId TEXT, HandlerType TEXT)"
        )
        conn.execute(
            "CREATE TABLE HandlerSettings ("
            "HandlerId INTEGER, SettingKey TEXT, Value INTEGER)"
        )
        conn.execute(
            "INSERT INTO NotificationHandler VALUES (800, ?, 'app:desktop')",
            (setup_windows.AGY_APP_ID,),
        )
        conn.executemany(
            "INSERT INTO HandlerSettings VALUES (800, ?, ?)",
            [("s:toast", s_toast), ("s:banner", s_banner), ("s:audio", s_audio)],
        )
        conn.commit()
    finally:
        conn.close()
    return path


class TestToast(unittest.TestCase):
    def test_xml_escaping_and_valid_xml(self) -> None:
        xml_str = toast.build_toast_xml(
            title='Build <failed> & "error" \'test\'\x00',
            body="Line 1\nLine 2 & <tag>",
            silent=False,
        )
        root = ET.fromstring(xml_str)
        texts = [el.text for el in root.findall(".//text")]
        self.assertEqual(texts[0], 'Build <failed> & "error" \'test\'')
        self.assertEqual(texts[1], "Line 1 Line 2 & <tag>")
        audio = root.find("audio")
        self.assertIsNotNone(audio)
        self.assertEqual(audio.attrib.get("src"), "ms-winsoundevent:Notification.Default")

    def test_silent_toast_xml(self) -> None:
        xml_str = toast.build_toast_xml("Title", "Body", silent=True)
        root = ET.fromstring(xml_str)
        audio = root.find("audio")
        self.assertIsNotNone(audio)
        self.assertEqual(audio.attrib.get("silent"), "true")

    def test_send_toast_non_windows_noop(self) -> None:
        with mock.patch.object(toast.sys, "platform", "linux"):
            self.assertFalse(toast.send_toast("Hello", "World"))

    def test_send_toast_windows_invokes_powershell_hidden(self) -> None:
        fake_proc = mock.Mock(returncode=0)
        with (
            mock.patch.object(toast.sys, "platform", "win32"),
            mock.patch.object(toast.subprocess, "run", return_value=fake_proc) as m_run,
        ):
            ok = toast.send_toast("Active Task", "Done!")
        self.assertTrue(ok)
        args, kwargs = m_run.call_args
        self.assertEqual(args[0][0], "powershell.exe")
        self.assertIn("-EncodedCommand", args[0])
        self.assertEqual(kwargs.get("creationflags"), toast.CREATE_NO_WINDOW)


class TestAntigravityHookRouting(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.agy_dir = self.tmp / "antigravity"
        self.agy_dir.mkdir(parents=True, exist_ok=True)
        self.config: dict = {
            "automation_rules": [
                {
                    "name": "scheduled-dispatcher",
                    "prompt_regex": r"^You are the scheduled dispatcher\. Your model is (alpha|beta)\.",
                    "ignore_subagent_regex": r"^You are a task worker\.",
                    "idle_mode": "no_children_or_error",
                    "flicker_cycles": 4,
                    "on_ms": 280,
                    "off_ms": 280,
                }
            ],
            "toast_on_active_automation": True,
            "toast_on_normal_chat": True,
            "toast_silent": False,
            "ignore_subagents": True,
            "antigravity_data_dir": str(self.agy_dir),
            "log_file": str(self.tmp / "router.log"),
        }

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_alpha_idle_flickers_no_toast(self) -> None:
        _create_mock_summaries_db(self.agy_dir, [("alpha-idle-1", "", "Scheduled Dispatcher")])
        payload = {
            "conversationId": "alpha-idle-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "flicker")
        self.assertEqual(action["reason"], "idle")
        self.assertEqual(action["cycles"], 4)

    def test_alpha_error_flickers_error(self) -> None:
        _create_mock_summaries_db(self.agy_dir, [("alpha-err-1", "", "Scheduled Dispatcher")])
        payload = {
            "conversationId": "alpha-err-1",
            "terminationReason": "ERROR",
            "error": "HTTP 429 RESOURCE_EXHAUSTED",
            "fullyIdle": True,
            "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "flicker")
        self.assertEqual(action["reason"], "error")

    def test_alpha_paused_waiting_for_worker_skips(self) -> None:
        _create_mock_summaries_db(self.agy_dir, [("alpha-wait-1", "", "Scheduled Dispatcher")])
        payload = {
            "conversationId": "alpha-wait-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "skip")
        self.assertEqual(action["reason"], "not_fully_idle")

    def test_alpha_active_with_child_in_db_sends_toast(self) -> None:
        _create_mock_summaries_db(
            self.agy_dir,
            [
                ("alpha-active-1", "", "Scheduled Dispatcher"),
                ("worker-child-1", "alpha-active-1", ""),
            ],
        )
        payload = {
            "conversationId": "alpha-active-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "toast")
        self.assertEqual(action["reason"], "active_automation")
        self.assertIn("1 task", action["body"])

    def test_beta_idle_flickers(self) -> None:
        _create_mock_summaries_db(self.agy_dir, [("beta-idle-1", "", "Scheduled Dispatcher")])
        payload = {
            "conversationId": "beta-idle-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "You are the scheduled dispatcher. Your model is beta. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "flicker")
        self.assertEqual(action["reason"], "idle")

    def test_beta_error_flickers(self) -> None:
        _create_mock_summaries_db(self.agy_dir, [("beta-err-1", "", "Scheduled Dispatcher")])
        payload = {
            "conversationId": "beta-err-1",
            "terminationReason": "ERROR",
            "error": "Third-party quota reached",
            "fullyIdle": True,
            "lastUserInput": "You are the scheduled dispatcher. Your model is beta. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "flicker")
        self.assertEqual(action["reason"], "error")

    def test_beta_active_via_transcript_fallback_sends_toast(self) -> None:
        # DB has 0 children (e.g., WAL lag), but transcript shows invoke_subagent.
        _create_mock_summaries_db(self.agy_dir, [("beta-active-1", "", "Scheduled Dispatcher")])
        transcript = self.tmp / "transcript.jsonl"
        transcript.write_text(
            '{"step": 1, "toolName": "read_file"}\n'
            '{"step": 2, "toolName": "invoke_subagent", "args": {}}\n',
            encoding="utf-8",
        )
        payload = {
            "conversationId": "beta-active-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
            "lastUserInput": "You are the scheduled dispatcher. Your model is beta. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "toast")
        self.assertEqual(action["reason"], "active_automation")

    def test_idle_transcript_mentioning_invoke_subagent_in_prose_still_flickers(self) -> None:
        # Reading an instruction doc that mentions `invoke_subagent` in prose must NOT
        # be treated as an active subagent tool call.
        _create_mock_summaries_db(self.agy_dir, [("alpha-idle-prose", "", "Scheduled Dispatcher")])
        transcript = self.tmp / "idle_prose_transcript.jsonl"
        transcript.write_text(
            '{"step": 1, "tool_calls": [{"name": "read_file"}], '
            '"result": "Start one worker per task using invoke_subagent when open tasks exist."}\n',
            encoding="utf-8",
        )
        payload = {
            "conversationId": "alpha-idle-prose",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
            "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "flicker")
        self.assertEqual(action["reason"], "idle")

    def test_worker_subagent_skipped_by_db_and_regex(self) -> None:
        _create_mock_summaries_db(
            self.agy_dir,
            [
                ("parent-1", "", "Scheduled Dispatcher"),
                ("worker-1", "parent-1", ""),
            ],
        )
        # Case 1: parent_conversation_id in DB.
        payload_db = {
            "conversationId": "worker-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "Some child prompt",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        self.assertEqual(
            antigravity_hook.route_stop_event(payload_db, self.config)["reason"],
            "subagent",
        )
        # Case 2: ignore_subagent_regex even if not in DB yet.
        payload_re = {
            "conversationId": "worker-unindexed",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "You are a task worker. Your task file is 0188.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        self.assertEqual(
            antigravity_hook.route_stop_event(payload_re, self.config)["reason"],
            "subagent",
        )

    def test_normal_interactive_chat_other_workspace_gets_toast(self) -> None:
        _create_mock_summaries_db(
            self.agy_dir, [("chat-1", "", "Quarterly Summary")]
        )
        payload = {
            "conversationId": "chat-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "Summarize my notes",
            "workspacePaths": [r"C:\workspaces\my-project"],
        }
        action = antigravity_hook.route_stop_event(payload, self.config)
        self.assertEqual(action["kind"], "toast")
        self.assertEqual(action["reason"], "normal_chat")
        self.assertIn("my-project", action["title"])
        self.assertIn("Quarterly Summary", action["body"])

    def test_config_loading_from_file(self) -> None:
        cfg_file = self.tmp / "cfg.json"
        cfg_file.write_text(
            json.dumps({"flicker_cycles": 6, "toast_on_normal_chat": False}),
            encoding="utf-8",
        )
        loaded = antigravity_hook.load_config(cfg_file)
        self.assertEqual(loaded["flicker_cycles"], 6)
        self.assertFalse(loaded["toast_on_normal_chat"])
        self.assertTrue(loaded["ignore_subagents"])

    def test_cli_always_prints_empty_json_and_exits_zero(self) -> None:
        cfg_file = self.tmp / "cfg.json"
        cfg_file.write_text(json.dumps(self.config), encoding="utf-8")

        # Valid idle payload -> spawns detached action & prints {}.
        valid_stdin = json.dumps(
            {
                "conversationId": "alpha-idle-cli",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
                "workspacePaths": [r"C:\workspaces\automation-workspace"],
            }
        )
        buf = io.StringIO()
        with (
            mock.patch.object(antigravity_hook.sys, "stdin", io.StringIO(valid_stdin)),
            mock.patch.object(antigravity_hook.sys, "stdout", buf),
            mock.patch.object(antigravity_hook, "spawn_detached_action", return_value=True) as m_spawn,
        ):
            rc = antigravity_hook.main(["--config", str(cfg_file)])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "{}")
        m_spawn.assert_called_once()

        # Malformed JSON -> still prints {} and exits 0.
        buf2 = io.StringIO()
        with (
            mock.patch.object(antigravity_hook.sys, "stdin", io.StringIO("{not-json")),
            mock.patch.object(antigravity_hook.sys, "stdout", buf2),
        ):
            rc2 = antigravity_hook.main(["--config", str(cfg_file)])
        self.assertEqual(rc2, 0)
        self.assertEqual(buf2.getvalue().strip(), "{}")

    def test_typing_extension_fields_passthrough(self) -> None:
        _create_mock_summaries_db(self.agy_dir, [("alpha-idle-ext", "", "Scheduled Dispatcher")])
        cfg = dict(self.config)
        cfg["extend_on_input"] = False
        cfg["typing_grace_ms"] = 1500
        cfg["post_typing_cycles"] = 2
        cfg["max_duration_s"] = 20.0
        cfg["automation_rules"] = [
            {
                **self.config["automation_rules"][0],
                "extend_on_input": True,
                "typing_grace_ms": 2500,
                "post_typing_cycles": 5,
                "max_duration_s": 45.0,
            }
        ]
        payload = {
            "conversationId": "alpha-idle-ext",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "You are the scheduled dispatcher. Your model is alpha. Read DISPATCHER.md.",
            "workspacePaths": [r"C:\workspaces\automation-workspace"],
        }
        action = antigravity_hook.route_stop_event(payload, cfg)
        self.assertEqual(action["kind"], "flicker")
        self.assertTrue(action["extend_on_input"])
        self.assertEqual(action["typing_grace_ms"], 2500)
        self.assertEqual(action["post_typing_cycles"], 5)
        self.assertEqual(action["max_duration_s"], 45.0)

        with mock.patch("kbd_flash_notify.engine.flicker_all") as m_flicker:
            rc = antigravity_hook.execute_action(action)
        self.assertEqual(rc, 0)
        m_flicker.assert_called_once_with(
            cycles=4,
            on_ms=280,
            off_ms=280,
            backends=None,
            include_lock_leds=False,
            reason="idle",
            extend_on_input=True,
            typing_grace_ms=2500,
            post_typing_cycles=5,
            max_duration_s=45.0,
        )


class TestSetupWindows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_install_and_uninstall_preserve_existing_hooks(self) -> None:
        hooks_path = self.tmp / "hooks.json"
        existing = {
            "existing-other-hook": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "python other_hook.py", "timeout": 20}],
            }
        }
        hooks_path.write_text(json.dumps(existing), encoding="utf-8")

        res = setup_windows.install_stop_hook(
            hooks_path, python_exe="python.exe", config_path=self.tmp / "cfg.json"
        )
        self.assertTrue(res["ok"])
        after_install = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("existing-other-hook", after_install)
        self.assertIn(setup_windows.DEFAULT_HOOK_NAME, after_install)

        un = setup_windows.uninstall_stop_hook(hooks_path)
        self.assertTrue(un["removed"])
        after_uninstall = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("existing-other-hook", after_uninstall)
        self.assertNotIn(setup_windows.DEFAULT_HOOK_NAME, after_uninstall)

    def test_read_wpn_status_reads_cached_flags(self) -> None:
        wpn_db = _create_mock_wpn_db(self.tmp / "wpndatabase.db", s_toast=1, s_banner=1, s_audio=0)
        info = setup_windows.read_wpn_status(wpn_db)
        self.assertTrue(info["db_exists"])
        self.assertTrue(info["handler_found"])
        self.assertEqual(info["s_toast"], 1)
        self.assertEqual(info["s_banner"], 1)
        self.assertEqual(info["s_audio"], 0)


if __name__ == "__main__":
    unittest.main()
