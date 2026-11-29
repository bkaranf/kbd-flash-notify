# kbd-flash-notify

**Zero-dependency, MIT-licensed universal keyboard backlight flasher & Antigravity idle-automation notifier.**

`kbd-flash-notify` discovers all connected backlit/RGB keyboards across multiple hardware protocols and local lighting daemons, flickers them **in sync** for visual alerts (e.g., idle/failing AI agent automations, CI builds, long-running scripts), and **always restores their exact previous lighting state** in `try...finally`.

- **Zero required runtime dependencies** — pure Python 3.10+ standard library + Win32 `ctypes`.
- **Works out-of-the-box without RGB bloatware** — direct Win32 HID support for Logitech G710/G710+, Logitech HID++ 2.0 (`0x1982` `BACKLIGHT2` over BLE/Bolt/Unifying), and QMK/VIA keyboards.
- **Auto-detects local RGB daemons** — clean-room MIT clients for OpenRGB SDK, Razer Chroma REST, and SteelSeries GameSense.
- **Universal fallback** — automatically blinks the Scroll Lock LED if no backlit keyboard is found (and restores its exact toggle state).
- **Antigravity smart notification router** — silence noisy idle-automation toasts while keeping native Windows toasts for active completions & normal chats.

---

## Supported Keyboards & Backends

| Backend Name | Devices Covered | Connection / Protocol | Requires Daemon? |
| :--- | :--- | :--- | :--- |
| `logitech-g710` | Logitech G710 / G710+ (`046D:C24D`) | Direct Win32 HID Feature Report `0x08` (dual-zone WASD + main) | No |
| `logitech-hidpp` | Logitech MX Keys, MX Keys S, MX Mechanical, Craft, etc. | Direct Win32 HID++ 2.0 `0x1982` (`BACKLIGHT2`) over BLE, Logi Bolt (`C548`), Unifying (`C52B`) | No |
| `qmk-via` | QMK / VIA keyboards (Keychron, NuPhy, custom boards) | Direct Win32 Raw HID (`UP=0xFF60, U=0x61`, VIA `0x07`/`0x08`) | No |
| `openrgb` | 100s of Corsair, Logitech, Razer, ASUS, MSI, HyperX, Wooting boards | Clean-room MIT TCP client (`127.0.0.1:6742`) | OpenRGB SDK Server |
| `razer-chroma` | Razer Chroma keyboards | Local HTTP REST (`localhost:54235/razer/chromasdk`) | Razer Synapse (Chroma Connect) |
| `steelseries` | SteelSeries Apex & GameSense keyboards | Local HTTP REST (`coreProps.json`) | SteelSeries GG / Engine |
| `sysfs` | Linux laptops & kernel-supported HID backlights | `/sys/class/leds/*kbd_backlight*` | No |
| `lock-leds` | **Any keyboard** (automatic fallback if 0 backlit boards found) | Win32 `SendInput` Scroll Lock toggle with exact state restore | No |

> **Logitech MX Keys / MX Keys S note:** `logitech-hidpp` pulses between maximum brightness (`7`) and the dimmest non-zero level (`1`) rather than turning the backlight completely off, so it never kills the keyboard's backlight wake timer. On battery power, Logitech firmware gates LED wake-up on hand proximity or USB-C power; once awake (or plugged into USB-C), the brightness pulse is immediately visible.

---

## Quick Start

### Install

```bash
git clone https://github.com/bkaranf/kbd-flash-notify.git
cd kbd-flash-notify
pip install -e .
```

Or run directly from source with zero installation:

```bash
PYTHONPATH=src python -m kbd_flash_notify --list
```

### CLI Usage

```bash
# List registered backends and discovered keyboards (no light changes)
kbd-flash --list

# Flicker all connected keyboards 4 times (default) and restore prior state
kbd-flash

# Custom pulse count and timing
kbd-flash --cycles 5 --on-ms 250 --off-ms 250 --verbose

# Target specific backends only
kbd-flash --backends logitech-g710,logitech-hidpp,openrgb

# Also blink Scroll Lock LED alongside backlit keyboards
kbd-flash --include-lock-leds

# Test discovery without mutating keyboard lights
kbd-flash --dry-run --verbose --reason test
```

