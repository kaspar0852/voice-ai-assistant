from collections.abc import Collection
import random


class FillerPicker:
    """Plays every available acknowledgment once, in shuffled order, before any repeats."""

    def __init__(self, lines: Collection[str], rng: random.Random | None = None) -> None:
        self._lines = tuple(lines)
        self._rng = rng or random.Random()
        self._bag: list[str] = []
        self._last: str | None = None

    def pick(self, available: Collection[str]) -> str | None:
        ready = set(available)
        self._bag = [line for line in self._bag if line in ready]
        if not self._bag:
            fresh = [line for line in self._lines if line in ready]
            if not fresh:
                return None
            self._rng.shuffle(fresh)
            if len(fresh) > 1 and fresh[0] == self._last:
                fresh[0], fresh[-1] = fresh[-1], fresh[0]
            self._bag = fresh
        self._last = self._bag.pop(0)
        return self._last
