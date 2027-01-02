"""Tests for the protection of cumulative counters against transient zero readings."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


INTEGRATION_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "kwb_heating"
_spec = importlib.util.spec_from_file_location("kwb_counter_guard_test", INTEGRATION_ROOT / "counter_guard.py")
guard_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard_module)

CounterGuard = guard_module.CounterGuard
is_cumulative_counter = guard_module.is_cumulative_counter


def reg(parameter: str, unit: str, user_level: str = "read", expert_level: str = "read") -> dict:
    return {
        "parameter": parameter,
        "unit_value_table": unit,
        "user_level": user_level,
        "expert_level": expert_level,
    }


def reading(value) -> dict:
    return {"value": value, "raw_value": value}


class CounterDetectionTests(unittest.TestCase):
    def test_lifetime_counters_are_detected(self) -> None:
        for register in (
            reg("KSM.waermemenge_gesamt_kwh", "1/10kWh"),
            reg("SOL.waermemenge_gesamt", "1/1000kWh"),
            reg("SOL.waermemenge_tag", "1/1000kWh"),
            reg("MBUS.vol_ges", "1/1000m³"),
            reg("MBUS.energie", "kWh"),
            reg("FS.pelletsverbrauch", "kg"),
            reg("KSM.Betriebsminuten_Summe", "min"),
        ):
            with self.subTest(parameter=register["parameter"]):
                self.assertTrue(is_cumulative_counter(register))

    def test_other_values_are_not_counters(self) -> None:
        for register in (
            reg("KSM.i_kesseltemp_ist", "1/10°C"),
            reg("KSM.leistung", "kW"),
            reg("KSM.ServiceintervallReststunden", "h"),
            reg("PUF.sperrzeit_verbleibend_minuten", "min"),
            reg("KSM.restmenge_brennstofflager", "kg"),
            reg("KSM.restmenge_brennstofflager", "kg", "read", "readwrite"),
            reg("KSM.x", "system_ein_aus_t"),
        ):
            with self.subTest(parameter=register["parameter"]):
                self.assertFalse(is_cumulative_counter(register))


class CounterGuardTests(unittest.TestCase):
    def test_single_zero_after_value_is_held_back(self) -> None:
        guard = CounterGuard()
        first = reading(12345.0)
        self.assertIs(first, guard.filter(1, first))
        # transient zero: the last real reading stays published
        self.assertIs(first, guard.filter(1, reading(0.0)))
        nxt = reading(12345.1)
        self.assertIs(nxt, guard.filter(1, nxt))

    def test_zero_at_startup_is_not_published(self) -> None:
        guard = CounterGuard()
        self.assertIsNone(guard.filter(1, reading(0.0)))
        real = reading(12345.0)
        self.assertIs(real, guard.filter(1, real))

    def test_confirmed_zero_is_a_real_reset(self) -> None:
        guard = CounterGuard()
        guard.filter(1, reading(55.0))
        self.assertEqual(55.0, guard.filter(1, reading(0.0))["value"])
        confirmed = reading(0.0)
        self.assertIs(confirmed, guard.filter(1, confirmed))
        small = reading(0.3)
        self.assertIs(small, guard.filter(1, small))

    def test_reset_to_small_value_passes_immediately(self) -> None:
        guard = CounterGuard()
        guard.filter(1, reading(55.0))
        small = reading(0.2)
        self.assertIs(small, guard.filter(1, small))

    def test_counter_that_stays_at_zero_is_published_after_confirmation(self) -> None:
        guard = CounterGuard()
        self.assertIsNone(guard.filter(1, reading(0.0)))
        zero = reading(0.0)
        self.assertIs(zero, guard.filter(1, zero))
        zero2 = reading(0.0)
        self.assertIs(zero2, guard.filter(1, zero2))

    def test_counters_are_tracked_independently(self) -> None:
        guard = CounterGuard()
        a, b = reading(10.0), reading(20.0)
        guard.filter("a", a)
        guard.filter("b", b)
        self.assertIs(a, guard.filter("a", reading(0.0)))
        self.assertIs(b, guard.filter("b", reading(0.0)))

    def test_non_numeric_values_pass_through(self) -> None:
        guard = CounterGuard()
        text = {"value": "Heizen", "raw_value": 0}
        self.assertIs(text, guard.filter(1, text))
        missing = {"raw_value": 0}
        self.assertIs(missing, guard.filter(1, missing))


if __name__ == "__main__":
    unittest.main()
