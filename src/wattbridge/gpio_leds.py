"""Optional Raspberry Pi 4-LED GPIO status panel controller.

Drives 4 status LEDs on the 40-pin Raspberry Pi header (compatible with Pi Zero 2 W,
Pi 3, Pi 4, and Pi 5 via ``gpiozero`` + ``lgpio``) and gracefully no-ops on non-Pi
hosts (Windows, macOS, Linux desktops without GPIO).

Default BCM pinout (all clustered next to GND on Pin 9 / Pin 14):
  - Server  (Green):  GPIO 17 (Pin 11) — Solid ON while running, OFF when stopped
  - Trainer (Yellow): GPIO 27 (Pin 13) — Solid ON connected, Blink searching, OFF unpaired
  - HRM     (Red):    GPIO 22 (Pin 15) — Solid ON connected, Blink waiting, OFF unpaired
  - Zwift   (Blue):   GPIO 23 (Pin 16) — Solid ON paired, Blink waiting, OFF stopped
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Protocol

from wattbridge.config import GpioLedConfig

logger = logging.getLogger(__name__)

LED_NAMES: tuple[str, ...] = ("server", "trainer", "hrm", "zwift")


class LedOutput(Protocol):
    """Minimal LED interface matching ``gpiozero.LED``."""

    def on(self) -> None: ...
    def off(self) -> None: ...
    def close(self) -> None: ...


LedFactory = Callable[[int], LedOutput]


def _default_gpiozero_factory(bcm_pin: int) -> LedOutput:
    from gpiozero import LED  # type: ignore[import-not-found]

    return LED(bcm_pin)


def compute_led_modes(
    hub_snap: dict[str, Any],
    dircon_snap: dict[str, Any],
) -> dict[str, str]:
    """Compute target LED mode ('on' | 'blink' | 'off') for each of the 4 indicators."""
    devices = hub_snap.get("devices", [])

    def _role_mode(role: str) -> str:
        dev = next((d for d in devices if d.get("role") == role), None)
        if dev is None:
            return "off"
        st = dev.get("status")
        if st == "connected":
            return "on"
        if st in ("connecting", "searching", "disconnected"):
            return "blink"
        return "off"

    clients = dircon_snap.get("clients", [])
    if clients:
        zwift_mode = "on"
    elif dircon_snap.get("running"):
        zwift_mode = "blink"
    else:
        zwift_mode = "off"

    return {
        "server": "on",
        "trainer": _role_mode("trainer"),
        "hrm": _role_mode("hrm"),
        "zwift": zwift_mode,
    }


class GpioLedController:
    """Manages 4 Raspberry Pi GPIO status LEDs with 1 Hz blink support and clean shutdown."""

    def __init__(
        self,
        config: GpioLedConfig,
        *,
        led_factory: LedFactory | None = None,
    ) -> None:
        self.config = config
        self._led_factory = led_factory or _default_gpiozero_factory
        self._leds: dict[str, LedOutput] = {}
        self._blink_phase: bool = True
        self._testing: bool = False
        self._lock = asyncio.Lock()

        self.available: bool = False
        self.last_error: str | None = None
        self.modes: dict[str, str] = {name: "off" for name in LED_NAMES}

        if self.config.enabled:
            self._open_pins()

    def _pin_map(self) -> dict[str, int]:
        return {
            "server": self.config.server_pin,
            "trainer": self.config.trainer_pin,
            "hrm": self.config.hrm_pin,
            "zwift": self.config.zwift_pin,
        }

    def _open_pins(self) -> None:
        self._close_pins()
        if not self.config.enabled:
            self.last_error = None
            return

        pins = self._pin_map()
        if len(set(pins.values())) != len(pins):
            self.available = False
            self.last_error = "GPIO pins must be unique for all 4 LEDs"
            return

        opened: dict[str, LedOutput] = {}
        try:
            for name, pin in pins.items():
                led = self._led_factory(pin)
                led.off()
                opened[name] = led
            self._leds = opened
            self.available = True
            self.last_error = None
            logger.info(
                "GPIO status LEDs initialized (server=%d, trainer=%d, hrm=%d, zwift=%d)",
                pins["server"],
                pins["trainer"],
                pins["hrm"],
                pins["zwift"],
            )
        except Exception as exc:
            for led in opened.values():
                try:
                    led.off()
                    led.close()
                except Exception:
                    pass
            self._leds = {}
            self.available = False
            self.last_error = f"GPIO unavailable: {exc}"
            logger.info("GPIO status LEDs unavailable on this host (%s)", exc)

    def _close_pins(self) -> None:
        for led in self._leds.values():
            try:
                led.off()
                led.close()
            except Exception:
                pass
        self._leds = {}
        self.modes = {name: "off" for name in LED_NAMES}

    def update_config(self, config: GpioLedConfig) -> None:
        self.config = config
        self._open_pins()

    def _apply_outputs(self) -> None:
        if not self._leds:
            return
        for name, led in self._leds.items():
            mode = self.modes.get(name, "off")
            try:
                if mode == "on":
                    led.on()
                elif mode == "blink":
                    if self._blink_phase:
                        led.on()
                    else:
                        led.off()
                else:
                    led.off()
            except Exception as exc:
                self.last_error = f"GPIO write error on {name}: {exc}"

    def tick(self, hub_snap: dict[str, Any], dircon_snap: dict[str, Any]) -> None:
        """Advance blink phase and update all 4 LEDs from latest bridge snapshots."""
        if not self.config.enabled or not self._leds or self._testing:
            return
        self._blink_phase = not self._blink_phase
        self.modes = compute_led_modes(hub_snap, dircon_snap)
        self._apply_outputs()

    async def blink_test(self) -> None:
        """Run a quick sequential chase + all-on flash to verify breadboard wiring."""
        if not self.config.enabled:
            raise RuntimeError("Enable GPIO Status LEDs first before running Blink Test")
        if not self._leds:
            self._open_pins()
        if not self._leds:
            raise RuntimeError(self.last_error or "GPIO hardware is not available on this host")

        async with self._lock:
            self._testing = True
            try:
                for led in self._leds.values():
                    led.off()
                # Sequential chase across all 4 LEDs.
                for name in LED_NAMES:
                    self._leds[name].on()
                    await asyncio.sleep(0.35)
                    self._leds[name].off()
                # All-on confirmation flash.
                for led in self._leds.values():
                    led.on()
                await asyncio.sleep(0.6)
                for led in self._leds.values():
                    led.off()
            finally:
                self._testing = False
                self._apply_outputs()

    def close(self) -> None:
        """Turn all LEDs off and release GPIO pins cleanly."""
        self._close_pins()

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "available": self.available,
            "pins": self._pin_map(),
            "modes": dict(self.modes),
            "last_error": self.last_error,
        }
