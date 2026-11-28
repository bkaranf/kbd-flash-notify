"""Backend registry with defensive imports for optional/sibling modules."""

from __future__ import annotations

import importlib
import inspect
import logging
from typing import Iterable

from kbd_flash_notify.backends.base import KeyboardBackend

logger = logging.getLogger(__name__)

# Ordered from direct-HID hardware -> local daemons/OS APIs -> universal fallback.
_BACKEND_MODULES: tuple[str, ...] = (
    "kbd_flash_notify.backends.logitech_g710",
    "kbd_flash_notify.backends.logitech_hidpp",
    "kbd_flash_notify.backends.qmk_via",
    "kbd_flash_notify.backends.openrgb",
    "kbd_flash_notify.backends.razer_chroma",
    "kbd_flash_notify.backends.steelseries",
    "kbd_flash_notify.backends.sysfs",
    "kbd_flash_notify.backends.lock_leds",
)


def _extract_backend_classes(module_name: str) -> list[type[KeyboardBackend]]:
    try:
        mod = importlib.import_module(module_name)
    except ImportError as exc:
        logger.debug("Backend module %s not available: %s", module_name, exc)
        return []
    except Exception as exc:  # pragma: no cover - defensive guard
        logger.warning("Failed importing backend module %s: %s", module_name, exc)
        return []

    found: list[type[KeyboardBackend]] = []
    for _, obj in inspect.getmembers(mod, inspect.isclass):
        if (
            issubclass(obj, KeyboardBackend)
            and obj is not KeyboardBackend
            and not inspect.isabstract(obj)
            and obj.__module__ == mod.__name__
        ):
            found.append(obj)
    return found


def get_registered_backend_classes() -> list[type[KeyboardBackend]]:
    """Return all available concrete ``KeyboardBackend`` subclasses."""
    classes: list[type[KeyboardBackend]] = []
    seen_names: set[str] = set()
    for mod_name in _BACKEND_MODULES:
        for cls in _extract_backend_classes(mod_name):
            bname = getattr(cls, "name", "") or cls.__name__
            if bname not in seen_names:
                seen_names.add(bname)
                classes.append(cls)
    return classes


def instantiate_backends(
    selected: Iterable[str] | None = None,
) -> list[KeyboardBackend]:
    """Instantiate all registered backends, optionally filtered by name."""
    selected_set: set[str] | None = None
    if selected is not None:
        selected_set = {s.strip().lower() for s in selected if s.strip()}

    instances: list[KeyboardBackend] = []
    for cls in get_registered_backend_classes():
        bname = (getattr(cls, "name", "") or cls.__name__).lower()
        if selected_set is not None and bname not in selected_set:
            continue
        try:
            instances.append(cls())
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.debug("Could not instantiate backend %s: %s", cls.__name__, exc)
    return instances


__all__ = [
    "KeyboardBackend",
    "get_registered_backend_classes",
    "instantiate_backends",
]
