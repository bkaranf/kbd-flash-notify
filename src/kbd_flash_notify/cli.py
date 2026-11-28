"""Command-line interface for ``kbd-flash`` / ``python -m kbd_flash_notify``."""

from __future__ import annotations

import argparse
import logging
from typing import Sequence

from kbd_flash_notify.backends import get_registered_backend_classes
from kbd_flash_notify.engine import (
    DEFAULT_MAX_DURATION_S,
    DEFAULT_OFF_MS,
    DEFAULT_ON_MS,
    DEFAULT_POST_TYPING_CYCLES,
    DEFAULT_TYPING_GRACE_MS,
    discover_all,
    flicker_all,
)


def _parse_backends(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out: list[str] = []
    for item in values:
        for part in item.split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kbd-flash",
        description="Flicker all connected keyboard backlights and restore their previous state.",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=4,
        help="Number of off/on flicker cycles (default: 4, min: 1).",
    )
    parser.add_argument(
        "--on-ms",
        type=int,
        default=DEFAULT_ON_MS,
        help=f"Duration in milliseconds for each lit/on pulse (default: {DEFAULT_ON_MS}).",
    )
    parser.add_argument(
        "--off-ms",
        type=int,
        default=DEFAULT_OFF_MS,
        help=f"Duration in milliseconds for each dark/off pulse (default: {DEFAULT_OFF_MS}).",
    )
    parser.add_argument(
        "--backends",
        action="append",
        default=None,
        help=(
            "Comma-separated or repeatable list of backend names to enable "
            "(e.g. --backends logitech-g710,logitech-hidpp,openrgb)."
        ),
    )
    parser.add_argument(
        "--include-lock-leds",
        action="store_true",
        help="Also blink the Scroll Lock LED fallback even when backlit keyboards are detected.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available backends and discovered keyboards, then exit without flickering.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run discovery without modifying any keyboard lights.",
    )
    parser.add_argument(
        "--reason",
        type=str,
        default="",
        help="Optional reason label for logging (e.g. idle, error, test).",
    )
    parser.add_argument(
        "--no-extend-on-input",
        action="store_true",
        help="Disable typing-aware flicker extension when user input is detected.",
    )
    parser.add_argument(
        "--typing-grace-ms",
        type=int,
        default=DEFAULT_TYPING_GRACE_MS,
        help=(
            "Quiet interval in milliseconds after last input before post-typing cycles "
            f"(default: {DEFAULT_TYPING_GRACE_MS})."
        ),
    )
    parser.add_argument(
        "--post-typing-cycles",
        type=int,
        default=DEFAULT_POST_TYPING_CYCLES,
        help=(
            "Number of full cycles to run after typing stops "
            f"(default: {DEFAULT_POST_TYPING_CYCLES})."
        ),
    )
    parser.add_argument(
        "--max-duration-s",
        type=float,
        default=DEFAULT_MAX_DURATION_S,
        help=(
            "Hard cap in seconds on total flicker duration when extending for typing "
            f"(default: {DEFAULT_MAX_DURATION_S})."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose diagnostic output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    if args.cycles < 1:
        parser.error("--cycles must be >= 1")
    if args.on_ms < 0 or args.off_ms < 0:
        parser.error("--on-ms and --off-ms must be >= 0")

    selected_backends = _parse_backends(args.backends)

    if args.list:
        registered = [cls.name for cls in get_registered_backend_classes()]
        print(f"Registered backends: {', '.join(registered) if registered else '(none)'}")
        devices = discover_all(
            backends=selected_backends,
            include_lock_leds=args.include_lock_leds,
        )
        if not devices:
            print("Discovered keyboards: (none)")
        else:
            print(f"Discovered keyboards ({len(devices)}):")
            for dev in devices:
                fb = " [fallback]" if dev.is_fallback else ""
                print(f"  - [{dev.backend}] {dev.name} ({dev.id}){fb}")
        return 0

    summary = flicker_all(
        cycles=args.cycles,
        on_ms=args.on_ms,
        off_ms=args.off_ms,
        backends=selected_backends,
        include_lock_leds=args.include_lock_leds,
        dry_run=args.dry_run,
        reason=args.reason,
        verbose=args.verbose,
        extend_on_input=not args.no_extend_on_input,
        typing_grace_ms=args.typing_grace_ms,
        post_typing_cycles=args.post_typing_cycles,
        max_duration_s=args.max_duration_s,
    )

    if summary.skipped_due_to_lock:
        if args.verbose:
            print("Skipped: another kbd-flash-notify instance holds the lock.")
        return 0

    if args.verbose or args.dry_run:
        if args.dry_run:
            mode = "dry-run"
        else:
            count = summary.cycles_completed or summary.cycles
            ext = " (extended for typing)" if summary.extended_for_input else ""
            mode = f"{count} cycle(s){ext}"
        reason_str = f" reason={args.reason}" if args.reason else ""
        print(
            f"kbd-flash ({mode}{reason_str}): "
            f"succeeded={len(summary.succeeded)}, failed={len(summary.failed)}"
        )
        for res in summary.results:
            status = "OK" if res.ok else f"FAIL ({res.error})"
            print(
                f"  - [{res.device.backend}] {res.device.name}: "
                f"{status}, restored={res.restored}"
            )

    if not summary.results:
        if args.verbose:
            print("No controllable keyboards found.")
        return 1

    return 0 if summary.any_succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
