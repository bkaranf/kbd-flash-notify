"""Claude Code hook adapter for keyboard backlight flash notifications.

Handles Claude Code ``Stop`` and ``Notification`` hook events via stdin JSON:
- ``Stop`` (main agent finished a turn) -> detached keyboard backlight flicker.
- ``Notification`` (attention-needed types such as ``permission_prompt``,
  ``elicitation_dialog``, ``idle_prompt``) -> detached keyboard backlight flicker.
- Never modifies or emits OS toast notifications — strictly keyboard flash only.

Always exits 0 quickly (<200ms) with no blocking JSON output so it never slows
down or interrupts Claude Code.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".claude" / "kbd-flash-notify.json"
DEFAULT_LOG_PATH = Path.home() / ".claude" / "kbd-flash-notify.log"
MAX_LOG_BYTES = 512 * 1024

DEFAULT_NOTIFICATION_TYPES: tuple[str, ...] = (
    "permission_prompt",
    "elicitation_dialog",
    "idle_prompt",
)

DEFAULT_CONFIG: dict[str, Any] = {
    "flash_on_stop": True,
    "flash_on_notification": True,
    "notification_types": list(DEFAULT_NOTIFICATION_TYPES),
    "ignore_stop_hook_active": True,
    "flicker_cycles": 4,
    "on_ms": 450,
    "off_ms": 450,
    "extend_on_input": True,
    "typing_grace_ms": 1500,
    "post_typing_cycles": 2,
    "max_duration_s": 15.0,
    "include_lock_leds": False,
    "backends": None,
    "log_file": str(DEFAULT_LOG_PATH),
}


def load_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load Claude hook configuration JSON, merged over defaults."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["notification_types"] = list(DEFAULT_NOTIFICATION_TYPES)

    if config_path is not None:
        path = Path(config_path).expanduser()
    else:
        env_path = os.environ.get("CLAUDE_KBD_FLASH_CONFIG", "").strip()
        path = Path(env_path).expanduser() if env_path else DEFAULT_CONFIG_PATH

    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
                if not isinstance(cfg.get("notification_types"), list):
                    cfg["notification_types"] = list(DEFAULT_NOTIFICATION_TYPES)
        except (OSError, json.JSONDecodeError):
            pass

    return cfg


def _append_log(config: dict[str, Any], message: str) -> None:
    log_raw = str(config.get("log_file") or "").strip()
    if not log_raw:
        return
    log_path = Path(log_raw).expanduser()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size > MAX_LOG_BYTES:
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
            log_path.write_text("\n".join(tail) + "\n", encoding="utf-8", newline="\n")
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{ts} {message}\n")
    except OSError:
        pass


def _flicker_action(
    *,
    reason: str,
    event_name: str,
    session_id: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": "flicker",
        "reason": reason,
        "event": event_name,
        "session_id": session_id,
        "cycles": int(config.get("flicker_cycles", 4)),
        "on_ms": int(config.get("on_ms", 450)),
        "off_ms": int(config.get("off_ms", 450)),
        "extend_on_input": bool(config.get("extend_on_input", True)),
        "typing_grace_ms": int(config.get("typing_grace_ms", 1500)),
        "post_typing_cycles": int(config.get("post_typing_cycles", 2)),
        "max_duration_s": float(config.get("max_duration_s", 15.0)),
        "backends": config.get("backends"),
        "include_lock_leds": bool(config.get("include_lock_leds", False)),
    }


def route_claude_event(
    payload: dict[str, Any],
    config: dict[str, Any],
    *,
    event_override: str = "",
) -> dict[str, Any]:
    """Decide whether to flicker keyboards for a Claude Code hook event."""
    event_name = (
        str(payload.get("hook_event_name") or "").strip()
        or str(event_override or "").strip()
    )
    session_id = str(payload.get("session_id") or "")

    if event_name == "Stop":
        if not config.get("flash_on_stop", True):
            return {
                "kind": "skip",
                "reason": "stop_disabled",
                "event": event_name,
                "session_id": session_id,
            }
        if config.get("ignore_stop_hook_active", True) and payload.get("stop_hook_active") is True:
            return {
                "kind": "skip",
                "reason": "stop_hook_active",
                "event": event_name,
                "session_id": session_id,
            }
        return _flicker_action(
            reason="claude_stop",
            event_name=event_name,
            session_id=session_id,
            config=config,
        )

    if event_name == "Notification":
        if not config.get("flash_on_notification", True):
            return {
                "kind": "skip",
                "reason": "notification_disabled",
                "event": event_name,
                "session_id": session_id,
            }
        notif_type = str(payload.get("notification_type") or "").strip()
        allowed = {
            str(t).strip()
            for t in (config.get("notification_types") or [])
            if str(t).strip()
        }
        if allowed and notif_type and notif_type not in allowed:
            return {
                "kind": "skip",
                "reason": f"notification_type_ignored:{notif_type}",
                "event": event_name,
                "session_id": session_id,
            }
        return _flicker_action(
            reason=f"claude_notification:{notif_type or 'generic'}",
            event_name=event_name,
            session_id=session_id,
            config=config,
        )

    return {
        "kind": "skip",
        "reason": f"unsupported_event:{event_name or 'unknown'}",
        "event": event_name,
        "session_id": session_id,
    }


def execute_action(action: dict[str, Any]) -> int:
    """Execute a routed keyboard flicker action."""
    if action.get("kind") != "flicker":
        return 0

    from kbd_flash_notify.engine import flicker_all

    flicker_all(
        cycles=int(action.get("cycles", 4)),
        on_ms=int(action.get("on_ms", 450)),
        off_ms=int(action.get("off_ms", 450)),
        backends=action.get("backends"),
        include_lock_leds=bool(action.get("include_lock_leds", False)),
        reason=str(action.get("reason") or "claude"),
        extend_on_input=bool(action.get("extend_on_input", True)),
        typing_grace_ms=int(action.get("typing_grace_ms", 1500)),
        post_typing_cycles=int(action.get("post_typing_cycles", 2)),
        max_duration_s=float(action.get("max_duration_s", 15.0)),
    )
    return 0


def spawn_detached_action(action: dict[str, Any]) -> bool:
    """Launch a detached child process to run the keyboard flicker asynchronously."""
    if action.get("kind") != "flicker":
        return False

    cmd = [
        sys.executable,
        "-m",
        "kbd_flash_notify.claude_hook",
        "--execute-action",
        json.dumps(action, separators=(",", ":")),
    ]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # DETACHED_PROCESS | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        kwargs["creationflags"] = 0x00000008 | 0x08000000 | 0x00000200
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except OSError:
        return False


def handle_hook_stdin(
    raw_stdin: str,
    *,
    config_path: Path | str | None = None,
    event_override: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Parse Claude Code hook stdin JSON, route it, and spawn detached flicker."""
    config = load_config(config_path)
    payload: dict[str, Any] = {}
    if raw_stdin and raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError as exc:
            _append_log(config, f"warn: invalid claude-hook JSON: {exc}")
            return {"kind": "skip", "reason": "invalid_json"}

    if not payload and not event_override:
        return {"kind": "skip", "reason": "empty_payload"}

    action = route_claude_event(payload, config, event_override=event_override)
    _append_log(
        config,
        f"session={action.get('session_id', '')} event={action.get('event', '')} "
        f"kind={action.get('kind')} reason={action.get('reason')}",
    )
    if not dry_run and action.get("kind") == "flicker":
        spawn_detached_action(action)
    return action


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Claude Code Stop/Notification keyboard-flash hook adapter."
    )
    parser.add_argument("--config", help="Path to Claude kbd-flash-notify JSON config.")
    parser.add_argument(
        "--event",
        default="",
        help="Optional fallback hook event name (e.g. Stop, Notification) if absent in stdin.",
    )
    parser.add_argument(
        "--execute-action",
        help="Internal detached worker entrypoint: execute a JSON flicker action.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate routing decision without spawning keyboard flicker.",
    )
    args = parser.parse_args(argv)

    if args.execute_action:
        try:
            action = json.loads(args.execute_action)
            if isinstance(action, dict):
                return execute_action(action)
        except Exception:
            return 1
        return 0

    try:
        raw = sys.stdin.read()
        action = handle_hook_stdin(
            raw,
            config_path=args.config,
            event_override=args.event,
            dry_run=args.dry_run,
        )
        if args.dry_run:
            print(json.dumps(action))
    except Exception:
        # Never break Claude Code's hook lifecycle.
        pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