### CLI Reference (`kbd-flash` / `python -m kbd_flash_notify`)

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--cycles N` | `4` | Number of off/on pulse cycles (minimum `1`). |
| `--on-ms MS` | `450` | Duration in milliseconds of each lit/on pulse. |
| `--off-ms MS` | `450` | Duration in milliseconds of each dark/off pulse. |
| `--backends LIST` | *(all)* | Comma-separated or repeatable backend names to restrict discovery to. |
| `--include-lock-leds` | `false` | Also blink the Scroll Lock fallback even when backlit keyboards exist. |
| `--list` | `false` | Print registered backends and discovered keyboards, then exit. |
| `--dry-run` | `false` | Run discovery without toggling any keyboard lights. |
| `--reason TEXT` | `""` | Optional trigger label for verbose logging (e.g. `idle`, `error`, `test`). |
| `--no-extend-on-input` | `false` | Disable typing-aware flicker extension when physical keyboard typing occurs mid-alert. |
| `--typing-grace-ms MS` | `1500` | Quiet interval after last physical keypress before post-typing cycles begin. |
| `--post-typing-cycles N` | `2` | Full flicker cycles to run after typing stops (so alerts are never missed mid-typing). |
| `--max-duration-s SEC` | `15.0` | Hard safety cap in seconds on total flicker duration when extending for typing. |
| `--verbose` | `false` | Print diagnostic and per-device restoration output. |

> **Typing-aware flicker extension (Windows):** Uses a short-lived Win32 Raw Input keyboard-only monitor (`RID_HEADER` only — never reads key codes/scan codes, zero keylogging, and completely ignores mouse movement, clicks, scrolling, and gamepads). If you are actively typing on a physical keyboard when an alert starts, all keyboards stay in sync through your typing + a `1500ms` quiet grace + `2` unmistakable post-typing cycles (capped at `15.0s`), then restore their exact prior state.

---

## Architecture

```mermaid
flowchart TD
    CLI["CLI (kbd-flash) / Python API / Antigravity Stop Hook"] --> Mutex["Cross-Process Mutex (Local\\KbdFlashNotifyMutex)"]
    Mutex --> Discover["Parallel Discovery (ThreadPoolExecutor)"]
    Discover --> T1["Tier 1: Direct HID (logitech-g710, logitech-hidpp, qmk-via)"]
    Discover --> T2["Tier 2: Local APIs / OS (openrgb, razer-chroma, steelseries, sysfs)"]
    Discover --> T3["Tier 3: Fallback (lock-leds, auto-engaged if 0 backlit boards)"]
    T1 & T2 & T3 --> Sync["Synchronized Barrier Flicker (snapshot -> N cycles -> try/finally restore)"]
