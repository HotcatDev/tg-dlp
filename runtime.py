from __future__ import annotations

import threading


class RuntimeSettings:
    """Live process-wide defaults controlled by terminal commands."""

    def __init__(self, cookie_browser: str = "none"):
        self._lock = threading.RLock()
        self._cookie_browser = cookie_browser

    def set_cookie_browser(self, browser: str) -> None:
        with self._lock:
            self._cookie_browser = browser

    def get_cookie_browser(self) -> str:
        with self._lock:
            return self._cookie_browser
