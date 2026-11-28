"""Base abstractions and result dataclasses for keyboard lighting backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class KeyboardDevice:
    """Represents a single controllable keyboard discovered by a backend."""

    backend: str
    id: str
    name: str
    supports_brightness: bool = True
    is_fallback: bool = False


@dataclass
class DeviceFlickerResult:
    """Outcome of flickering a single keyboard device."""

    device: KeyboardDevice
    ok: bool
    restored: bool
    error: str | None = None


@dataclass
class FlickerSummary:
    """Aggregated outcome of a ``flicker_all`` invocation."""

    cycles: int
    results: list[DeviceFlickerResult] = field(default_factory=list)
    skipped_due_to_lock: bool = False
    cycles_completed: int = 0
    extended_for_input: bool = False

    @property
    def succeeded(self) -> list[DeviceFlickerResult]:
        return [r for r in self.results if r.ok]

    @property
    def failed(self) -> list[DeviceFlickerResult]:
        return [r for r in self.results if not r.ok]

    @property
    def any_succeeded(self) -> bool:
        return any(r.ok for r in self.results)


class KeyboardBackend(ABC):
    """Abstract base class implemented by every keyboard lighting backend.

    Implementations MUST be defensive: ``discover()`` must never raise when
    hardware, drivers, or background daemons are absent, and ``restore()``
    should make a best effort to return the device to its pre-flicker state.
    """

    name: str = ""
    is_fallback: bool = False

    @abstractmethod
    def discover(self) -> list[KeyboardDevice]:
        """Return all controllable keyboards managed by this backend."""

    @abstractmethod
    def snapshot(self, device: KeyboardDevice) -> Any:
        """Capture and return the current lighting state of ``device``."""

    @abstractmethod
    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        """Set the lighting state of ``device`` during a flicker pulse.

        Args:
            device: Target keyboard returned by ``discover()``.
            on: ``True`` for the lit/bright pulse phase, ``False`` for dark/off.
            level: Optional normalized brightness ``0.0..1.0`` override.
        """

    @abstractmethod
    def restore(self, device: KeyboardDevice, state: Any) -> None:
        """Restore ``device`` to the state previously returned by ``snapshot()``."""

    def close(self) -> None:
        """Release any open handles, sockets, or SDK sessions."""
        return None
