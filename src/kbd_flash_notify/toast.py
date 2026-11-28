"""Zero-dependency native Windows toast notifications via PowerShell WinRT."""

from __future__ import annotations

import argparse
import base64
import re
import subprocess
import sys
from xml.sax.saxutils import escape as _xml_escape

# Windows PowerShell built-in AppUserModelID. Using a distinct AppID ensures
# active-task notifications still display when electron.app.Antigravity is
# disabled in Windows Notification Settings.
POWERSHELL_APP_ID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)

CREATE_NO_WINDOW = 0x08000000
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_text(text: str, max_len: int) -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", text or "")
    cleaned = " ".join(cleaned.splitlines()).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "\u2026"
    return cleaned


def build_toast_xml(title: str, body: str, *, silent: bool = False) -> str:
    """Build a safely escaped Windows ToastGeneric XML payload."""
    safe_title = _xml_escape(_sanitize_text(title, 120), {'"': "&quot;", "'": "&apos;"})
    safe_body = _xml_escape(_sanitize_text(body, 300), {'"': "&quot;", "'": "&apos;"})
    audio_tag = (
        '<audio silent="true"/>'
        if silent
        else '<audio src="ms-winsoundevent:Notification.Default"/>'
    )
    return (
        "<toast>"
        "<visual>"
        '<binding template="ToastGeneric">'
        f"<text>{safe_title}</text>"
        f"<text>{safe_body}</text>"
        "</binding>"
        "</visual>"
        f"{audio_tag}"
        "</toast>"
    )


def _encode_ps_command(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def send_toast(
    title: str,
    body: str,
    *,
    silent: bool = False,
    app_id: str = POWERSHELL_APP_ID,
    timeout: float = 10.0,
) -> bool:
    """Display a native Windows toast notification.

    Returns True if the toast was submitted cleanly, False on non-Windows OSes
    or if PowerShell/WinRT invocation fails. Never raises.
    """
    if sys.platform != "win32":
        return False

    xml_payload = build_toast_xml(title, body, silent=silent)
    xml_b64 = base64.b64encode(xml_payload.encode("utf-8")).decode("ascii")
    app_id_b64 = base64.b64encode(app_id.encode("utf-8")).decode("ascii")

    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] | Out-Null\n"
        f"$xmlStr = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))\n"
        f"$appId = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{app_id_b64}'))\n"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        "$xml.LoadXml($xmlStr)\n"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)\n"
        "$notifier.Show($toast)\n"
    )
    encoded = _encode_ps_command(ps_script)

    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-EncodedCommand",
                encoded,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a native Windows toast notification.")
    parser.add_argument("--title", required=True, help="Toast title text.")
    parser.add_argument("--body", default="", help="Toast body text.")
    parser.add_argument("--silent", action="store_true", help="Suppress toast notification sound.")
    parser.add_argument("--app-id", default=POWERSHELL_APP_ID, help="Windows AppUserModelID.")
    args = parser.parse_args(argv)
    ok = send_toast(args.title, args.body, silent=args.silent, app_id=args.app_id)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
