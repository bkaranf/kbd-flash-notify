"""Windows notification & Antigravity Stop-hook setup helper."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

AGY_APP_ID = "electron.app.Antigravity"
WIN_NOTIF_REG_SUBKEY = (
    rf"Software\Microsoft\Windows\CurrentVersion\Notifications\Settings\{AGY_APP_ID}"
)
DEFAULT_HOOKS_JSON = Path.home() / ".gemini" / "config" / "hooks.json"
DEFAULT_CONFIG_JSON = Path.home() / ".gemini" / "config" / "kbd-flash-notify.json"
DEFAULT_HOOK_NAME = "kbd-flash-notify"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        text = json.dumps(data, indent=2) + "\n"
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_registry_notification_state() -> dict[str, Any]:
    """Read HKCU Windows notification settings for electron.app.Antigravity."""
    if sys.platform != "win32":
        return {"platform": sys.platform, "supported": False}

    import winreg

    result: dict[str, Any] = {
        "supported": True,
        "key": f"HKCU\\{WIN_NOTIF_REG_SUBKEY}",
        "exists": False,
        "enabled": None,
        "show_banner": None,
    }
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_NOTIF_REG_SUBKEY) as key:
            result["exists"] = True
            for val_name, field in (("Enabled", "enabled"), ("ShowBanner", "show_banner")):
                try:
                    val, _ = winreg.QueryValueEx(key, val_name)
                    result[field] = val
                except FileNotFoundError:
                    pass
    except FileNotFoundError:
        pass
    except OSError as exc:
        result["error"] = str(exc)
    return result


def set_registry_notifications_enabled(enabled: bool) -> dict[str, Any]:
    """Set Enabled=1 or Enabled=0 in HKCU for electron.app.Antigravity."""
    if sys.platform != "win32":
        return {"ok": False, "error": f"Unsupported platform: {sys.platform}"}

    import winreg

    value = 1 if enabled else 0
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, WIN_NOTIF_REG_SUBKEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "Enabled", 0, winreg.REG_DWORD, value)
        return {"ok": True, "enabled": value, "key": f"HKCU\\{WIN_NOTIF_REG_SUBKEY}"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def default_wpn_db_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        return Path(local_app_data) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"
    return Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"


def read_wpn_status(wpn_db_path: Path | None = None) -> dict[str, Any]:
    """Inspect Windows WPN wpndatabase.db (read-only) for cached Antigravity toast state."""
    db_path = wpn_db_path if wpn_db_path is not None else default_wpn_db_path()
    out: dict[str, Any] = {
        "db_path": str(db_path),
        "db_exists": db_path.is_file(),
        "handler_found": False,
        "s_toast": None,
        "s_banner": None,
        "s_audio": None,
    }
    if not db_path.is_file():
        return out

    for query in ("mode=ro&immutable=1", "mode=ro"):
        try:
            uri = f"file:{db_path.as_posix()}?{query}"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                row = conn.execute(
                    "SELECT RecordId FROM NotificationHandler WHERE PrimaryId = ?",
                    (AGY_APP_ID,),
                ).fetchone()
                if row is None:
                    return out
                handler_id = row[0]
                out["handler_found"] = True
                settings = dict(
                    conn.execute(
                        "SELECT SettingKey, Value FROM HandlerSettings WHERE HandlerId = ?",
                        (handler_id,),
                    ).fetchall()
                )
                out["s_toast"] = settings.get("s:toast")
                out["s_banner"] = settings.get("s:banner")
                out["s_audio"] = settings.get("s:audio")
                return out
            finally:
                conn.close()
        except sqlite3.Error as exc:
            out["error"] = str(exc)
            continue
    return out


def open_windows_notification_settings() -> bool:
    """Open Windows Settings -> System -> Notifications (ms-settings:notifications)."""
    if sys.platform != "win32":
        return False
    try:
        os.startfile("ms-settings:notifications")  # type: ignore[attr-defined]
        return True
    except OSError:
        return False


def build_hook_command(
    *,
    python_exe: str | None = None,
    config_path: Path | str | None = None,
) -> str:
    exe = python_exe or sys.executable
    parts = [f'"{exe}"' if " " in exe else exe, "-m", "kbd_flash_notify.antigravity_hook"]
    if config_path:
        cfg_str = str(config_path)
        parts.extend(["--config", f'"{cfg_str}"' if " " in cfg_str else cfg_str])
    return " ".join(parts)


def install_stop_hook(
    hooks_path: Path = DEFAULT_HOOKS_JSON,
    *,
    hook_name: str = DEFAULT_HOOK_NAME,
    python_exe: str | None = None,
    config_path: Path | str | None = None,
    timeout: int = 10,
) -> dict[str, Any]:
    """Install or update our Stop hook in hooks.json while preserving existing hooks."""
    data: dict[str, Any] = {}
    if hooks_path.is_file():
        raw = hooks_path.read_text(encoding="utf-8")
        if raw.strip():
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed

    cmd = build_hook_command(python_exe=python_exe, config_path=config_path)
    data[hook_name] = {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": cmd,
                "timeout": timeout,
            }
        ],
    }
    _atomic_write_json(hooks_path, data)
    return {"ok": True, "hooks_path": str(hooks_path), "hook_name": hook_name, "command": cmd}


def uninstall_stop_hook(
    hooks_path: Path = DEFAULT_HOOKS_JSON,
    *,
    hook_name: str = DEFAULT_HOOK_NAME,
) -> dict[str, Any]:
    """Remove only our Stop hook entry from hooks.json, preserving all others."""
    if not hooks_path.is_file():
        return {"ok": True, "removed": False, "hooks_path": str(hooks_path)}

    raw = hooks_path.read_text(encoding="utf-8")
    parsed = json.loads(raw) if raw.strip() else {}
    if not isinstance(parsed, dict) or hook_name not in parsed:
        return {"ok": True, "removed": False, "hooks_path": str(hooks_path)}

    del parsed[hook_name]
    _atomic_write_json(hooks_path, parsed)
    return {"ok": True, "removed": True, "hooks_path": str(hooks_path), "hook_name": hook_name}


def init_starter_config(
    config_path: Path = DEFAULT_CONFIG_JSON, *, force: bool = False
) -> dict[str, Any]:
    """Create a starter kbd-flash-notify.json config file if missing (or --force)."""
    if config_path.is_file() and not force:
        return {"ok": True, "created": False, "config_path": str(config_path)}

    starter = {
        "automation_rules": [
            {
                "name": "scheduled-dispatcher",
                "prompt_regex": r"^You are the .*dispatcher\.",
                "ignore_subagent_regex": r"^You are a .*worker\.",
                "idle_mode": "no_children_or_error",
                "flicker_cycles": 4,
                "on_ms": 450,
                "off_ms": 450,
            }
        ],
        "toast_on_active_automation": True,
        "toast_on_normal_chat": True,
        "toast_silent": False,
        "ignore_subagents": True,
        "flicker_cycles": 4,
        "on_ms": 450,
        "off_ms": 450,
        "extend_on_input": True,
        "typing_grace_ms": 1500,
        "post_typing_cycles": 2,
        "max_duration_s": 15.0,
        "include_lock_leds": False,
        "backends": None,
        "antigravity_data_dir": "",
        "log_file": "",
    }
    _atomic_write_json(config_path, starter)
    return {"ok": True, "created": True, "config_path": str(config_path)}


def get_status(
    *,
    hooks_path: Path = DEFAULT_HOOKS_JSON,
    config_path: Path = DEFAULT_CONFIG_JSON,
    wpn_db_path: Path | None = None,
) -> dict[str, Any]:
    reg = read_registry_notification_state()
    wpn = read_wpn_status(wpn_db_path)

    hook_installed = False
    if hooks_path.is_file():
        try:
            parsed = json.loads(hooks_path.read_text(encoding="utf-8"))
            hook_installed = isinstance(parsed, dict) and DEFAULT_HOOK_NAME in parsed
        except (OSError, json.JSONDecodeError):
            pass

    needs_ui_toggle = bool(
        reg.get("enabled") == 0 and wpn.get("handler_found") and wpn.get("s_toast") == 1
    )
    return {
        "registry": reg,
        "wpn_cache": wpn,
        "needs_windows_settings_toggle": needs_ui_toggle,
        "hooks_path": str(hooks_path),
        "hook_installed": hook_installed,
        "config_path": str(config_path),
        "config_exists": config_path.is_file(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Configure Windows Antigravity notifications and Stop hook."
    )
    parser.add_argument("--status", action="store_true", help="Show current setup status.")
    parser.add_argument(
        "--disable-agy-notifications",
        action="store_true",
        help="Set HKCU Enabled=0 for electron.app.Antigravity.",
    )
    parser.add_argument(
        "--enable-agy-notifications",
        action="store_true",
        help="Restore HKCU Enabled=1 for electron.app.Antigravity.",
    )
    parser.add_argument(
        "--open-settings",
        action="store_true",
        help="Open Windows Notification Settings (ms-settings:notifications).",
    )
    parser.add_argument(
        "--install-hook",
        action="store_true",
        help="Install Stop hook into hooks.json (preserving existing hooks).",
    )
    parser.add_argument(
        "--uninstall-hook",
        action="store_true",
        help="Remove Stop hook from hooks.json.",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a starter JSON config if missing.",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite config on --init-config.")
    parser.add_argument(
        "--hooks-file",
        type=Path,
        default=DEFAULT_HOOKS_JSON,
        help="Target hooks.json path (default: ~/.gemini/config/hooks.json).",
    )
    parser.add_argument(
        "--config-file",
        type=Path,
        default=DEFAULT_CONFIG_JSON,
        help="Target router config path (default: ~/.gemini/config/kbd-flash-notify.json).",
    )
    args = parser.parse_args(argv)

    results: dict[str, Any] = {}
    did_action = False

    if args.disable_agy_notifications:
        did_action = True
        results["disable_agy_notifications"] = set_registry_notifications_enabled(False)
        wpn = read_wpn_status()
        results["wpn_cache"] = wpn
        if wpn.get("handler_found") and wpn.get("s_toast") == 1:
            results["hint"] = (
                "Windows WpnUserService still has s:toast=1 cached. "
                "Run with --open-settings and toggle Antigravity Off in "
                "Settings -> System -> Notifications for immediate effect."
            )

    if args.enable_agy_notifications:
        did_action = True
        results["enable_agy_notifications"] = set_registry_notifications_enabled(True)

    if args.open_settings:
        did_action = True
        results["open_settings"] = open_windows_notification_settings()

    if args.init_config:
        did_action = True
        results["init_config"] = init_starter_config(args.config_file, force=args.force)

    if args.install_hook:
        did_action = True
        results["install_hook"] = install_stop_hook(
            args.hooks_file, config_path=args.config_file
        )

    if args.uninstall_hook:
        did_action = True
        results["uninstall_hook"] = uninstall_stop_hook(args.hooks_file)

    if args.status or not did_action:
        results["status"] = get_status(
            hooks_path=args.hooks_file, config_path=args.config_file
        )

    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
