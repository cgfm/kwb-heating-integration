"""Protection of cumulative counters against transient zero readings.

The controller sometimes reports 0 for its lifetime counters (energy, volume,
fuel, operating time) for a single poll, for example right after a restart or
a reconnect. Anything that builds on those values (utility meters, statistics,
the fuel split) then sees "0" followed by the real total and counts the whole
lifetime value as new consumption.

Some counters are reset by the controller on purpose (daily heat amounts,
after a service), so a drop to zero cannot simply be rejected. A zero is held
back until a second consecutive reading confirms it; any non-zero value is
passed on immediately.
"""
from __future__ import annotations

import re
from typing import Any

# Base units that can only be accumulating quantities when read-only.
_CUMULATIVE_UNITS = frozenset({"Wh", "kWh", "MWh", "l", "m³", "kg", "t"})
_TIME_UNITS = frozenset({"min", "h"})

# Time values are only counters when the parameter says so ("Betriebsminuten_Summe");
# others count down ("Next maintenance in", "Sperrzeit verbleibend").
_TIME_COUNTER_RE = re.compile(r"(summe|gesamt|total|betriebs|stunden_ges)", re.IGNORECASE)
# Levels and remaining amounts may legitimately be zero.
_NOT_COUNTER_RE = re.compile(r"(rest|verbleib|leer|fuellstand|füllstand|level)", re.IGNORECASE)

_SCALE_PREFIX_RE = re.compile(r"^\d+/\d+")


def base_unit(unit_value_table: str) -> str:
    """Return the unit without a scaling prefix ("1/10kWh" -> "kWh")."""
    return _SCALE_PREFIX_RE.sub("", unit_value_table or "").strip()


def is_cumulative_counter(register: dict[str, Any]) -> bool:
    """Return True if a register is a read-only accumulating counter."""
    if "readwrite" in (register.get("user_level"), register.get("expert_level")):
        return False

    unit = base_unit(register.get("unit_value_table", ""))
    parameter = str(register.get("parameter") or "")
    if _NOT_COUNTER_RE.search(parameter):
        return False
    if unit in _CUMULATIVE_UNITS:
        return True
    if unit in _TIME_UNITS:
        return bool(_TIME_COUNTER_RE.search(parameter))
    return False


class CounterGuard:
    """Hold back a single zero reading of counters until it is confirmed."""

    def __init__(self) -> None:
        self._last_good: dict[Any, Any] = {}
        self._zero_seen: set[Any] = set()

    def filter(self, key: Any, processed: dict[str, Any]) -> dict[str, Any] | None:
        """Return the data to publish for ``key``.

        Returns ``processed`` itself for normal readings, the last accepted
        reading while a zero is still unconfirmed, and ``None`` if there is no
        earlier reading to fall back on (the entity is then unavailable for
        that poll instead of publishing a possibly wrong zero).
        """
        value = processed.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return processed

        if value != 0:
            self._zero_seen.discard(key)
            self._last_good[key] = processed
            return processed

        if key in self._zero_seen:
            # Second zero in a row: a real reset (or a counter that is zero).
            self._last_good[key] = processed
            return processed

        self._zero_seen.add(key)
        return self._last_good.get(key)
