"""Antigravity Stop-hook notification router.

Routes Antigravity turn completions based on JSON configuration:
- Idle or failing scheduled automation runs -> flicker connected keyboards (no toast).
- Active automation runs (spawned subagent/work) -> optional native Windows toast.
- Normal interactive chats -> optional native Windows toast.
- Paused runs (fullyIdle=False) or worker subagents -> skipped.

Always prints `{}` to stdout and exits 0 quickly (<200ms) so it never blocks
Antigravity or sibling Stop hooks.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".gemini" / "config" / "kbd-flash-notify.json"
DEFAULT_AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity"
MAX_LOG_BYTES = 512 * 1024
MAX_TRANSCRIPT_SCAN_BYTES = 2 * 1024 * 1024

ERROR_TERMINATION_REASONS = frozenset(
    {
        "ERROR",
        "MAX_INVOCATIONS",
        "MAX_FORCED_INVOCATIONS",
        "MAX_TOKEN_BUDGET_EXCEEDED",
    }
)

SUBAGENT_TRANSCRIPT_RE = re.compile(
    r'"(?:name|tool_name|toolName)"\s*:\s*"invoke_subagent"|\binvoke_subagent\b'
)

DEFAULT_CONFIG: dict[str, Any] = {
    "automation_rules": [],
    "toast_on_active_automation": True,
    "toast_on_normal_chat": True,
    "toast_silent": False,
    "ignore_subagents": True,
    "ignore_subagent_regex": "",
    "flicker_cycles": 4,
    "on_ms": 450,
    "off_ms": 450,
    "extend_on_input": True,
    "typing_grace_ms": 2000,
    "post_typing_cycles": 3,
    "max_duration_s": 30.0,
    "include_lock_leds": False,
    "backends": None,
    "antigravity_data_dir": "",
    "log_file": "",
}


def load_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load router configuration JSON, merged over defaults."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["automation_rules"] = []

    if config_path is not None:
        path = Path(config_path).expanduser()
    else:
        env_path = os.environ.get("KBD_FLASH_NOTIFY_CONFIG", "").strip()
        path = Path(env_path).expanduser() if env_path else DEFAULT_CONFIG_PATH

    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
                if not isinstance(cfg.get("automation_rules"), list):
                    cfg["automation_rules"] = []
        except (OSError, json.JSONDecodeError):
            pass

    return cfg


def resolve_antigravity_data_dir(config: dict[str, Any]) -> Path:
    configured = str(config.get("antigravity_data_dir") or "").strip()
    if configured:
        return Path(configured).expanduser()
    env_dir = os.environ.get("ANTIGRAVITY_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_AGY_DATA_DIR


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


def query_conversation_db_info(
    conversation_id: str, agy_data_dir: Path
) -> dict[str, Any]:
    """Read parent_conversation_id and child count from conversation_summaries.db."""
    info: dict[str, Any] = {
        "found": False,
        "parent_conversation_id": "",
        "child_count": 0,
        "title": "",
    }
    if not conversation_id:
        return info

    db_path = agy_data_dir / "conversation_summaries.db"
    if not db_path.is_file():
        return info

    for query in ("mode=ro", "mode=ro&immutable=1"):
        try:
            uri = f"file:{db_path.as_posix()}?{query}"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                row = conn.execute(
                    "SELECT parent_conversation_id, title "
                    "FROM conversation_summaries WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if row is not None:
                    info["found"] = True
                    info["parent_conversation_id"] = str(row[0] or "").strip()
                    info["title"] = str(row[1] or "").strip()

                child_row = conn.execute(
                    "SELECT count(*) FROM conversation_summaries "
                    "WHERE parent_conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if child_row is not None:
                    info["child_count"] = int(child_row[0] or 0)
                return info
            finally:
                conn.close()
        except sqlite3.Error:
            continue

    return info


def transcript_has_subagent_call(transcript_path: str) -> bool:
    """Fallback check: scan transcript file for an invoke_subagent tool call."""
    if not transcript_path:
        return False
    p = Path(transcript_path)
    if not p.is_file():
        return False
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            if size > MAX_TRANSCRIPT_SCAN_BYTES:
                fh.seek(size - MAX_TRANSCRIPT_SCAN_BYTES)
            raw = fh.read().decode("utf-8", errors="ignore")
        return bool(SUBAGENT_TRANSCRIPT_RE.search(raw))
    except OSError:
        return False


def _regex_search_safe(pattern: str, text: str) -> bool:
    if not pattern or not text:
        return False
    try:
        return bool(re.search(pattern, text, re.IGNORECASE))
    except re.error:
        return False


def _matches_workspace(workspace_regex: str, workspace_paths: list[str], cwd: str) -> bool:
    if not workspace_regex:
        return True
    candidates = [str(p) for p in (workspace_paths or []) if p]
    if cwd:
        candidates.append(cwd)
    for cand in candidates:
        normalized = cand.replace("\\", "/")
        if _regex_search_safe(workspace_regex, cand) or _regex_search_safe(
            workspace_regex, normalized
        ):
            return True
    return False


def match_automation_rule(
    payload: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any] | None:
    """Return the first automation rule matching this Stop payload, or None."""
    last_user_input = str(payload.get("lastUserInput") or "")
    workspace_paths = payload.get("workspacePaths") or []
    cwd = str(payload.get("cwd") or "")

    for rule in config.get("automation_rules") or []:
        if not isinstance(rule, dict):
            continue
        prompt_regex = str(rule.get("prompt_regex") or "").strip()
        workspace_regex = str(rule.get("workspace_regex") or "").strip()
        if not prompt_regex and not workspace_regex:
            continue
        if prompt_regex and not _regex_search_safe(prompt_regex, last_user_input):
            continue
        if workspace_regex and not _matches_workspace(workspace_regex, workspace_paths, cwd):
            continue
        return rule
    return None


def _is_subagent_by_regex(last_user_input: str, config: dict[str, Any]) -> bool:
    top_regex = str(config.get("ignore_subagent_regex") or "").strip()
    if top_regex and _regex_search_safe(top_regex, last_user_input):
        return True
    for rule in config.get("automation_rules") or []:
        if not isinstance(rule, dict):
            continue
        sub_regex = str(rule.get("ignore_subagent_regex") or "").strip()
        if sub_regex and _regex_search_safe(sub_regex, last_user_input):
            return True
    return False


def _workspace_label(payload: dict[str, Any]) -> str:
    workspace_paths = payload.get("workspacePaths") or []
    cand = ""
    if workspace_paths and isinstance(workspace_paths, list):
        cand = str(workspace_paths[0] or "")
    if not cand:
        cand = str(payload.get("cwd") or "")
    if cand:
        name = Path(cand).name
        if name:
            return name
    return "Antigravity"


def _is_failing_stop(payload: dict[str, Any]) -> bool:
    term_reason = str(payload.get("terminationReason") or "").strip()
    error_text = str(payload.get("error") or "").strip()
    return term_reason in ERROR_TERMINATION_REASONS or bool(error_text)


def route_stop_event(
    payload: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any]:
    """Decide what notification action to take for an Antigravity Stop hook event.

    Returns an action dict with `"kind"` in `{"skip", "flicker", "toast"}`.
    """
    conv_id = str(payload.get("conversationId") or "")
    last_user_input = str(payload.get("lastUserInput") or "")
    transcript_path = str(payload.get("transcriptPath") or "")
    term_reason = str(payload.get("terminationReason") or "")
    fully_idle = payload.get("fullyIdle", True)

    # (a) Paused waiting on background tasks/subagents -> skip.
    if fully_idle is False:
        return {"kind": "skip", "reason": "not_fully_idle", "conversation_id": conv_id}

    agy_dir = resolve_antigravity_data_dir(config)
    db_info = query_conversation_db_info(conv_id, agy_dir)

    # (b) Child subagent -> skip.
    if config.get("ignore_subagents", True):
        if db_info["parent_conversation_id"] or _is_subagent_by_regex(
            last_user_input, config
        ):
            return {"kind": "skip", "reason": "subagent", "conversation_id": conv_id}

    # (c) Scheduled automation rule match.
    rule = match_automation_rule(payload, config)
    if rule is not None:
        rule_name = str(rule.get("name") or "automation")
        cycles = int(rule.get("flicker_cycles") or config.get("flicker_cycles", 4))
        on_ms = int(rule.get("on_ms") or config.get("on_ms", 450))
        off_ms = int(rule.get("off_ms") or config.get("off_ms", 450))
        extend_on_input = bool(
            rule.get("extend_on_input", config.get("extend_on_input", True))
        )
        typing_grace_ms = int(
            rule.get("typing_grace_ms", config.get("typing_grace_ms", 2000))
        )
        post_typing_cycles = int(
            rule.get("post_typing_cycles", config.get("post_typing_cycles", 3))
        )
        max_duration_s = float(
            rule.get("max_duration_s", config.get("max_duration_s", 30.0))
        )
        backends = rule.get("backends", config.get("backends"))
        include_lock_leds = bool(
            rule.get("include_lock_leds", config.get("include_lock_leds", False))
        )

        if _is_failing_stop(payload):
            return {
                "kind": "flicker",
                "reason": "error",
                "rule": rule_name,
                "cycles": cycles,
                "on_ms": on_ms,
                "off_ms": off_ms,
                "extend_on_input": extend_on_input,
                "typing_grace_ms": typing_grace_ms,
                "post_typing_cycles": post_typing_cycles,
                "max_duration_s": max_duration_s,
                "backends": backends,
                "include_lock_leds": include_lock_leds,
                "conversation_id": conv_id,
            }

        has_work = db_info["child_count"] > 0 or transcript_has_subagent_call(
            transcript_path
        )
        if not has_work:
            return {
                "kind": "flicker",
                "reason": "idle",
                "rule": rule_name,
                "cycles": cycles,
                "on_ms": on_ms,
                "off_ms": off_ms,
                "extend_on_input": extend_on_input,
                "typing_grace_ms": typing_grace_ms,
                "post_typing_cycles": post_typing_cycles,
                "max_duration_s": max_duration_s,
                "backends": backends,
                "include_lock_leds": include_lock_leds,
                "conversation_id": conv_id,
            }

        if config.get("toast_on_active_automation", True):
            child_cnt = max(1, db_info["child_count"])
            plural = "task" if child_cnt == 1 else "tasks"
            return {
                "kind": "toast",
                "reason": "active_automation",
                "rule": rule_name,
                "title": f"Antigravity: {rule_name} completed",
                "body": f"Finished {child_cnt} {plural} in {_workspace_label(payload)}.",
                "silent": bool(config.get("toast_silent", False)),
                "conversation_id": conv_id,
            }
        return {
            "kind": "skip",
            "reason": "active_automation_toast_disabled",
            "rule": rule_name,
            "conversation_id": conv_id,
        }

    # (d) Normal interactive chat.
    if term_reason == "USER_CANCELED":
        return {"kind": "skip", "reason": "user_canceled", "conversation_id": conv_id}

    if config.get("toast_on_normal_chat", True):
        ws = _workspace_label(payload)
        status_text = (
            "stopped with an error" if _is_failing_stop(payload) else "finished"
        )
        title = f"Antigravity: {ws}"
        chat_title = db_info.get("title") or ""
        body = (
            f"{chat_title} — {status_text}."
            if chat_title
            else f"Turn {status_text}."
        )
        return {
            "kind": "toast",
            "reason": "normal_chat",
            "title": title,
            "body": body,
            "silent": bool(config.get("toast_silent", False)),
            "conversation_id": conv_id,
        }

    return {"kind": "skip", "reason": "normal_chat_toast_disabled", "conversation_id": conv_id}


def execute_action(action: dict[str, Any]) -> int:
    """Execute a routed action (`flicker` or `toast`)."""
    kind = action.get("kind")
    if kind == "flicker":
        from kbd_flash_notify.engine import flicker_all

        flicker_all(
            cycles=int(action.get("cycles", 4)),
            on_ms=int(action.get("on_ms", 450)),
            off_ms=int(action.get("off_ms", 450)),
            backends=action.get("backends"),
            include_lock_leds=bool(action.get("include_lock_leds", False)),
            reason=str(action.get("reason") or "idle"),
            extend_on_input=bool(action.get("extend_on_input", True)),
            typing_grace_ms=int(action.get("typing_grace_ms", 2000)),
            post_typing_cycles=int(action.get("post_typing_cycles", 3)),
            max_duration_s=float(action.get("max_duration_s", 30.0)),
        )
        return 0

    if kind == "toast":
        from kbd_flash_notify.toast import send_toast

        ok = send_toast(
            title=str(action.get("title") or "Antigravity"),
            body=str(action.get("body") or "Task completed."),
            silent=bool(action.get("silent", False)),
        )
        return 0 if ok else 1

    return 0


def spawn_detached_action(action: dict[str, Any]) -> bool:
    """Launch a detached child process to execute the routed action asynchronously."""
    if action.get("kind") not in ("flicker", "toast"):
        return False

    cmd = [
        sys.executable,
        "-m",
        "kbd_flash_notify.antigravity_hook",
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


def handle_stop_stdin(
    raw_stdin: str,
    *,
    config_path: Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Parse Stop hook stdin JSON, route it, and spawn detached action if needed."""
    config = load_config(config_path)
    payload: dict[str, Any] = {}
    if raw_stdin and raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError as exc:
            _append_log(config, f"warn: invalid stop-hook JSON: {exc}")
            return {"kind": "skip", "reason": "invalid_json"}

    if not payload:
        return {"kind": "skip", "reason": "empty_payload"}

    action = route_stop_event(payload, config)
    _append_log(
        config,
        f"conv={action.get('conversation_id', '')} kind={action.get('kind')} "
        f"reason={action.get('reason')} rule={action.get('rule', '-')}",
    )
    if not dry_run and action.get("kind") in ("flicker", "toast"):
        spawn_detached_action(action)
    return action


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Antigravity Stop-hook notification router."
    )
    parser.add_argument("--config", help="Path to kbd-flash-notify JSON config file.")
    parser.add_argument(
        "--execute-action",
        help="Internal detached worker entrypoint: execute a JSON action.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate routing decision without spawning flicker/toast.",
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
        handle_stop_stdin(raw, config_path=args.config, dry_run=args.dry_run)
    except Exception:
        # Never break Antigravity's Stop hook lifecycle.
        pass

    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
