"""Bounded recovery settings for the existing Azure transport."""

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from random import uniform
from threading import Lock
from time import monotonic


def setting(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if low <= value <= high else default


def retry_delay(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return max(0, int(retry_after))
        except ValueError:
            try:
                when = parsedate_to_datetime(retry_after)
                return max(0, (when - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return uniform(0.15, 0.35) * 2 ** attempt


@dataclass
class Circuit:
    failures: int = 0
    open_until: float = 0
    probing: bool = False


class Circuits:
    def __init__(self) -> None:
        self.states: dict[tuple[str, str], Circuit] = {}
        self.lock = Lock()

    def allow(self, key: tuple[str, str]) -> bool:
        with self.lock:
            state = self.states.get(key)
            if state is None or not state.open_until:
                return True
            if state.open_until > monotonic() or state.probing:
                return False
            state.probing = True
            return True

    def record(self, key: tuple[str, str], *, failed: bool) -> str | None:
        threshold = setting("BRIEFREADY_MODEL_CIRCUIT_THRESHOLD", 5, 1, 100)
        cooldown = setting("BRIEFREADY_MODEL_CIRCUIT_COOLDOWN_SECONDS", 30, 1, 600)
        with self.lock:
            state = self.states.get(key)
            if not failed:
                self.states.pop(key, None)
                return "circuit_recovered" if state and state.open_until else None
            if state is None:
                state = self.states[key] = Circuit()
            state.failures += 1
            if state.probing or state.failures >= threshold:
                state.probing = False
                state.open_until = monotonic() + cooldown
                return "circuit_opened"
            return None


circuits = Circuits()
