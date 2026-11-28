"""Core multi-keyboard discovery, synchronization, and flicker engine."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from ctypes import wintypes
from typing import Any, Callable, Iterable

from kbd_flash_notify.backends import instantiate_backends
from kbd_flash_notify.backends.base import (
    DeviceFlickerResult,
    FlickerSummary,
    KeyboardBackend,
    KeyboardDevice,
)

logger = logging.getLogger(__name__)

DEFAULT_MUTEX_NAME = r"Local\KbdFlashNotifyMutex"
DEFAULT_ON_MS = 450
DEFAULT_OFF_MS = 450
DEFAULT_EXTEND_ON_INPUT = True
DEFAULT_TYPING_GRACE_MS = 1500
DEFAULT_POST_TYPING_CYCLES = 2
DEFAULT_MAX_DURATION_S = 15.0
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080

# Win32 Raw Input constants (keyboard-only, header-only, zero keylogging)
_WM_INPUT = 0x00FF
_WM_CLOSE = 0x0010
_WM_DESTROY = 0x0002
_RIDEV_INPUTSINK = 0x00000100
_RIDEV_REMOVE = 0x00000001
_RID_HEADER = 0x10000005
_RIM_TYPEKEYBOARD = 1
_HID_USAGE_PAGE_GENERIC = 0x01
_HID_USAGE_GENERIC_KEYBOARD = 0x06
_HWND_MESSAGE = ctypes.c_void_p(-3)

_LRESULT = ctypes.c_ssize_t
_WPARAM = ctypes.c_size_t
_LPARAM = ctypes.c_ssize_t


class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", _WPARAM),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", _WPARAM),
        ("lParam", _LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


def get_tick_count_ms() -> int:
    """Return current 32-bit monotonic tick counter in milliseconds."""
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetTickCount.argtypes = []
            kernel32.GetTickCount.restype = wintypes.DWORD
            return int(kernel32.GetTickCount()) & 0xFFFFFFFF
        except Exception:
            pass
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def _tick_delta_ms(now_tick: int, prev_tick: int) -> int:
    """Wrap-safe unsigned 32-bit tick difference in milliseconds."""
    return (int(now_tick) - int(prev_tick)) & 0xFFFFFFFF


class Win32KeyboardActivityMonitor:
    """Short-lived, keyboard-only physical activity monitor via Win32 Raw Input.

    Registers only HID Usage Page ``0x01`` / Usage ``0x06`` (keyboard) on a
    hidden ``HWND_MESSAGE`` window and reads ``RID_HEADER`` only — never reading
    key codes, scan codes, or virtual keys (zero keylogging), and completely
    ignoring mouse movement, clicks, scrolling, gamepads, and synthetic
    ``SendInput`` events (``hDevice == 0``).
    """

    def __init__(self, now_fn: Callable[[], int] = get_tick_count_ms) -> None:
        self._now_fn = now_fn
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._started: bool = False
        self._lock = threading.Lock()
        self._last_key_tick: int = 0  # 0 = no physical keypress observed yet

    @property
    def started(self) -> bool:
        return self._started

    def get_last_key_tick_ms(self) -> int | None:
        """Return ``None`` if monitor failed to start, ``0`` if no keypress yet,
        or the tick timestamp (ms) of the last physical keyboard event."""
        if not self._started:
            return None
        with self._lock:
            return self._last_key_tick

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread is not None:
            return self._started
        self._thread = threading.Thread(
            target=self._run_message_loop,
            name="kbd-flash-rawinput",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=1.0)
        return self._started

    def stop(self) -> None:
        if sys.platform == "win32" and self._hwnd:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostMessageW.argtypes = [
                    wintypes.HWND,
                    wintypes.UINT,
                    _WPARAM,
                    _LPARAM,
                ]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(self._hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._hwnd = 0
        self._started = False

    def __enter__(self) -> Win32KeyboardActivityMonitor:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _run_message_loop(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        WNDPROC = ctypes.WINFUNCTYPE(
            _LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM
        )

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            _WPARAM,
            _LPARAM,
        ]
        user32.DefWindowProcW.restype = _LRESULT
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.RegisterRawInputDevices.argtypes = [
            ctypes.POINTER(_RAWINPUTDEVICE),
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.RegisterRawInputDevices.restype = wintypes.BOOL
        user32.GetRawInputData.argtypes = [
            wintypes.HANDLE,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.UINT),
            wintypes.UINT,
        ]
        user32.GetRawInputData.restype = wintypes.UINT
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        header_size = ctypes.sizeof(_RAWINPUTHEADER)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_INPUT:
                hdr = _RAWINPUTHEADER()
                cb = wintypes.UINT(header_size)
                res = user32.GetRawInputData(
                    lparam,
                    _RID_HEADER,
                    ctypes.byref(hdr),
                    ctypes.byref(cb),
                    header_size,
                )
                if (
                    res != 0xFFFFFFFF
                    and hdr.dwType == _RIM_TYPEKEYBOARD
                    and hdr.hDevice
                ):
                    tick = int(self._now_fn()) & 0xFFFFFFFF
                    if tick == 0:
                        tick = 1
                    with self._lock:
                        self._last_key_tick = tick
                return 0
            if msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        wndproc_cb = WNDPROC(_wndproc)
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = f"KbdFlashRawInput_{threading.get_ident()}_{time.time_ns()}"

        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = ctypes.cast(wndproc_cb, ctypes.c_void_p)
        wc.hInstance = hinstance
        wc.lpszClassName = class_name

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            logger.debug("RegisterClassExW failed for keyboard activity monitor")
            self._ready.set()
            return

        hwnd = 0
        registered = False
        try:
            hwnd = user32.CreateWindowExW(
                0,
                class_name,
                "",
                0,
                0,
                0,
                0,
                0,
                _HWND_MESSAGE,
                None,
                hinstance,
                None,
            )
            if not hwnd:
                logger.debug("CreateWindowExW(HWND_MESSAGE) failed")
                self._ready.set()
                return

            rid = _RAWINPUTDEVICE(
                usUsagePage=_HID_USAGE_PAGE_GENERIC,
                usUsage=_HID_USAGE_GENERIC_KEYBOARD,
                dwFlags=_RIDEV_INPUTSINK,
                hwndTarget=hwnd,
            )
            if not user32.RegisterRawInputDevices(
                ctypes.byref(rid), 1, ctypes.sizeof(_RAWINPUTDEVICE)
            ):
                logger.debug("RegisterRawInputDevices failed")
                user32.DestroyWindow(hwnd)
                self._ready.set()
                return

            registered = True
            self._hwnd = int(hwnd)
            self._started = True
            self._ready.set()

            msg_struct = _MSG()
            while user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg_struct))
                user32.DispatchMessageW(ctypes.byref(msg_struct))
        except Exception as exc:
            logger.debug("Win32KeyboardActivityMonitor loop error: %s", exc)
            self._ready.set()
        finally:
            if registered:
                try:
                    rid_rm = _RAWINPUTDEVICE(
                        usUsagePage=_HID_USAGE_PAGE_GENERIC,
                        usUsage=_HID_USAGE_GENERIC_KEYBOARD,
                        dwFlags=_RIDEV_REMOVE,
                        hwndTarget=None,
                    )
                    user32.RegisterRawInputDevices(
                        ctypes.byref(rid_rm), 1, ctypes.sizeof(_RAWINPUTDEVICE)
                    )
                except Exception:
                    pass
            try:
                user32.UnregisterClassW(class_name, hinstance)
            except Exception:
                pass
            self._hwnd = 0
            self._started = False


class CrossProcessMutex:
    """Non-blocking (or bounded-wait) cross-process mutex.

    Uses Win32 ``CreateMutexW`` + ``WaitForSingleObject`` on Windows so
    simultaneous triggers never collide on exclusive HID handles.
    """

    def __init__(self, name: str = DEFAULT_MUTEX_NAME, wait_ms: int = 0) -> None:
        self.name = name
        self.wait_ms = max(0, int(wait_ms))
        self._handle: int | None = None
        self._acquired: bool = False
        self._lock_file: Any = None

    def acquire(self) -> bool:
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p,
                wintypes.BOOL,
                wintypes.LPCWSTR,
            ]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

            handle = kernel32.CreateMutexW(None, False, self.name)
            if not handle:
                logger.debug("CreateMutexW failed; proceeding without mutex")
                return True
            self._handle = int(handle)
            res = kernel32.WaitForSingleObject(handle, self.wait_ms)
            if res in (WAIT_OBJECT_0, WAIT_ABANDONED):
                self._acquired = True
                return True
            kernel32.CloseHandle(handle)
            self._handle = None
            return False

        # POSIX fallback using flock
        try:
            import fcntl
            import tempfile
            from pathlib import Path

            lock_path = Path(tempfile.gettempdir()) / "kbd-flash-notify.lock"
            fp = open(lock_path, "w", encoding="utf-8")
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fp.close()
                return False
            self._lock_file = fp
            self._acquired = True
            return True
        except Exception:
            return True

    def release(self) -> None:
        if sys.platform == "win32":
            if self._handle is not None:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                if self._acquired:
                    kernel32.ReleaseMutex(self._handle)
                kernel32.CloseHandle(self._handle)
                self._handle = None
                self._acquired = False
            return

        if self._lock_file is not None:
            try:
                import fcntl

                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None
            self._acquired = False

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _discover_targets(
    backend_list: list[KeyboardBackend],
    include_lock_leds: bool = False,
) -> list[tuple[KeyboardBackend, KeyboardDevice]]:
    """Discover keyboards across all backends in parallel."""
    primary: list[tuple[KeyboardBackend, KeyboardDevice]] = []
    fallbacks: list[tuple[KeyboardBackend, KeyboardDevice]] = []

    if not backend_list:
        return []

    def _probe(b: KeyboardBackend) -> tuple[KeyboardBackend, list[KeyboardDevice]]:
        try:
            return b, list(b.discover())
        except Exception as exc:
            logger.debug("Backend %s discovery raised: %s", b.name, exc)
            return b, []

    max_workers = min(8, len(backend_list))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_probe, b) for b in backend_list]
        for fut in as_completed(futures):
            backend, devs = fut.result()
            for dev in devs:
                if dev.is_fallback or backend.is_fallback:
                    fallbacks.append((backend, dev))
                else:
                    primary.append((backend, dev))

    if primary:
        return primary + fallbacks if include_lock_leds else primary
    return fallbacks


def discover_all(
    backends: Iterable[str] | None = None,
    include_lock_leds: bool = False,
    *,
    backend_instances: list[KeyboardBackend] | None = None,
) -> list[KeyboardDevice]:
    """Return all keyboards that would be targeted by ``flicker_all``."""
    owned = backend_instances is None
    instances = list(backend_instances) if backend_instances is not None else instantiate_backends(backends)
    try:
        pairs = _discover_targets(instances, include_lock_leds=include_lock_leds)
        return [dev for _, dev in pairs]
    finally:
        if owned:
            for b in instances:
                try:
                    b.close()
                except Exception:
                    pass


def flicker_all(
    cycles: int = 4,
    on_ms: int = DEFAULT_ON_MS,
    off_ms: int = DEFAULT_OFF_MS,
    backends: Iterable[str] | None = None,
    include_lock_leds: bool = False,
    dry_run: bool = False,
    reason: str = "",
    verbose: bool = False,
    *,
    extend_on_input: bool = DEFAULT_EXTEND_ON_INPUT,
    typing_grace_ms: int = DEFAULT_TYPING_GRACE_MS,
    post_typing_cycles: int = DEFAULT_POST_TYPING_CYCLES,
    max_duration_s: float = DEFAULT_MAX_DURATION_S,
    input_tick_fn: Callable[[], int | None] | None = None,
    now_tick_fn: Callable[[], int] | None = None,
    mutex_wait_ms: int = 0,
    mutex: CrossProcessMutex | None = None,
    backend_instances: list[KeyboardBackend] | None = None,
) -> FlickerSummary:
    """Discover and concurrently flicker all connected keyboards, restoring prior state.

    Args:
        cycles: Minimum number of off/on pulse cycles (must be >= 1, default 4).
        on_ms: Duration in milliseconds of each bright/on phase.
        off_ms: Duration in milliseconds of each dark/off phase.
        backends: Optional iterable of backend names to restrict discovery to.
        include_lock_leds: Include the Scroll Lock fallback even when backlit keyboards exist.
        dry_run: Discover keyboards without toggling any lights.
        reason: Optional human-readable trigger reason (e.g. ``idle``, ``error``, ``test``).
        verbose: Enable debug logging for this call.
        extend_on_input: Extend flickering if user input occurs during the alert.
        typing_grace_ms: Quiet interval (ms) after last input before post-typing tail begins.
        post_typing_cycles: Number of full flicker cycles to run after typing stops.
        max_duration_s: Hard safety cap (seconds) on total flicker duration when extending.
        input_tick_fn: Optional callable returning last-input tick ms (for testing).
        now_tick_fn: Optional callable returning current tick ms (for testing).
        mutex_wait_ms: Milliseconds to wait for the cross-process mutex (0 = skip if busy).
        mutex: Optional custom mutex object (for testing).
        backend_instances: Optional pre-instantiated backends (for testing).
    """
    if cycles < 1:
        raise ValueError(f"cycles must be >= 1, got {cycles}")
    if on_ms < 0 or off_ms < 0:
        raise ValueError("on_ms and off_ms must be >= 0")
    if typing_grace_ms < 0 or post_typing_cycles < 0 or max_duration_s < 0:
        raise ValueError("typing_grace_ms, post_typing_cycles, and max_duration_s must be >= 0")

    if verbose:
        logger.setLevel(logging.DEBUG)

    lock = mutex if mutex is not None else CrossProcessMutex(wait_ms=mutex_wait_ms)
    if not lock.acquire():
        logger.info("Another kbd-flash-notify instance is active; skipping.")
        return FlickerSummary(
            cycles=cycles,
            results=[],
            skipped_due_to_lock=True,
            cycles_completed=0,
            extended_for_input=False,
        )

    owned_backends = backend_instances is None
    instances = (
        list(backend_instances)
        if backend_instances is not None
        else instantiate_backends(backends)
    )

    try:
        targets = _discover_targets(instances, include_lock_leds=include_lock_leds)
        if reason:
            logger.debug("Trigger reason=%s, discovered %d keyboard(s)", reason, len(targets))

        if not targets:
            return FlickerSummary(
                cycles=cycles,
                results=[],
                skipped_due_to_lock=False,
                cycles_completed=0,
                extended_for_input=False,
            )

        if dry_run:
            results = [
                DeviceFlickerResult(device=dev, ok=True, restored=True, error=None)
                for _, dev in targets
            ]
            return FlickerSummary(
                cycles=cycles,
                results=results,
                skipped_due_to_lock=False,
                cycles_completed=0,
                extended_for_input=False,
            )

        now_fn = now_tick_fn if now_tick_fn is not None else get_tick_count_ms
        kb_monitor: Win32KeyboardActivityMonitor | None = None
        if input_tick_fn is not None:
            in_fn = input_tick_fn
        elif extend_on_input:
            kb_monitor = Win32KeyboardActivityMonitor(now_fn=now_fn)
            kb_monitor.start()
            in_fn = kb_monitor.get_last_key_tick_ms
        else:
            in_fn = lambda: None
        on_sec = on_ms / 1000.0
        off_sec = off_ms / 1000.0

        # Per-device tracking
        snapshotted: list[tuple[KeyboardBackend, KeyboardDevice, Any]] = []
        active: list[tuple[KeyboardBackend, KeyboardDevice]] = []
        errors: dict[str, str] = {}
        restored_map: dict[str, bool] = {}

        cycles_completed = 0
        extended_for_input = False

        try:
            with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                # 1. Snapshot all devices concurrently
                snap_futs = {
                    pool.submit(b.snapshot, d): (b, d) for b, d in targets
                }
                for fut, (b, d) in snap_futs.items():
                    try:
                        st = fut.result()
                        snapshotted.append((b, d, st))
                        active.append((b, d))
                    except Exception as exc:
                        errors[d.id] = f"snapshot failed: {exc}"
                        restored_map[d.id] = False

                # 2. Synchronized lockstep flicker loop across all active devices
                baseline_input = in_fn() if extend_on_input else None
                start_tick = now_fn()
                saw_input = False
                post_remaining: int | None = None

                try:
                    while active:
                        for phase_on, sleep_sec in ((False, off_sec), (True, on_sec)):
                            if not active:
                                break
                            phase_futs = {
                                pool.submit(b.set_level, d, phase_on): (b, d)
                                for b, d in active
                            }
                            still_active: list[tuple[KeyboardBackend, KeyboardDevice]] = []
                            for fut, (b, d) in phase_futs.items():
                                try:
                                    fut.result()
                                    still_active.append((b, d))
                                except Exception as exc:
                                    errors[d.id] = f"flicker failed: {exc}"
                            active = still_active
                            if active and sleep_sec > 0:
                                time.sleep(sleep_sec)

                        if not active:
                            break

                        cycles_completed += 1

                        # Check whether physical keyboard input occurred during flicker
                        cur_input: int | None = None
                        if extend_on_input and baseline_input is not None:
                            cur_input = in_fn()
                            if cur_input is not None and cur_input != baseline_input:
                                saw_input = True

                        # Always complete at least the requested baseline cycles
                        if cycles_completed < cycles:
                            continue

                        if not extend_on_input or not saw_input:
                            break

                        elapsed_s = _tick_delta_ms(now_fn(), start_tick) / 1000.0
                        if max_duration_s > 0 and elapsed_s >= max_duration_s:
                            logger.debug(
                                "Reached max_duration_s=%.1fs after %d cycles; stopping.",
                                max_duration_s,
                                cycles_completed,
                            )
                            break

                        idle_ms = (
                            _tick_delta_ms(now_fn(), cur_input)
                            if cur_input is not None
                            else typing_grace_ms
                        )
                        if idle_ms < typing_grace_ms:
                            # User is still actively typing (or within quiet grace): reset tail
                            post_remaining = post_typing_cycles
                            extended_for_input = True
                            continue

                        # User has been quiet for >= typing_grace_ms: count down post-typing tail
                        if post_remaining is None:
                            post_remaining = post_typing_cycles
                        if post_remaining > 0:
                            post_remaining -= 1
                            extended_for_input = True
                            continue
                        break
                finally:
                    # 3. Restore every snapshotted device concurrently
                    restore_futs = {
                        pool.submit(b.restore, d, st): (b, d)
                        for b, d, st in snapshotted
                    }
                    for fut, (_, d) in restore_futs.items():
                        try:
                            fut.result()
                            restored_map[d.id] = True
                        except Exception as restore_exc:
                            restored_map[d.id] = False
                            prev = errors.get(d.id)
                            if prev:
                                errors[d.id] = f"{prev}; restore failed: {restore_exc}"
                            else:
                                errors[d.id] = f"restore failed: {restore_exc}"
        finally:
            if kb_monitor is not None:
                kb_monitor.stop()

        results = [
            DeviceFlickerResult(
                device=d,
                ok=(d.id not in errors),
                restored=restored_map.get(d.id, False),
                error=errors.get(d.id),
            )
            for _, d in targets
        ]
        return FlickerSummary(
            cycles=cycles,
            results=results,
            skipped_due_to_lock=False,
            cycles_completed=cycles_completed,
            extended_for_input=extended_for_input,
        )
    finally:
        if owned_backends:
            for b in instances:
                try:
                    b.close()
                except Exception:
                    pass
        lock.release()
