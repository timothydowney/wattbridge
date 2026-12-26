"""Host power management helpers (prevent Windows idle sleep while bridging)."""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# Win32 SetThreadExecutionState flags
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


@contextmanager
def prevent_system_sleep(enabled: bool = True) -> Iterator[bool]:
    """Prevent OS idle sleep while WattBridge is running (Windows only; no-op elsewhere).

    Allows the display to turn off normally while keeping the CPU, Wi-Fi/Ethernet, and
    Bluetooth radios active. On laptops, closing the lid may still sleep unless Windows
    Power Options lid-close action is set to "Do nothing".

    Yields True if a sleep-prevention assertion was activated, False otherwise.
    """
    if not enabled or sys.platform != "win32":
        yield False
        return

    activated = False
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        res = kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        if res != 0:
            activated = True
            logger.info("Windows idle sleep prevention enabled while WattBridge is running")
        else:
            logger.warning("SetThreadExecutionState returned 0; system sleep prevention may not be active")
    except Exception as exc:
        logger.warning("Failed to enable Windows sleep prevention: %s", exc)

    try:
        yield activated
    finally:
        if activated:
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)  # type: ignore[attr-defined]
                logger.info("Windows idle sleep prevention released")
            except Exception:
                logger.debug("Ignoring error releasing SetThreadExecutionState", exc_info=True)
