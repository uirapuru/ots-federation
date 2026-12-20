"""Rosnacy odstep ponowien: 1, 2, 4, 8, 16, 32, 60, 60... s (spec, "Bledy").

Hub ma krotszy sufit (HUB_DELAYS, 15 s): hub nie przechowuje zdarzen, wiec po
jego awarii strona, ktora wrocila pierwsza, czeka z kolejka na partnera
(FLUSH_HOLD_S w sidecar.py, 30 s). Partner z sufitem 15 s zdazy w tym czasie
(decyzja kontrolera po e2e zadania 18).
"""

DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
HUB_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0)


class Backoff:
    def __init__(self, delays=DELAYS) -> None:
        self._delays = tuple(delays)
        self._index = 0

    def next(self) -> float:
        delay = self._delays[min(self._index, len(self._delays) - 1)]
        self._index += 1
        return delay

    def reset(self) -> None:
        self._index = 0
