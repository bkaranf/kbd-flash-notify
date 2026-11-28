"""Core multi-keyboard discovery, synchronization, and flicker engine."""

from __future__ import annotations

import ctypes
import logging
import sys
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
DEFAULT_TYPING_GRACE_MS = 2000
DEFAULT_POST_TYPING_CYCLES = 3
DEFAULT_MAX_DURATION_S = 30.0
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


def get_last_input_tick_ms() -> int | None:
    """Return Windows ``GetLastInputInfo`` tick timestamp (ms), or ``None`` on non-Windows.

    Privacy-safe: only queries the OS idle timestamp (no keylogging, no hooks).
    """
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = wintypes.BOOL
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        return int(lii.dwTime) & 0xFFFFFFFF
    except Exception:
        return None


def get_tick_count_ms() -> int:
    """Return current 32-bit tick counter in ms (matches ``GetLastInputInfo`` on Windows)."""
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

        in_fn = input_tick_fn if input_tick_fn is not None else get_last_input_tick_ms
        now_fn = now_tick_fn if now_tick_fn is not None else get_tick_count_ms
        on_sec = on_ms / 1000.0
        off_sec = off_ms / 1000.0

        # Per-device tracking
        snapshotted: list[tuple[KeyboardBackend, KeyboardDevice, Any]] = []
        active: list[tuple[KeyboardBackend, KeyboardDevice]] = []
        errors: dict[str, str] = {}
        restored_map: dict[str, bool] = {}

        cycles_completed = 0
        extended_for_input = False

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

                    # Check whether user input occurred during flicker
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
                        # User is still typing (or within quiet grace): reset post-typing tail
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