```

---

## Antigravity Smart Notification Routing (Windows)

When running scheduled background automations in Google Antigravity, idle ticks can spam Windows toast notifications and sounds. `kbd-flash-notify` includes a fast (`<200ms`), non-blocking `Stop` hook router (`agy-notify-router` / `python -m kbd_flash_notify.antigravity_hook`) that:

- **Paused runs (`fullyIdle: false`)** → skipped.
- **Worker subagents** (child of another conversation or matching `ignore_subagent_regex`) → skipped.
- **Matched automation rule + Error (`ERROR`, `MAX_*`, or non-empty `error`)** → detached keyboard flicker (`reason="error"`), no toast.
- **Matched automation rule + Idle (0 child subagents & no `invoke_subagent` in transcript)** → detached keyboard flicker (`reason="idle"`), no toast.
- **Matched automation rule + Active work** → detached native Windows toast (optional), no flicker.
- **Normal interactive chat** → detached native Windows toast (optional), no flicker.

### Setup Steps

1. **Create a starter config** (or copy [`examples/antigravity-config.example.json`](examples/antigravity-config.example.json) to `~/.gemini/config/kbd-flash-notify.json`):
   ```bash
   python -m kbd_flash_notify.setup_windows --init-config
   ```
2. **Install the global Antigravity `Stop` hook** (atomically updates `~/.gemini/config/hooks.json` while preserving existing hooks):
   ```bash
   python -m kbd_flash_notify.setup_windows --install-hook
   ```
3. **Silence Antigravity's built-in Windows notifications** (so only our smart router emits toasts via PowerShell's AppUserModelID):
   ```bash
   python -m kbd_flash_notify.setup_windows --disable-agy-notifications
   python -m kbd_flash_notify.setup_windows --status
   ```
   > **Note on Windows `WpnUserService` caching:** Windows caches per-app toast flags (`s:toast`) in `wpndatabase.db`. If `--status` reports `needs_windows_settings_toggle: true`, run:
   > ```bash
   > python -m kbd_flash_notify.setup_windows --open-settings
   > ```
   > and toggle **Antigravity** Off once in **Settings → System → Notifications** for immediate effect.

### Router Config Schema (`~/.gemini/config/kbd-flash-notify.json`)

```json
{
  "automation_rules": [
    {
      "name": "my-scheduled-dispatcher",
      "prompt_regex": "^You are the scheduled dispatcher\\.",
      "workspace_regex": "my-automation-repo",
      "ignore_subagent_regex": "^You are a worker subagent\\b",
      "idle_mode": "no_children_or_error",
      "flicker_cycles": 4,
      "on_ms": 450,
      "off_ms": 450,
      "extend_on_input": true,
      "typing_grace_ms": 1500,
      "post_typing_cycles": 2,
      "max_duration_s": 15.0
    }
  ],
  "toast_on_active_automation": true,
  "toast_on_normal_chat": true,
  "toast_silent": false,
  "ignore_subagents": true,
  "ignore_subagent_regex": "",
  "flicker_cycles": 4,
  "on_ms": 450,
  "off_ms": 450,
  "extend_on_input": true,
  "typing_grace_ms": 1500,
  "post_typing_cycles": 2,
  "max_duration_s": 15.0,
  "include_lock_leds": false,
  "backends": null,
  "antigravity_data_dir": "",
  "log_file": ""
}
```

Override the config path via `--config <path>` or the `KBD_FLASH_NOTIFY_CONFIG` environment variable.

---

## Claude Code Integration (`Stop` & `Notification` Hooks)

`kbd-flash-notify` also includes a lightweight, non-blocking Claude Code hook adapter (`claude-kbd-flash-hook` / `python -m kbd_flash_notify.claude_hook`) that flashes connected keyboards when Claude finishes a turn (`Stop`) or needs your attention (`Notification`: `permission_prompt`, `elicitation_dialog`, `idle_prompt`) — without modifying or disabling Claude Code's built-in notifications.

Add to `~/.claude/settings.json` (merge under `"hooks"`):

```json
{
  "hooks": {
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "python -m kbd_flash_notify.claude_hook --event Stop",
            "async": true,
            "timeout": 10
          }
        ]
      }
    ],
    "Notification": [
      {
        "matcher": "permission_prompt|elicitation_dialog|idle_prompt",
        "hooks": [
          {
            "type": "command",
            "command": "python -m kbd_flash_notify.claude_hook --event Notification",
            "async": true,
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

Optional config can be placed at `~/.claude/kbd-flash-notify.json` (see [`examples/claude-config.example.json`](examples/claude-config.example.json)) or overridden via `--config <path>` / `CLAUDE_KBD_FLASH_CONFIG`.

---

## Adding a Keyboard Backend

Subclass `KeyboardBackend` in `src/kbd_flash_notify/backends/` and add its module path to `_BACKEND_MODULES` in `src/kbd_flash_notify/backends/__init__.py`:

```python
from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice


class MyKeyboardBackend(KeyboardBackend):
    name = "my-keyboard"
    is_fallback = False

    def discover(self) -> list[KeyboardDevice]:
        # Must never raise when hardware or daemons are absent.
        ...

    def snapshot(self, device: KeyboardDevice):
        # Return opaque state needed to restore the device later.
        ...

    def set_level(self, device: KeyboardDevice, on: bool, level: float | None = None) -> None:
        # Pulse the keyboard dark (on=False) or bright (on=True).
        ...

    def restore(self, device: KeyboardDevice, state) -> None:
        # Restore exact pre-flicker lighting state.
        ...
```

---

## License

Licensed under the **[MIT License](LICENSE)**.

All hardware and network protocol implementations (Logitech G710+, Logitech HID++ 2.0 `0x1982`, QMK/VIA Raw HID, OpenRGB SDK TCP wire protocol, Razer Chroma REST, SteelSeries GameSense REST) are **clean-room MIT implementations** using only the Python standard library — with zero GPL or proprietary SDK dependencies bundled.
