"""Shared scan-thread loop for the polled input backends (keypad, encoder,
joystick): a transient GPIO/I2C error must not end the thread, because
nothing restarts it and the device would then ignore that input until the
whole controller is restarted."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

ERROR_BACKOFF_S = 1.0


def run_scan_loop(
    stop: threading.Event,
    scan: Callable[[], None],
    interval: float,
    label: str,
    on_error: Optional[Callable[[], None]] = None,
) -> None:
    failing = False
    while not stop.is_set():
        try:
            scan()
        except (OSError, RuntimeError):
            # Logged once per outage, not once per retry.
            if not failing:
                logger.warning("%s scan failed, retrying every %.0f s", label, ERROR_BACKOFF_S, exc_info=True)
                failing = True
            if on_error is not None:
                on_error()
            stop.wait(ERROR_BACKOFF_S)
            continue
        if failing:
            logger.info("%s scan recovered", label)
            failing = False
        time.sleep(interval)
