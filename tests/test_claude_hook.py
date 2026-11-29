"""Tests for Claude Code Stop/Notification keyboard-flash hook adapter."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from kbd_flash_notify.claude_hook import (
    DEFAULT_CONFIG,
    handle_hook_stdin,
    load_config,
    route_claude_event,
)


def _cfg(**overrides):
    cfg = dict(DEFAULT_CONFIG)
    cfg["log_file"] = ""
    cfg.update(overrides)
    return cfg


def test_stop_event_triggers_flicker():
    payload = {
        "session_id": "sess-123",
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "cwd": "C:\\dev\\project",
    }
    action = route_claude_event(payload, _cfg())
    assert action["kind"] == "flicker"
    assert action["reason"] == "claude_stop"
    assert action["cycles"] == 4
    assert action["session_id"] == "sess-123"


def test_stop_hook_active_is_skipped():
    payload = {
        "session_id": "sess-123",
        "hook_event_name": "Stop",
        "stop_hook_active": True,
    }
    action = route_claude_event(payload, _cfg())
    assert action["kind"] == "skip"
    assert action["reason"] == "stop_hook_active"


def test_attention_notifications_trigger_flicker():
    for notif_type in ("permission_prompt", "elicitation_dialog", "idle_prompt"):
        payload = {
            "session_id": "sess-456",
            "hook_event_name": "Notification",
            "notification_type": notif_type,
            "message": "Claude needs attention",
        }
        action = route_claude_event(payload, _cfg())
        assert action["kind"] == "flicker"
        assert action["reason"] == f"claude_notification:{notif_type}"


def test_auth_success_notification_is_skipped():
    payload = {
        "session_id": "sess-456",
        "hook_event_name": "Notification",
        "notification_type": "auth_success",
    }
    action = route_claude_event(payload, _cfg())
    assert action["kind"] == "skip"
    assert action["reason"] == "notification_type_ignored:auth_success"


def test_unsupported_event_is_skipped():
    payload = {"session_id": "sess-789", "hook_event_name": "PostToolUse"}
    action = route_claude_event(payload, _cfg())
    assert action["kind"] == "skip"
    assert action["reason"] == "unsupported_event:PostToolUse"


def test_handle_hook_stdin_spawns_detached_and_logs(tmp_path: Path):
    log_path = tmp_path / "claude-hook.log"
    cfg_path = tmp_path / "claude-config.json"
    cfg_path.write_text(
        json.dumps({"flicker_cycles": 3, "log_file": str(log_path)}),
        encoding="utf-8",
    )
    payload = json.dumps({"session_id": "s1", "hook_event_name": "Stop"})

    with mock.patch("kbd_flash_notify.claude_hook.spawn_detached_action") as mock_spawn:
        action = handle_hook_stdin(payload, config_path=cfg_path)
        assert action["kind"] == "flicker"
        assert action["cycles"] == 3
        mock_spawn.assert_called_once()

    log_text = log_path.read_text(encoding="utf-8")
    assert "session=s1 event=Stop kind=flicker reason=claude_stop" in log_text


def test_handle_hook_stdin_dry_run_does_not_spawn(tmp_path: Path):
    cfg_path = tmp_path / "claude-config.json"
    cfg_path.write_text(json.dumps({"log_file": ""}), encoding="utf-8")
    payload = json.dumps(
        {
            "session_id": "s2",
            "hook_event_name": "Notification",
            "notification_type": "permission_prompt",
        }
    )

    with mock.patch("kbd_flash_notify.claude_hook.spawn_detached_action") as mock_spawn:
        action = handle_hook_stdin(payload, config_path=cfg_path, dry_run=True)
        assert action["kind"] == "flicker"
        mock_spawn.assert_not_called()


def test_load_config_merges_over_defaults(tmp_path: Path):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({"flicker_cycles": 6, "on_ms": 300}), encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg["flicker_cycles"] == 6
    assert cfg["on_ms"] == 300
    assert cfg["off_ms"] == 450
    assert cfg["flash_on_stop"] is True
