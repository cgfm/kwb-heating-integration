"""Regression tests for configuration and connection bugs."""
from __future__ import annotations

import asyncio
import ast
from collections import defaultdict
import enum
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION_ROOT = PROJECT_ROOT / "custom_components" / "kwb_heating"
CONFIG_ROOT = INTEGRATION_ROOT / "config" / "versions"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


def _load_registers(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("registers", data.get("universal_registers", []))


class _FakeEntityRegistry:
    """Small 2026.8-compatible registry surface for migration unit tests."""

    def __init__(self) -> None:
        self.entries = {}
        self.state_entity_ids = set()
        self.update_calls = []

    def add(self, entity_id: str, **values):
        entry = types.SimpleNamespace(entity_id=entity_id, **values)
        self.entries[entity_id] = entry
        return entry

    def async_get_entity_id(self, domain, platform, unique_id):
        for entity_id, entry in self.entries.items():
            if (
                entry.domain == domain
                and entry.platform == platform
                and entry.unique_id == unique_id
            ):
                return entity_id
        return None

    def async_get(self, entity_id):
        return self.entries.get(entity_id)

    def async_regenerate_entity_id(self, entry):
        return entry.automatic_entity_id

    def async_get_available_entity_id(
        self, domain, suggested_object_id, *, current_entity_id=None
    ):
        target = f"{domain}.{suggested_object_id}"
        if (
            target == current_entity_id
            or (
                target not in self.entries
                and target not in self.state_entity_ids
            )
        ):
            return target
        return f"{target}_2"

    def async_update_entity(self, entity_id, *, new_entity_id):
        old = self.entries.pop(entity_id)
        values = vars(old).copy()
        values["entity_id"] = new_entity_id
        updated = types.SimpleNamespace(**values)
        self.entries[new_entity_id] = updated
        self.update_calls.append((entity_id, new_entity_id))
        return updated


class BooleanValueTableTests(unittest.TestCase):
    """Two-value tables are switches only when the labels are on/off-like."""

    @classmethod
    def setUpClass(cls) -> None:
        module = _load_module("kwb_boolean_data_conversion", INTEGRATION_ROOT / "data_conversion.py")
        cls.converter = module.KWBDataConverter(
            {
                "onoff_t": {"0": "Off", "1": "On"},
                "yesno_de_t": {"0": "Nein", "1": "Ja"},
                "raw_dict_t": {"0": {"de": "Aus", "en": "Off"}, "1": {"de": "Ein", "en": "On"}},
                "flow_room_t": {"0": "Forward flow temp.", "1": "Room temp."},
                "season_t": {"0": "Winter", "1": "Summer"},
                "raw_choice_t": {
                    "0": {"de": "Vorlauftemp. Soll", "en": "Forward flow temp."},
                    "1": {"de": "Raumtemp. Soll", "en": "Room temp."},
                },
                "named_t": {"off": "Off", "on": "On"},
                "three_t": {"0": "A", "1": "B", "2": "C"},
            }
        )

    def _is_boolean(self, table: str) -> bool:
        return self.converter.is_boolean_value_table({"unit_value_table": table})

    def test_on_off_and_yes_no_labels_stay_switches(self) -> None:
        for table in ("onoff_t", "yesno_de_t", "raw_dict_t", "named_t"):
            with self.subTest(table=table):
                self.assertTrue(self._is_boolean(table))

    def test_two_way_choices_become_selects(self) -> None:
        for table in ("flow_room_t", "season_t", "raw_choice_t", "three_t"):
            with self.subTest(table=table):
                self.assertFalse(self._is_boolean(table))


class NumberBoundsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        module = _load_module("kwb_number_data_conversion", INTEGRATION_ROOT / "data_conversion.py")
        cls.converter = module.KWBDataConverter({})

    def test_easyfire_number_bounds_use_the_same_unit_as_the_value(self) -> None:
        registers = _load_registers(CONFIG_ROOT / "v25.4.0" / "devices" / "kwb_easyfire.json")
        expected_bounds = {24577: (60.0, 80.0), 24578: (60.0, 80.0), 24581: (40.0, 70.0)}
        registers_by_address = {register["starting_address"]: register for register in registers}

        for address, (minimum, maximum) in expected_bounds.items():
            with self.subTest(address=address):
                register = registers_by_address[address]
                self.assertEqual(self.converter.get_min_value(register), minimum)
                self.assertEqual(self.converter.get_max_value(register), maximum)
                self.assertEqual(self.converter.get_step_value(register), 0.1)

    def test_bounds_support_other_scales_and_register_defaults(self) -> None:
        cases = (
            ({"type": "s16", "unit_value_table": "1/100kW", "min": 0, "max": "1250"}, (0.0, 12.5)),
            ({"type": "s16", "unit_value_table": "1/10°C", "min": -500, "max": -50}, (-50.0, -5.0)),
            ({"type": "s16", "unit_value_table": "1/10°C", "min": None, "max": ""}, (-3276.8, 3276.7)),
            ({"type": "u16", "unit_value_table": "%", "min": 20, "max": 80}, (20.0, 80.0)),
        )
        for register, bounds in cases:
            with self.subTest(register=register):
                self.assertEqual(
                    (self.converter.get_min_value(register), self.converter.get_max_value(register)),
                    bounds,
                )


class RegisterConfigurationTests(unittest.TestCase):
    """Validate finalized production config independently of converter output."""

    def test_entity_ids_are_unique_in_each_register_file(self) -> None:
        errors = []

        for path in CONFIG_ROOT.rglob("*.json"):
            registers = _load_registers(path)
            seen: dict[str, int] = {}
            for register in registers:
                entity_id = register.get("entity_id")
                address = register.get("starting_address")
                if entity_id in seen:
                    errors.append(
                        f"{path.relative_to(PROJECT_ROOT)}: {entity_id} at "
                        f"{seen[entity_id]} and {address}"
                    )
                elif entity_id:
                    seen[entity_id] = address

        self.assertEqual([], errors, "\n".join(errors))

    def test_runtime_duplicate_addresses_are_semantically_equivalent(self) -> None:
        """The address-keyed coordinator may only receive equivalent duplicates."""
        significant_fields = (
            "entity_id", "parameter", "data_type", "register_type", "type", "unit",
            "unit_value_table", "user_level", "expert_level", "access_level", "index",
        )
        errors = []

        for version_dir in sorted(CONFIG_ROOT.glob("v*")):
            if not version_dir.is_dir():
                continue
            common_files = [version_dir / "modbus_registers.json"]
            common_files.extend(
                path for path in sorted((version_dir / "equipment").glob("*.json"))
            )

            # A real coordinator loads one device map at a time, so intentionally
            # overlapping device maps are not treated as runtime collisions.
            for device_file in sorted((version_dir / "devices").glob("*.json")):
                by_address: dict[object, list[tuple[Path, dict]]] = defaultdict(list)
                for path in [*common_files, device_file]:
                    for register in _load_registers(path):
                        by_address[register.get("starting_address")].append((path, register))

                for address, definitions in by_address.items():
                    if len(definitions) < 2:
                        continue
                    signatures = {
                        tuple(register.get(field) for field in significant_fields)
                        for _path, register in definitions
                    }
                    if len(signatures) > 1:
                        details = "; ".join(
                            f"{path.relative_to(version_dir)}: "
                            f"{register.get('entity_id')!r}/{register.get('parameter')!r}"
                            for path, register in definitions
                        )
                        errors.append(
                            f"{version_dir.relative_to(CONFIG_ROOT)} address {address}: {details}"
                        )

        self.assertEqual([], errors, "\n".join(errors))

    def test_canonical_tree_passes_standalone_validation(self) -> None:
        from modbusinfoConverter.config_validation import validate_config_tree

        self.assertEqual([], validate_config_tree(CONFIG_ROOT))

    def test_referenced_value_tables_exist_in_canonical_config(self) -> None:
        errors = []
        for version_dir in sorted(CONFIG_ROOT.glob("v*")):
            value_tables = json.loads(
                (version_dir / "value_tables.json").read_text(encoding="utf-8")
            )["value_tables"]
            references = {
                register["unit_value_table"]
                for path in version_dir.rglob("*.json")
                for register in _load_registers(path)
                if str(register.get("unit_value_table", "")).endswith("_t")
            }
            missing = references - set(value_tables)
            if missing:
                errors.append(f"{version_dir}: {sorted(missing)}")
        self.assertEqual([], errors, "\n".join(errors))

    def test_only_explicit_fields_are_localized(self) -> None:
        localized_fields = {"name", "index"}
        errors = []
        for path in CONFIG_ROOT.rglob("*.json"):
            for register in _load_registers(path):
                if not isinstance(register.get("name"), dict):
                    errors.append(f"{path}: name is not localized")
                for field, value in register.items():
                    if isinstance(value, dict) and field not in localized_fields:
                        errors.append(f"{path}: structural field {field} is localized")
        self.assertEqual([], errors, "\n".join(errors))

    def test_published_entity_id_examples_remain_finalized(self) -> None:
        expected = {
            "boiler_pump_percent",
            "boiler_temperature_setpoint_setting",
            "full_load_hours_pm",
        }
        ids = {
            register.get("entity_id")
            for path in (CONFIG_ROOT / "v22.7.1").rglob("*.json")
            for register in _load_registers(path)
        }
        self.assertTrue(expected.issubset(ids))

    def test_fuel_mode_semantics_are_consistent_in_every_canonical_firmware(self) -> None:
        expected_english = {
            "0": "None",
            "1": "Log wood",
            "2": "Pellets",
            "3": "Log wood (PM afterrun)",
            "4": "Relay test",
        }
        found = []
        errors = []
        for version_dir in sorted(CONFIG_ROOT.glob("v*")):
            tables = json.loads(
                (version_dir / "value_tables.json").read_text(encoding="utf-8")
            )["value_tables"]
            for device_file in sorted((version_dir / "devices").glob("*.json")):
                for register in _load_registers(device_file):
                    if register.get("parameter") != "CF2.betriebsmodus":
                        continue
                    found.append((version_dir.name, device_file.name))
                    table = tables.get(register.get("unit_value_table"), {})
                    actual = {
                        raw: localized.get("en")
                        for raw, localized in table.items()
                    }
                    if actual != expected_english:
                        errors.append(
                            f"{version_dir.name}/{device_file.name}: {actual}"
                        )
        self.assertTrue(found)
        self.assertEqual([], errors, "\n".join(errors))

    def test_fuel_split_capable_devices_are_audited_across_firmware(self) -> None:
        required = {
            "KSM.waermemenge_gesamt_kwh",
            "CF2.betriebsmodus",
        }
        expected = {
            "v21.4.0": set(),
            "v22.7.1": set(),
            "v24.7.1": {"kwb_cf1", "kwb_cf1_5", "kwb_cf2", "kwb_combifire"},
            "v25.4.0": {"kwb_cf1", "kwb_cf1_5", "kwb_cf2", "kwb_combifire"},
            "v25.7.1": {"kwb_cf1", "kwb_cf1_5", "kwb_cf2", "kwb_combifire"},
            "v26.6.1": {"kwb_cf1", "kwb_cf1_5", "kwb_cf2", "kwb_combifire"},
        }
        actual = {}
        for version_dir in sorted(CONFIG_ROOT.glob("v*")):
            actual[version_dir.name] = {
                path.stem
                for path in (version_dir / "devices").glob("*.json")
                if required
                <= {register.get("parameter") for register in _load_registers(path)}
            }
        self.assertEqual(expected, actual)

    def test_selected_device_maps_have_no_cross_file_id_collisions(self) -> None:
        errors = []

        for version_dir in CONFIG_ROOT.glob("v*"):
            if not version_dir.is_dir():
                continue
            common_files = [version_dir / "modbus_registers.json"]
            common_files.extend((version_dir / "equipment").glob("*.json"))

            for device_file in (version_dir / "devices").glob("*.json"):
                ids: dict[str, set[int]] = defaultdict(set)
                for path in [*common_files, device_file]:
                    for register in _load_registers(path):
                        if register.get("entity_id"):
                            ids[register["entity_id"]].add(register["starting_address"])

                for entity_id, addresses in ids.items():
                    if len(addresses) > 1:
                        errors.append(
                            f"{version_dir.relative_to(CONFIG_ROOT)}/{device_file.name}: "
                            f"{entity_id} -> {sorted(addresses)}"
                        )

        self.assertEqual([], errors, "\n".join(errors))


class FirmwareV2661Tests(unittest.TestCase):
    """Verify the PR #21 data migration and v25.7.1 compatibility import."""

    VERSION = "v26.6.1"
    EXPECTED_DEVICES = {
        "kwb_cf1.json",
        "kwb_cf1_5.json",
        "kwb_cf2.json",
        "kwb_combifire.json",
        "kwb_easyair_plus.json",
        "kwb_easyfire.json",
        "kwb_ef3.json",
        "kwb_multifire.json",
        "kwb_pelletfire_plus.json",
    }
    EXPECTED_EQUIPMENT = {
        "boiler_sequence.json",
        "buffer_storage.json",
        "circulation.json",
        "dhw_storage.json",
        "heat_meters.json",
        "heating_circuits.json",
        "secondary_heat_sources.json",
        "solar.json",
        "transfer_station.json",
    }

    def test_mapping_and_all_pr_files_are_present(self) -> None:
        mapping = json.loads(
            (INTEGRATION_ROOT / "config/version_mapping.json").read_text(
                encoding="utf-8"
            )
        )["supported_versions"]["26.6.1"]
        self.assertEqual("versions/v26.6.1", mapping["config_path"])
        self.assertEqual(
            {"software_version": 8192, "device_info_start": 8000},
            mapping["register_layouts"],
        )

        for root in (
            CONFIG_ROOT / self.VERSION,
            PROJECT_ROOT / "modbusinfoConverter/config/versions" / self.VERSION,
        ):
            self.assertEqual(
                self.EXPECTED_DEVICES,
                {path.name for path in (root / "devices").glob("*.json")},
            )
            self.assertEqual(
                self.EXPECTED_EQUIPMENT,
                {path.name for path in (root / "equipment").glob("*.json")},
            )
            self.assertFalse((root / "de").exists())
            self.assertFalse((root / "en").exists())

    def test_pr_language_union_survives_the_unified_snapshot(self) -> None:
        audit = json.loads(
            (
                PROJECT_ROOT
                / "modbusinfoConverter/v26_6_1_migration_audit.json"
            ).read_text(encoding="utf-8")
        )
        merge = audit["language_merge"]
        self.assertEqual(
            "360b9a6a07d1005c3f19e5a83159a26fcb659372",
            audit["source"]["commit"],
        )
        self.assertEqual(3512, merge["source_union_registers"])
        self.assertEqual(3512, merge["unified_generated_registers"])
        self.assertEqual(550, merge["de_only_registers"])
        self.assertEqual(0, merge["en_only_registers"])
        self.assertEqual(0, merge["missing_from_unified"])
        self.assertEqual(0, merge["blocking_items"])
        entity_ids = audit["entity_id_processing"]
        self.assertEqual(2962, entity_ids["english_source_register_ids_regenerated"])
        self.assertEqual(
            276,
            entity_ids[
                "new_de_only_ids_originally_retained_from_authoritative_pr_data"
            ],
        )
        self.assertEqual(302, entity_ids["canonical_history_refinement_eligible_ids"])
        self.assertEqual(282, entity_ids["reviewed_english_ids_applied"])
        self.assertEqual(20, entity_ids["ids_left_for_manual_semantic_review"])
        self.assertEqual(
            0, entity_ids["existing_published_ids_replaced_by_pr_parameter_ids"]
        )

        for root in (
            CONFIG_ROOT / self.VERSION,
            PROJECT_ROOT / "modbusinfoConverter/config/versions" / self.VERSION,
        ):
            self.assertEqual(
                3512,
                sum(len(_load_registers(path)) for path in root.rglob("*.json")),
            )

    def test_easyair_refinement_eligibility_and_review_are_deterministic(self) -> None:
        from modbusinfoConverter.refine_v26_easyair_entity_ids import (
            eligible_easyair_keys,
        )

        audit = json.loads(
            (
                PROJECT_ROOT
                / "modbusinfoConverter/v26_6_1_entity_id_refinement_audit.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(302, len(eligible_easyair_keys(CONFIG_ROOT)))
        self.assertEqual(
            {
                "eligible_entity_ids": 302,
                "eligible_parameter_groups": 52,
                "refined_entity_ids": 282,
                "approved_parameter_groups": 49,
                "manual_review_entity_ids": 20,
                "manual_review_parameter_groups": 3,
            },
            audit["summary"],
        )

    def test_reviewed_easyair_mappings_apply_consistently_to_every_instance(self) -> None:
        audit = json.loads(
            (
                PROJECT_ROOT
                / "modbusinfoConverter/v26_6_1_entity_id_refinement_audit.json"
            ).read_text(encoding="utf-8")
        )
        for root in (
            CONFIG_ROOT,
            PROJECT_ROOT / "modbusinfoConverter/config/versions",
        ):
            registers = _load_registers(
                root / self.VERSION / "devices/kwb_easyair_plus.json"
            )
            for entry in audit["entries"]:
                actual = [
                    register["entity_id"]
                    for register in registers
                    if register.get("parameter") == entry["parameter"]
                    and register.get("equipment_instance")
                    in entry["affected_equipment_instances"]
                ]
                if entry["review_status"] == "approved":
                    self.assertEqual(
                        entry["proposed_entity_ids"], actual, entry["parameter"]
                    )
                    self.assertNotIn(
                        "eapdev_", " ".join(actual), entry["parameter"]
                    )
                else:
                    self.assertEqual(
                        entry["current_entity_ids"], actual, entry["parameter"]
                    )
                    self.assertIsNotNone(entry["review_reason"])

    def test_pre_v26_easyair_logical_ids_are_unchanged(self) -> None:
        from modbusinfoConverter.config_validation import logical_register_key

        relative = Path("devices/kwb_easyair_plus.json")
        old_registers = _load_registers(
            CONFIG_ROOT / "v25.7.1" / relative
        )
        new_registers = _load_registers(CONFIG_ROOT / self.VERSION / relative)
        new_by_key = {
            logical_register_key(relative, register): register
            for register in new_registers
        }
        errors = []
        compared = 0
        for old in old_registers:
            key = logical_register_key(relative, old)
            new = new_by_key.get(key)
            if new is None:
                continue
            compared += 1
            if old.get("entity_id") != new.get("entity_id"):
                errors.append(
                    f"{key}: {old.get('entity_id')} -> {new.get('entity_id')}"
                )
        self.assertGreater(compared, 0)
        self.assertEqual([], errors, "\n".join(errors))

    def test_generated_and_canonical_trees_validate_with_v2661(self) -> None:
        from modbusinfoConverter.config_validation import validate_config_tree

        generated_root = PROJECT_ROOT / "modbusinfoConverter/config/versions"
        self.assertEqual([], validate_config_tree(generated_root))
        self.assertEqual([], validate_config_tree(CONFIG_ROOT))

    def test_explicit_v25_baseline_reproduces_canonical_v26(self) -> None:
        from modbusinfoConverter.import_generated_config import (
            build_finalized_version,
        )

        generated_root = PROJECT_ROOT / "modbusinfoConverter/config/versions"
        with tempfile.TemporaryDirectory() as temp_dir:
            canonical_root = Path(temp_dir) / "canonical"
            shutil.copytree(
                CONFIG_ROOT / "v25.7.1", canonical_root / "v25.7.1"
            )
            proposed, report = build_finalized_version(
                generated_root,
                canonical_root,
                "26.6.1",
                base_version="25.7.1",
            )

        self.assertFalse(report["blocking_review_required"])
        self.assertEqual("v25.7.1", report["base_version"])
        self.assertEqual(2796, report["summary"]["published_entity_ids_preserved"])
        self.assertEqual(716, report["summary"]["new_registers_added"])
        self.assertEqual(69, report["summary"]["parameter_identity_changes_reported"])
        self.assertEqual(16, report["summary"]["technical_register_changes_reported"])

        proposed_ids = {
            register.get("entity_id")
            for data in proposed.values()
            for register in data.get("registers", data.get("universal_registers", []))
        }
        self.assertTrue(
            {
                "boiler_pump_percent",
                "boiler_temperature_setpoint_setting",
                "full_load_hours_pm",
            }.issubset(proposed_ids)
        )
        for relative_path, data in proposed.items():
            canonical = json.loads(
                (CONFIG_ROOT / self.VERSION / relative_path).read_text(encoding="utf-8")
            )
            self.assertEqual(canonical, data, relative_path.as_posix())

    def test_solar_program_is_new_and_uses_generic_select_metadata(self) -> None:
        converter_module = _load_module(
            "kwb_v2661_data_converter_test",
            INTEGRATION_ROOT / "data_conversion.py",
        )
        version_root = CONFIG_ROOT / self.VERSION
        solar = [
            register
            for register in _load_registers(version_root / "equipment/solar.json")
            if register.get("parameter") == "SOL.programm"
        ]
        old_solar = [
            register
            for register in _load_registers(
                CONFIG_ROOT / "v25.7.1/equipment/solar.json"
            )
            if register.get("parameter") == "SOL.programm"
        ]
        tables = json.loads(
            (version_root / "value_tables.json").read_text(encoding="utf-8")
        )["value_tables"]
        converter = converter_module.KWBDataConverter(tables)

        self.assertEqual([], old_solar)
        self.assertEqual(14, len(solar))
        self.assertEqual(list(range(26610, 26624)), [r["starting_address"] for r in solar])
        self.assertEqual({"de": "Programm wählen", "en": "Select program"}, solar[0]["name"])
        self.assertEqual("sol_1_select_program", solar[0]["entity_id"])
        self.assertEqual("solar_programm_t", solar[0]["unit_value_table"])
        self.assertEqual("readwrite", solar[0]["user_level"])
        self.assertTrue(converter.has_value_table(solar[0]))
        self.assertFalse(converter.is_boolean_value_table(solar[0]))
        sys.modules.pop("kwb_v2661_data_converter_test", None)


class ConverterWorkflowTests(unittest.TestCase):
    """Cover English template IDs, review reporting, and safe finalization."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.converter_module = _load_module(
            "kwb_converter_test",
            PROJECT_ROOT / "modbusinfoConverter" / "convert_modbusinfo.py",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("kwb_converter_test", None)

    def _converter(self, root: Path):
        return self.converter_module.ModbusInfoConverter(root, root / "output")

    @staticmethod
    def _raw_register(address: int, name: str, parameter: str, **extra) -> dict:
        register = {
            "StartingAddress": address,
            "Name": name,
            "Functions": "04",
            "Type": "u16",
            "UserLevel": "read",
            "ExpertLevel": "read",
            "Parameter": parameter,
        }
        register.update(extra)
        return register

    def test_percent_is_preserved_as_english_entity_id_meaning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            converter = self._converter(Path(temp_dir))
            plain = converter.normalize_register(
                self._raw_register(1, "Boiler pump", "KSM.pump")
            )
            percent = converter.normalize_register(
                self._raw_register(2, "Boiler pump %", "KSM.pump_percent")
            )

        self.assertEqual("boiler_pump", plain["entity_id"])
        self.assertEqual("boiler_pump_percent", percent["entity_id"])
        self.assertEqual([], converter.review_items)

    def test_localized_register_uses_matched_english_name_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            converter = self._converter(Path(temp_dir))
            converter._current_language = "de"
            register = converter.normalize_register(
                self._raw_register(
                    20,
                    "Kesselpumpe %",
                    "KSM.Kesselpumpe.Steuerstufe",
                    Index="PUF 0",
                ),
                {20: {"name": "Boiler pump %", "index": "BUF 0"}},
            )

        self.assertEqual("buf_1_boiler_pump_percent", register["entity_id"])
        self.assertNotIn("kesselpumpe", register["entity_id"])
        self.assertNotIn("steuerstufe", register["entity_id"])

    def test_missing_english_match_creates_review_id_not_german_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            converter = self._converter(Path(temp_dir))
            converter._current_version = "25.7.1"
            converter._current_language = "de"
            register = converter.normalize_register(
                self._raw_register(
                    21,
                    "Kesselpumpe Steuerstufe",
                    "KSM.Kesselpumpe.Steuerstufe",
                ),
                {},
                source_name="KWB Easyfire",
            )

        self.assertEqual("review_register_21", register["entity_id"])
        self.assertNotIn("kesselpumpe", register["entity_id"])
        self.assertEqual("ambiguous_entity_id", converter.review_items[0]["kind"])
        self.assertTrue(converter.review_items[0]["blocking"])

    def test_read_write_collision_gets_deterministic_english_setting_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            converter = self._converter(Path(temp_dir))
            registers = [
                {
                    "starting_address": 10,
                    "name": "Boiler temperature setpoint",
                    "entity_id": "boiler_temperature_setpoint",
                    "user_level": "read",
                    "parameter": "KSM.actual",
                },
                {
                    "starting_address": 11,
                    "name": "Boiler temperature setpoint",
                    "entity_id": "boiler_temperature_setpoint",
                    "user_level": "readwrite",
                    "parameter": "KSM.Kesseltemp_Soll_1",
                },
            ]
            converter._make_entity_ids_unique(registers, "KWB Easyfire")

        self.assertEqual("boiler_temperature_setpoint_setting", registers[1]["entity_id"])
        self.assertEqual([], converter.review_items)

    def test_ambiguous_collision_is_reported_without_parameter_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            converter = self._converter(Path(temp_dir))
            converter._current_version = "25.7.1"
            converter._current_language = "en"
            converter._current_source_file = "ModbusInfo-en-V25.7.1.xlsx"
            registers = [
                {
                    "starting_address": 100,
                    "name": "Full load hours",
                    "entity_id": "full_load_hours",
                    "user_level": "read",
                    "parameter": "KSM.Betriebsstunden_Summe",
                },
                {
                    "starting_address": 101,
                    "name": "Full load hours",
                    "entity_id": "full_load_hours",
                    "user_level": "read",
                    "parameter": "KSM.Betriebsminuten_Summe",
                },
            ]
            with self.assertLogs(self.converter_module.__name__, "WARNING") as logs:
                converter._make_entity_ids_unique(registers, "KWB Combifire")
            report_path = converter.write_review_report()
            report = json.loads(report_path.read_text(encoding="utf-8"))

        candidate = registers[1]["entity_id"]
        self.assertEqual("full_load_hours_review_register_101", candidate)
        self.assertNotIn("betriebsminuten", candidate)
        self.assertTrue(report["review_required"])
        item = report["items"][0]
        self.assertEqual("25.7.1", item["firmware_version"])
        self.assertEqual("KWB Combifire", item["device_or_equipment"])
        self.assertEqual(101, item["address"])
        self.assertEqual("Full load hours", item["english_name"])
        self.assertEqual("KSM.Betriebsminuten_Summe", item["parameter"])
        self.assertIn("conflicting_entity", item)
        self.assertIn("requires review", "\n".join(logs.output))

    def test_required_boolean_value_tables_are_generated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            converter = self._converter(Path(temp_dir))
            tables = converter.ensure_required_value_tables({}, "en")

        self.assertEqual({"0": "Off", "1": "On"}, tables["system_ein_aus_t"])
        self.assertEqual({"0": "No", "1": "Yes"}, tables["system_yes_no_t"])

    def test_finalizer_preserves_published_ids_and_production_tables(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        published_ids = (
            "boiler_pump_percent",
            "boiler_temperature_setpoint_setting",
            "full_load_hours_pm",
        )
        generated_ids = (
            "boiler_pump_kesselpumpe_steuerstufe",
            "boiler_temperature_setpoint_kesseltemp_soll_1",
            "full_load_hours_pm_betriebsminuten_summe",
        )
        parameters = ("KSM.pump", "KSM.setpoint", "KSM.full_load_minutes")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            generated_dir = generated_root / "v1.0.0"
            canonical_dir = canonical_root / "v1.0.0"
            (generated_dir / "devices").mkdir(parents=True)
            (canonical_dir / "devices").mkdir(parents=True)
            generated_registers = [
                {
                    "starting_address": number,
                    "name": {"de": f"Register {number}", "en": f"Register {number}"},
                    "entity_id": generated_id,
                    "parameter": parameter,
                    "user_level": "read",
                }
                for number, generated_id, parameter in zip(
                    (10, 11, 12), generated_ids, parameters
                )
            ]
            generated_registers.append(
                {
                    "starting_address": 13,
                    "name": {"en": "New register"},
                    "entity_id": "new_register",
                    "parameter": "KSM.new",
                    "user_level": "read",
                }
            )
            canonical_registers = [
                {**register, "entity_id": published_id}
                for register, published_id in zip(
                    generated_registers[:3], published_ids
                )
            ]
            (generated_dir / "devices" / "kwb_test.json").write_text(
                json.dumps({"registers": generated_registers}), encoding="utf-8"
            )
            (canonical_dir / "devices" / "kwb_test.json").write_text(
                json.dumps({"registers": canonical_registers}), encoding="utf-8"
            )
            (generated_dir / "value_tables.json").write_text(
                json.dumps({"value_tables": {}}), encoding="utf-8"
            )
            finalized_tables = {
                "system_ein_aus_t": {
                    "0": {"de": "Aus", "en": "Off"},
                    "1": {"de": "Ein", "en": "On"},
                },
                "system_yes_no_t": {
                    "0": {"de": "Nein", "en": "No"},
                    "1": {"de": "Ja", "en": "Yes"},
                },
            }
            (canonical_dir / "value_tables.json").write_text(
                json.dumps({"value_tables": finalized_tables}), encoding="utf-8"
            )
            for directory in (generated_dir, canonical_dir):
                (directory / "alarm_codes.json").write_text(
                    json.dumps({"alarm_codes": []}), encoding="utf-8"
                )

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "1.0.0"
            )

        registers = proposed[Path("devices/kwb_test.json")]["registers"]
        self.assertEqual(
            [*published_ids, "new_register"],
            [register["entity_id"] for register in registers],
        )
        tables = proposed[Path("value_tables.json")]["value_tables"]
        self.assertIn("system_ein_aus_t", tables)
        self.assertIn("system_yes_no_t", tables)
        self.assertEqual(3, report["summary"]["published_entity_ids_preserved"])
        self.assertEqual(1, report["summary"]["new_registers_added"])
        self.assertFalse(report["blocking_review_required"])


class FinalizerCompatibilityTests(unittest.TestCase):
    """Cover published-ID compatibility across canonical firmware versions."""

    @staticmethod
    def _write_version(root: Path, version: str, registers: list[dict]) -> None:
        version_dir = root / version
        device_dir = version_dir / "devices"
        device_dir.mkdir(parents=True)
        (device_dir / "kwb_test.json").write_text(
            json.dumps({"registers": registers}), encoding="utf-8"
        )
        (version_dir / "value_tables.json").write_text(
            json.dumps({"value_tables": {}}), encoding="utf-8"
        )
        (version_dir / "alarm_codes.json").write_text(
            json.dumps({"alarm_codes": []}), encoding="utf-8"
        )

    @staticmethod
    def _register(
        address: int,
        entity_id: str,
        parameter: str = "KSM.foo",
        **technical,
    ) -> dict:
        register = {
            "starting_address": address,
            "name": {"de": "Foo", "en": "Foo"},
            "entity_id": entity_id,
            "parameter": parameter,
            "data_type": "04",
            "type": "u16",
            "user_level": "read",
        }
        register.update(technical)
        return register

    def test_new_version_preserves_id_and_uses_all_generated_technical_data(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        old = self._register(
            100,
            "pump_speed",
            min=0,
            max=100,
            unit="rpm",
            user_level="read",
        )
        generated = self._register(
            200,
            "pump_speed_generated",
            min=5,
            max=150,
            unit="percent",
            user_level="readwrite",
            type="u32",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(canonical_root, "v1.0.0", [old])
            self._write_version(generated_root, "v2.0.0", [generated])

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual({**generated, "entity_id": "pump_speed"}, result)
        self.assertEqual("v1.0.0", report["base_version"])
        self.assertEqual("automatic", report["baseline_selection"])
        action = next(item for item in report["items"] if item.get("action"))
        self.assertEqual("preserve_entity_id", action["action"])
        self.assertEqual("v2.0.0", action["target_version"])
        self.assertEqual("v1.0.0", action["base_version"])
        self.assertEqual("pump_speed", action["entity_id"])
        self.assertEqual(
            {"old": 100, "new": 200},
            action["technical_changes"]["starting_address"],
        )
        for field in ("min", "max", "unit", "user_level", "type"):
            self.assertIn(field, action["technical_changes"])
        self.assertFalse(report["blocking_review_required"])

    def test_explicit_base_version_selects_requested_canonical_history(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(
                canonical_root,
                "v1.0.0",
                [self._register(100, "explicit_published")],
            )
            self._write_version(
                canonical_root,
                "v1.5.0",
                [self._register(100, "automatic_published")],
            )
            self._write_version(
                generated_root,
                "v2.0.0",
                [self._register(200, "generated_id")],
            )

            proposed, report = build_finalized_version(
                generated_root,
                canonical_root,
                "2.0.0",
                base_version="1.0.0",
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual("explicit_published", result["entity_id"])
        self.assertEqual("v1.0.0", report["base_version"])
        self.assertEqual("explicit", report["baseline_selection"])

    def test_missing_explicit_base_version_fails_clearly(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(
                generated_root,
                "v2.0.0",
                [self._register(200, "generated_id")],
            )

            with self.assertRaisesRegex(
                ValueError, "Canonical base version does not exist"
            ):
                build_finalized_version(
                    generated_root,
                    canonical_root,
                    "2.0.0",
                    base_version="1.0.0",
                )

    def test_automatic_base_is_highest_lower_semantic_version(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            for version, entity_id in (
                ("v9.9.9", "id_9"),
                ("v10.0.0", "id_10"),
                ("v25.4.0", "id_25_4"),
                ("v25.7.1", "id_25_7"),
                ("v27.0.0", "newer_must_not_win"),
            ):
                self._write_version(
                    canonical_root, version, [self._register(100, entity_id)]
                )
            self._write_version(
                generated_root,
                "v26.6.1",
                [self._register(200, "generated_id")],
            )

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "26.6.1"
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual("id_25_7", result["entity_id"])
        self.assertEqual("v25.7.1", report["base_version"])

    def test_no_older_baseline_uses_generated_data_and_reports_it(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        generated = self._register(200, "first_published_id")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(
                canonical_root,
                "v3.0.0",
                [self._register(300, "newer_must_not_win")],
            )
            self._write_version(generated_root, "v2.0.0", [generated])

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual(generated, result)
        self.assertIsNone(report["base_version"])
        self.assertEqual("none", report["baseline_selection"])
        self.assertTrue(
            any(item["kind"] == "no_compatibility_baseline" for item in report["items"])
        )
        self.assertFalse(report["blocking_review_required"])

    def test_ambiguous_baseline_match_blocks_write(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(
                canonical_root,
                "v1.0.0",
                [
                    self._register(100, "published_one"),
                    self._register(101, "published_two"),
                ],
            )
            self._write_version(
                generated_root,
                "v2.0.0",
                [self._register(200, "generated_id")],
            )

            _proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )
            review_path = root / "review.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(
                        PROJECT_ROOT
                        / "modbusinfoConverter"
                        / "import_generated_config.py"
                    ),
                    "2.0.0",
                    "--generated-root",
                    str(generated_root),
                    "--canonical-root",
                    str(canonical_root),
                    "--base-version",
                    "1.0.0",
                    "--report",
                    str(review_path),
                    "--write",
                ],
                check=False,
                capture_output=True,
                text=True,
            )

            self.assertFalse((canonical_root / "v2.0.0").exists())

        self.assertTrue(report["blocking_review_required"])
        self.assertTrue(
            any(item["kind"] == "ambiguous_logical_match" for item in report["items"])
        )
        self.assertEqual(2, completed.returncode)
        self.assertIn("Refusing to write", completed.stdout)

    def test_changed_equipment_index_is_blocking_not_fuzzy_matched(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(
                canonical_root,
                "v1.0.0",
                [
                    self._register(
                        100,
                        "published_id",
                        index={"de": "PUF 0", "en": "BUF 0"},
                        equipment_group="BUF",
                        equipment_instance=0,
                    )
                ],
            )
            self._write_version(
                generated_root,
                "v2.0.0",
                [
                    self._register(
                        200,
                        "generated_id",
                        index={"de": "PUF 1", "en": "BUF 1"},
                        equipment_group="BUF",
                        equipment_instance=1,
                    )
                ],
            )

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual("generated_id", result["entity_id"])
        self.assertTrue(report["blocking_review_required"])
        self.assertTrue(
            any(
                item["kind"] == "incompatible_equipment_index_context"
                for item in report["items"]
            )
        )

    def test_complete_equipment_instance_expansion_is_new_not_ambiguous(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        def equipment_register(instance: int, entity_id: str) -> dict:
            return self._register(
                100 + instance,
                entity_id,
                index={"de": f"EAP {instance}"},
                equipment_group="EAP",
                equipment_instance=instance,
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(
                canonical_root,
                "v1.0.0",
                [
                    equipment_register(0, "published_zero"),
                    equipment_register(1, "published_one"),
                ],
            )
            self._write_version(
                generated_root,
                "v2.0.0",
                [
                    equipment_register(0, "generated_zero"),
                    equipment_register(1, "generated_one"),
                    equipment_register(2, "generated_two"),
                ],
            )

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )

        registers = proposed[Path("devices/kwb_test.json")]["registers"]
        self.assertEqual(
            ["published_zero", "published_one", "generated_two"],
            [register["entity_id"] for register in registers],
        )
        self.assertEqual(1, report["summary"]["new_equipment_instances_added"])
        self.assertFalse(report["blocking_review_required"])
        self.assertTrue(
            any(item["kind"] == "new_equipment_instance" for item in report["items"])
        )

    def test_unique_vendor_parameter_rename_preserves_published_id(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        old = self._register(100, "published_id", parameter="KSM.old", id="123")
        generated = self._register(
            100, "published_id", parameter="KSM.new", id="123", max=150
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(canonical_root, "v1.0.0", [old])
            self._write_version(generated_root, "v2.0.0", [generated])

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual(generated, result)
        self.assertEqual(1, report["summary"]["parameter_identity_changes_reported"])
        rename = next(
            item for item in report["items"] if item["kind"] == "parameter_identity_changed"
        )
        self.assertEqual("KSM.old", rename["old_parameter"])
        self.assertEqual("KSM.new", rename["new_parameter"])
        self.assertFalse(report["blocking_review_required"])

    def test_existing_target_uses_generated_metadata_and_same_version_id(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version

        old = self._register(100, "published_id", max=100)
        generated = self._register(200, "generated_id", max=150)
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            self._write_version(canonical_root, "v2.0.0", [old])
            self._write_version(generated_root, "v2.0.0", [generated])

            proposed, report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )

        result = proposed[Path("devices/kwb_test.json")]["registers"][0]
        self.assertEqual({**generated, "entity_id": "published_id"}, result)
        self.assertEqual("v2.0.0", report["base_version"])
        self.assertEqual("same_version", report["baseline_selection"])
        self.assertFalse(report["blocking_review_required"])

    def test_version_ordering_is_numeric_and_malformed_versions_fail(self) -> None:
        from modbusinfoConverter.import_generated_config import parse_firmware_version

        self.assertLess(
            parse_firmware_version("v25.7.1"), parse_firmware_version("v26.6.1")
        )
        self.assertLess(
            parse_firmware_version("v9.9.9"), parse_firmware_version("v10.0.0")
        )
        with self.assertRaisesRegex(ValueError, "Malformed firmware version"):
            parse_firmware_version("v25.7")


class MultilingualSchemaTests(unittest.TestCase):
    """Cover deterministic DE/EN merging and explicitly localized values."""

    @staticmethod
    def _source_register(address: int, name: str, entity_id: str = "foo") -> dict:
        return {
            "starting_address": address,
            "name": name,
            "entity_id": entity_id,
            "parameter": "KSM.foo",
            "data_type": "04",
            "type": "u16",
            "user_level": "read",
        }

    def test_german_only_register_survives_with_english_fallback(self) -> None:
        from modbusinfoConverter.multilingual_config import (
            merge_register_documents,
            new_report,
        )
        localization = _load_module(
            "kwb_localization_de_only_test",
            INTEGRATION_ROOT / "config_localization.py",
        )
        report = new_report("test")
        merged = merge_register_documents(
            {"registers": [self._source_register(1234, "Pumpe")]},
            {"registers": []},
            "v2.0.0",
            "devices/test.json",
            report,
        )["registers"][0]

        german = localization.localize_register(merged, "de")
        english = localization.localize_register(merged, "en")
        sys.modules.pop("kwb_localization_de_only_test", None)
        self.assertEqual("Pumpe", german["name"])
        self.assertEqual("Pumpe", english["name"])
        self.assertEqual(german["entity_id"], english["entity_id"])
        self.assertEqual(1, report["summary"]["de_only_registers"])
        self.assertFalse(report["items"][0]["blocking"])

    def test_english_only_register_survives_with_german_fallback(self) -> None:
        from modbusinfoConverter.multilingual_config import (
            merge_register_documents,
            new_report,
        )
        localization = _load_module(
            "kwb_localization_en_only_test",
            INTEGRATION_ROOT / "config_localization.py",
        )
        report = new_report("test")
        merged = merge_register_documents(
            {"registers": []},
            {"registers": [self._source_register(1234, "Pump")]},
            "v2.0.0",
            "devices/test.json",
            report,
        )["registers"][0]

        german = localization.localize_register(merged, "de")
        english = localization.localize_register(merged, "en")
        sys.modules.pop("kwb_localization_en_only_test", None)
        self.assertEqual("Pump", german["name"])
        self.assertEqual("Pump", english["name"])
        self.assertEqual(1, report["summary"]["en_only_registers"])

    def test_one_to_many_language_pair_is_blocking(self) -> None:
        from modbusinfoConverter.multilingual_config import (
            merge_register_documents,
            new_report,
        )

        report = new_report("test")
        german = self._source_register(100, "Pumpe")
        english_one = self._source_register(200, "Pump", "foo_one")
        english_two = self._source_register(300, "Pump duplicate", "foo_two")
        merge_register_documents(
            {"registers": [german]},
            {"registers": [english_one, english_two]},
            "v2.0.0",
            "devices/test.json",
            report,
        )

        ambiguity = next(
            item
            for item in report["items"]
            if item["kind"] == "ambiguous_language_pair"
        )
        self.assertTrue(ambiguity["blocking"])
        self.assertEqual(
            {"parameter_and_equipment_context": ("KSM.foo", None)},
            ambiguity["candidate_matching_evidence"],
        )

    def test_structural_language_conflict_blocks_finalizer_write(self) -> None:
        from modbusinfoConverter.import_generated_config import build_finalized_version
        from modbusinfoConverter.multilingual_config import (
            merge_register_documents,
            new_report,
        )

        report = new_report("test")
        german = self._source_register(100, "Pumpe")
        english = self._source_register(200, "Pump")
        english["type"] = "u32"
        merged = merge_register_documents(
            {"registers": [german]},
            {"registers": [english]},
            "v2.0.0",
            "devices/test.json",
            report,
        )
        conflict = next(item for item in report["items"] if item["blocking"])
        self.assertEqual("structural_conflict", conflict["kind"])
        self.assertEqual(["starting_address", "type"], conflict["fields"])

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated_root = root / "generated"
            canonical_root = root / "canonical"
            version_dir = generated_root / "v2.0.0"
            (version_dir / "devices").mkdir(parents=True)
            (version_dir / "devices" / "test.json").write_text(
                json.dumps(merged), encoding="utf-8"
            )
            (version_dir / "value_tables.json").write_text(
                json.dumps({"value_tables": {}}), encoding="utf-8"
            )
            (version_dir / "alarm_codes.json").write_text(
                json.dumps({"alarm_codes": []}), encoding="utf-8"
            )
            (generated_root / "conversion_review.json").write_text(
                json.dumps(report), encoding="utf-8"
            )
            _proposal, import_report = build_finalized_version(
                generated_root, canonical_root, "2.0.0"
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(PROJECT_ROOT / "modbusinfoConverter/import_generated_config.py"),
                    "2.0.0",
                    "--generated-root",
                    str(generated_root),
                    "--canonical-root",
                    str(canonical_root),
                    "--report",
                    str(root / "import-review.json"),
                    "--write",
                ],
                check=False,
                capture_output=True,
                text=True,
            )

        self.assertTrue(import_report["blocking_review_required"])
        self.assertEqual(2, completed.returncode)
        self.assertIn("Refusing to write", completed.stdout)

    def test_value_table_and_alarm_labels_resolve_from_one_definition(self) -> None:
        localization = _load_module(
            "kwb_localization_values_test",
            INTEGRATION_ROOT / "config_localization.py",
        )
        tables = {
            "system_ein_aus_t": {
                "0": {"de": "Aus", "en": "Off"},
                "1": {"de": "Ein", "en": "On"},
            }
        }
        alarm = {
            "starting_address": 7,
            "alarm_id": "0.7",
            "description": {"de": "Batterie leer", "en": "Battery empty"},
        }

        self.assertEqual(
            {"0": "Aus", "1": "Ein"},
            localization.localize_value_tables(tables, "de")["system_ein_aus_t"],
        )
        self.assertEqual(
            {"0": "Off", "1": "On"},
            localization.localize_value_tables(tables, "en")["system_ein_aus_t"],
        )
        self.assertEqual(
            "Batterie leer",
            localization.localize_alarm_codes([alarm], "de")[0]["description"],
        )
        self.assertEqual(
            "Battery empty",
            localization.localize_alarm_codes([alarm], "en")[0]["description"],
        )
        sys.modules.pop("kwb_localization_values_test", None)


class EquipmentSelectionTests(unittest.TestCase):
    """Cover data-driven equipment prefixes and instance selection."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.previous_aiofiles = sys.modules.get("aiofiles")
        sys.modules["aiofiles"] = types.SimpleNamespace(open=None)
        cls.manager_module = _load_module(
            "kwb_register_manager_test",
            INTEGRATION_ROOT / "async_modular_register_manager.py",
        )
        cls.localization_module = _load_module(
            "kwb_config_localization_test",
            INTEGRATION_ROOT / "config_localization.py",
        )
        cls.version_module = _load_module(
            "kwb_version_manager_test",
            INTEGRATION_ROOT / "version_manager.py",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("kwb_register_manager_test", None)
        sys.modules.pop("kwb_config_localization_test", None)
        sys.modules.pop("kwb_version_manager_test", None)
        if cls.previous_aiofiles is None:
            sys.modules.pop("aiofiles", None)
        else:
            sys.modules["aiofiles"] = cls.previous_aiofiles

    def test_first_available_circulation_slot_is_selected(self) -> None:
        cases = [
            ("v21.4.0", "de", "Zirk 1"),
            ("v21.4.0", "en", "Circ 1"),
            ("v25.4.0", "de", "Zirk 0"),
            ("v25.4.0", "en", "Circ 0"),
        ]

        for version, language, expected_index in cases:
            with self.subTest(version=version, language=language):
                config_dir = CONFIG_ROOT / version
                registers = [
                    self.localization_module.localize_register(register, language)
                    for register in _load_registers(
                        config_dir / "equipment" / "circulation.json"
                    )
                ]
                manager = self.manager_module.AsyncModularRegisterManager(
                    config_path=str(config_dir), language=language
                )
                manager._equipment_cache["circulation"] = registers

                selected = asyncio.run(
                    manager.get_equipment_registers(
                        "circulation", "UserLevel", count=1
                    )
                )

                self.assertTrue(selected)
                self.assertEqual({expected_index}, {reg["index"] for reg in selected})

    def test_version_config_path_is_language_neutral(self) -> None:
        manager = self.version_module.VersionManager(
            INTEGRATION_ROOT / "config"
        )
        german = manager.get_config_path("25.7.1", "de")
        english = manager.get_config_path("25.7.1", "en")
        self.assertEqual(german, english)
        self.assertEqual(CONFIG_ROOT / "v25.7.1", german)

    def test_runtime_register_membership_is_identical_in_german_and_english(self) -> None:
        version_dir = CONFIG_ROOT / "v25.7.1"
        universal = _load_registers(version_dir / "modbus_registers.json")
        easyair = _load_registers(version_dir / "devices/kwb_easyair_plus.json")

        def load(language: str) -> list[dict]:
            manager = self.manager_module.AsyncModularRegisterManager(
                config_path=str(version_dir), language=language
            )
            manager._initialized = True
            manager._universal_registers = [
                self.localization_module.localize_register(register, language)
                for register in universal
            ]
            manager._device_cache["KWB EasyAir Plus"] = [
                self.localization_module.localize_register(register, language)
                for register in easyair
            ]
            return asyncio.run(
                manager.get_all_registers(
                    "UserLevel", device_type="KWB EasyAir Plus"
                )
            )

        german = load("de")
        english = load("en")
        identity = lambda register: (
            register.get("parameter"),
            register.get("starting_address"),
            register.get("entity_id"),
            f"192.0.2.10_1_{register.get('entity_id')}",
        )
        self.assertEqual([identity(register) for register in german], [
            identity(register) for register in english
        ])
        self.assertEqual(len(german), len(english))
        self.assertTrue(
            any(
                de_register["name"] != en_register["name"]
                for de_register, en_register in zip(german, english)
            )
        )

        missing_english = next(
            register
            for register in easyair
            if set(register.get("name", {})) == {"de"}
        )
        address = missing_english["starting_address"]
        german_only_runtime = next(
            register for register in german if register["starting_address"] == address
        )
        english_fallback_runtime = next(
            register for register in english if register["starting_address"] == address
        )
        self.assertEqual(german_only_runtime["name"], english_fallback_runtime["name"])
        self.assertEqual(
            german_only_runtime["entity_id"], english_fallback_runtime["entity_id"]
        )

    def test_all_firmware_device_maps_are_language_invariant(self) -> None:
        """Every practical device map must expose one technical identity set."""
        logger = self.manager_module._LOGGER
        logger_was_disabled = logger.disabled
        logger.disabled = True
        self.addCleanup(setattr, logger, "disabled", logger_was_disabled)

        identity_fields = (
            "parameter",
            "starting_address",
            "entity_id",
            "equipment_group",
            "equipment_instance",
            "equipment_subindex",
        )
        errors = []

        for version_dir in sorted(CONFIG_ROOT.glob("v*")):
            universal = _load_registers(version_dir / "modbus_registers.json")
            equipment_sources = {
                key: _load_registers(version_dir / "equipment" / config["filename"])
                for key, config in (
                    self.manager_module.AsyncModularRegisterManager
                    .EQUIPMENT_KEY_CONFIG.items()
                )
                if (version_dir / "equipment" / config["filename"]).exists()
            }
            equipment_config = {key: 100 for key in equipment_sources}

            for device_file in sorted((version_dir / "devices").glob("*.json")):
                device_key = device_file.stem

                def load(language: str) -> list[tuple]:
                    manager = self.manager_module.AsyncModularRegisterManager(
                        config_path=str(version_dir), language=language
                    )
                    manager._initialized = True
                    manager._universal_registers = [
                        self.localization_module.localize_register(register, language)
                        for register in universal
                    ]
                    manager._device_cache[device_key] = [
                        self.localization_module.localize_register(register, language)
                        for register in _load_registers(device_file)
                    ]
                    manager._equipment_cache.update({
                        key: [
                            self.localization_module.localize_register(
                                register, language
                            )
                            for register in registers
                        ]
                        for key, registers in equipment_sources.items()
                    })
                    runtime_registers = asyncio.run(
                        manager.get_all_registers(
                            "UserLevel",
                            equipment_config=equipment_config,
                            device_type=device_key,
                        )
                    )
                    return [
                        (
                            *(register.get(field) for field in identity_fields),
                            f"192.0.2.10_1_{register.get('entity_id')}",
                        )
                        for register in runtime_registers
                    ]

                german = load("de")
                english = load("en")
                if german != english:
                    errors.append(
                        f"{version_dir.name}/{device_file.name}: "
                        f"de={len(german)} en={len(english)}"
                    )

        self.assertEqual([], errors, "\n".join(errors))

    def test_every_shipped_equipment_prefix_selects_first_instance(self) -> None:
        errors = []

        for version_dir in sorted(CONFIG_ROOT.glob("v*")):
            if not version_dir.is_dir():
                continue
            for language in ("de", "en"):
                for equipment_key, config in (
                    self.manager_module.AsyncModularRegisterManager.EQUIPMENT_KEY_CONFIG.items()
                ):
                    path = version_dir / "equipment" / config["filename"]
                    if not path.exists():
                        continue

                    source_registers = [
                        self.localization_module.localize_register(register, language)
                        for register in _load_registers(path)
                    ]
                    manager = self.manager_module.AsyncModularRegisterManager(
                        config_path=str(version_dir), language=language
                    )
                    manager._equipment_cache[equipment_key] = source_registers
                    selected = asyncio.run(
                        manager.get_equipment_registers(
                            equipment_key, "UserLevel", count=1
                        )
                    )

                    source_prefixes = {
                        register["equipment_group"]
                        for register in source_registers
                        if register.get("equipment_group")
                    }
                    selected_prefixes = {
                        register["equipment_group"]
                        for register in selected
                        if register.get("equipment_group")
                    }
                    if not selected or source_prefixes != selected_prefixes:
                        errors.append(
                            f"{version_dir.name}/{language}/{equipment_key}: "
                            f"{source_prefixes} -> {selected_prefixes}"
                        )

        self.assertEqual([], errors, "\n".join(errors))

    def test_english_equipment_aliases_and_transfer_stations(self) -> None:
        config_dir = CONFIG_ROOT / "v25.4.0"
        expected = {
            "boiler_sequence": {"B 1"},
            "dhw_storage": {"DHWC 1"},
            "heat_meters": {"HQM 0"},
            "buffer_storage": {"BUF 0", "FP 0"},
            "transfer_stations": {"TS 1"},
        }

        for equipment_key, expected_indices in expected.items():
            with self.subTest(equipment_key=equipment_key):
                config = (
                    self.manager_module.AsyncModularRegisterManager
                    .EQUIPMENT_KEY_CONFIG[equipment_key]
                )
                source_registers = [
                    self.localization_module.localize_register(register, "en")
                    for register in _load_registers(
                        config_dir / "equipment" / config["filename"]
                    )
                ]
                manager = self.manager_module.AsyncModularRegisterManager(
                    config_path=str(config_dir), language="en"
                )
                manager._equipment_cache[equipment_key] = source_registers
                selected = asyncio.run(
                    manager.get_equipment_registers(
                        equipment_key, "UserLevel", count=1
                    )
                )

                self.assertEqual(
                    expected_indices,
                    {register.get("index", "") for register in selected if register.get("index")},
                )

    def test_feature_level_equipment_registers_are_not_dropped(self) -> None:
        """Blank indexes are feature-level entries, not missing equipment slots."""
        for version, language in (("v21.4.0", "de"), ("v25.7.1", "en")):
            with self.subTest(version=version, language=language):
                config_dir = CONFIG_ROOT / version
                source_registers = [
                    self.localization_module.localize_register(register, language)
                    for register in _load_registers(
                        config_dir / "equipment" / "boiler_sequence.json"
                    )
                ]
                manager = self.manager_module.AsyncModularRegisterManager(
                    config_path=str(config_dir), language=language
                )
                manager._equipment_cache["boiler_sequence"] = source_registers
                selected = asyncio.run(
                    manager.get_equipment_registers(
                        "boiler_sequence", "UserLevel", count=1
                    )
                )

                feature_level_addresses = {
                    register["starting_address"]
                    for register in source_registers
                    if not register.get("index")
                    and "read" in register.get("user_level", "").lower()
                }
                self.assertTrue(feature_level_addresses)
                self.assertTrue(
                    feature_level_addresses.issubset(
                        {register["starting_address"] for register in selected}
                    )
                )

    def test_shipped_equipment_indexes_are_instance_indexes_or_blank(self) -> None:
        """Non-blank malformed indexes would otherwise hide equipment entities."""
        errors = []
        for path in sorted(CONFIG_ROOT.glob("v*/equipment/*.json")):
            for register in _load_registers(path):
                for language in ("de", "en"):
                    index = register.get("index", {}).get(language, "")
                    if not index:
                        continue
                    if (
                        self.manager_module.AsyncModularRegisterManager
                        ._parse_equipment_index(index)
                        is None
                    ):
                        errors.append(
                            f"{path.relative_to(CONFIG_ROOT)} address "
                            f"{register.get('starting_address')} {language}: {index!r}"
                        )
        self.assertEqual([], errors, "\n".join(errors))

    def test_final_address_validation_applies_to_every_register_source(self) -> None:
        """Only add_registers() decides whether a source address is valid."""
        def collect(source: str, starting_address: object) -> tuple[list[dict], dict]:
            manager = self.manager_module.AsyncModularRegisterManager()
            manager._initialized = True
            register = {
                "starting_address": starting_address,
                "entity_id": f"{source}_register",
                "parameter": f"{source}.parameter",
                "name": f"{source} register",
                "user_level": "read",
            }
            if source == "equipment":
                register["index"] = "C 1"
            if source == "universal":
                manager._universal_registers = [register]
                registers = asyncio.run(manager.get_all_registers("UserLevel"))
            elif source == "device":
                manager._device_cache["KWB Easyfire"] = [register]
                registers = asyncio.run(
                    manager.get_all_registers("UserLevel", device_type="KWB Easyfire")
                )
            else:
                manager._equipment_cache["circulation"] = [register]
                registers = asyncio.run(
                    manager.get_all_registers(
                        "UserLevel", equipment_config={"circulation": 1}
                    )
                )
            return registers, register

        for source in ("universal", "device", "equipment"):
            for original, expected in ((0, 0), ("0", 0), ("123", 123)):
                with self.subTest(source=source, address=original):
                    registers, source_register = collect(source, original)
                    self.assertEqual([expected], [reg["starting_address"] for reg in registers])
                    self.assertEqual(original, source_register["starting_address"])

            for invalid in (None, "", "   ", "invalid", -1, "-1", {}):
                with self.subTest(source=source, address=invalid):
                    with self.assertLogs(self.manager_module.__name__, "WARNING") as logs:
                        registers, _source_register = collect(source, invalid)
                    self.assertEqual([], registers)
                    warning = "\n".join(logs.output)
                    self.assertIn("invalid starting_address", warning)
                    self.assertIn(repr(invalid), warning)

    def test_invalid_addresses_never_reach_entity_id_collision_repair(self) -> None:
        manager = self.manager_module.AsyncModularRegisterManager()
        manager._initialized = True
        manager._universal_registers = [
            {"starting_address": 10, "entity_id": "foo", "name": "Valid", "user_level": "read"},
            {"starting_address": None, "entity_id": "foo", "name": "Invalid", "user_level": "read"},
        ]

        with self.assertLogs(self.manager_module.__name__, "WARNING") as logs:
            registers = asyncio.run(manager.get_all_registers("UserLevel"))

        self.assertEqual(["foo"], [register["entity_id"] for register in registers])
        self.assertNotIn("foo_register_None", "\n".join(logs.output))

    def test_runtime_entity_id_collisions_are_repaired_deterministically(self) -> None:
        manager = self.manager_module.AsyncModularRegisterManager()
        manager._initialized = True
        manager._universal_registers = [
            {"starting_address": 10, "entity_id": "shared", "name": "First", "user_level": "read"},
        ]
        manager._device_cache["KWB Easyfire"] = [
            {"starting_address": 20, "entity_id": "shared", "name": "Second", "user_level": "read"},
            # This collides with the fallback above and must get a distinct ID.
            {
                "starting_address": 30,
                "entity_id": "shared_register_20",
                "name": "Third",
                "user_level": "read",
            },
        ]

        with self.assertLogs(self.manager_module.__name__, "WARNING") as logs:
            first_run = asyncio.run(
                manager.get_all_registers("UserLevel", device_type="KWB Easyfire")
            )
            second_run = asyncio.run(
                manager.get_all_registers("UserLevel", device_type="KWB Easyfire")
            )

        self.assertEqual([10, 20, 30], [reg["starting_address"] for reg in first_run])
        self.assertEqual(
            ["shared", "shared_register_20", "shared_register_20_register_30"],
            [reg["entity_id"] for reg in first_run],
        )
        self.assertEqual(3, len({reg["entity_id"] for reg in first_run}))
        self.assertEqual(first_run, second_run)
        self.assertIn("using 'shared_register_20'", "\n".join(logs.output))
        self.assertIn("using 'shared_register_20_register_30'", "\n".join(logs.output))
        # The repair must not rewrite source configuration that may be reused.
        self.assertEqual("shared", manager._device_cache["KWB Easyfire"][0]["entity_id"])

    def test_entity_id_collision_uses_register_address_suffix_when_needed(self) -> None:
        manager = self.manager_module.AsyncModularRegisterManager()
        manager._initialized = True
        manager._universal_registers = [
            {"starting_address": 10, "entity_id": "shared", "name": "First", "user_level": "read"},
            {
                "starting_address": 30,
                "entity_id": "shared_register_20",
                "name": "Existing fallback",
                "user_level": "read",
            },
        ]
        manager._device_cache["KWB Easyfire"] = [
            {"starting_address": 20, "entity_id": "shared", "name": "Third", "user_level": "read"},
        ]

        with self.assertLogs(self.manager_module.__name__, "WARNING") as logs:
            first_run = asyncio.run(
                manager.get_all_registers("UserLevel", device_type="KWB Easyfire")
            )
            second_run = asyncio.run(
                manager.get_all_registers("UserLevel", device_type="KWB Easyfire")
            )

        self.assertEqual([10, 30, 20], [reg["starting_address"] for reg in first_run])
        self.assertEqual(
            ["shared", "shared_register_20", "shared_register_20_2"],
            [reg["entity_id"] for reg in first_run],
        )
        self.assertEqual(first_run, second_run)
        self.assertIn("using 'shared_register_20_2'", "\n".join(logs.output))

    def test_conflicting_duplicate_addresses_are_reported_and_deduplicated(self) -> None:
        manager = self.manager_module.AsyncModularRegisterManager()
        manager._initialized = True
        manager._universal_registers = [
            {
                "starting_address": 10,
                "entity_id": "first",
                "parameter": "A",
                "name": "First",
                "user_level": "read",
            },
        ]
        manager._device_cache["KWB Easyfire"] = [
            {
                "starting_address": 10,
                "entity_id": "second",
                "parameter": "B",
                "name": "Second",
                "user_level": "read",
            },
        ]

        with self.assertLogs(self.manager_module.__name__, "WARNING") as logs:
            registers = asyncio.run(
                manager.get_all_registers("UserLevel", device_type="KWB Easyfire")
            )

        self.assertEqual(["first"], [register["entity_id"] for register in registers])
        self.assertIn("conflicting duplicate register at address 10", "\n".join(logs.output))


class LanguageReloadTests(unittest.TestCase):
    """Verify localized runtime state is rebuilt when the option changes."""

    def test_explicit_language_changes_reload_in_both_directions(self) -> None:
        module_names = (
            "custom_components",
            "custom_components.kwb_heating",
            "custom_components.kwb_heating.const",
            "custom_components.kwb_heating.coordinator",
            "custom_components.kwb_heating.fuel_split",
            "custom_components.kwb_heating.fuel_split_entity_ids",
            "custom_components.kwb_heating.register_utils",
            "homeassistant",
            "homeassistant.config_entries",
            "homeassistant.core",
            "voluptuous",
        )
        saved_modules = {name: sys.modules.get(name) for name in module_names}

        try:
            package = types.ModuleType("custom_components")
            package.__path__ = []
            integration_package = types.ModuleType("custom_components.kwb_heating")
            integration_package.__path__ = [str(INTEGRATION_ROOT)]
            constants = types.ModuleType("custom_components.kwb_heating.const")
            constants.CONF_LANGUAGE = "language"
            constants.DOMAIN = "kwb_heating"
            constants.PLATFORMS = []
            constants.EQUIPMENT_KEYS = ["heating_circuits"]
            coordinator_module = types.ModuleType(
                "custom_components.kwb_heating.coordinator"
            )
            coordinator_module.KWBDataUpdateCoordinator = object

            homeassistant = types.ModuleType("homeassistant")
            config_entries = types.ModuleType("homeassistant.config_entries")
            config_entries.ConfigEntry = object
            ha_core = types.ModuleType("homeassistant.core")
            ha_core.HomeAssistant = object
            voluptuous = types.ModuleType("voluptuous")
            voluptuous.ALLOW_EXTRA = object()
            voluptuous.Schema = lambda *args, **kwargs: (args, kwargs)
            sys.modules.update({
                "custom_components": package,
                "custom_components.kwb_heating": integration_package,
                "custom_components.kwb_heating.const": constants,
                "custom_components.kwb_heating.coordinator": coordinator_module,
                "homeassistant": homeassistant,
                "homeassistant.config_entries": config_entries,
                "homeassistant.core": ha_core,
                "voluptuous": voluptuous,
            })

            module_name = "custom_components.kwb_heating.init_language_test"
            integration = types.ModuleType(module_name)
            integration.__file__ = str(INTEGRATION_ROOT / "__init__.py")
            integration.__package__ = "custom_components.kwb_heating"
            sys.modules[module_name] = integration
            exec(
                compile(
                    (INTEGRATION_ROOT / "__init__.py").read_text(encoding="utf-8"),
                    integration.__file__,
                    "exec",
                ),
                integration.__dict__,
            )

            for old_language, new_language in (("de", "en"), ("en", "de")):
                with self.subTest(old=old_language, new=new_language):
                    calls = {"reload": [], "update": 0, "refresh": 0}

                    class Coordinator:
                        config = {
                            "language": old_language,
                            "heating_circuits": 1,
                            "access_level": "UserLevel",
                        }

                        async def async_update_config(self, _data, _options):
                            calls["update"] += 1

                        async def async_request_refresh(self):
                            calls["refresh"] += 1

                    class ConfigEntries:
                        async def async_reload(self, entry_id):
                            calls["reload"].append(entry_id)

                    entry = types.SimpleNamespace(
                        entry_id="entry-1",
                        data={
                            "language": old_language,
                            "heating_circuits": 1,
                            "access_level": "UserLevel",
                        },
                        options={"language": new_language},
                    )
                    hass = types.SimpleNamespace(
                        data={"kwb_heating": {"entry-1": Coordinator()}},
                        config_entries=ConfigEntries(),
                    )

                    asyncio.run(integration.async_update_options(hass, entry))
                    self.assertEqual(["entry-1"], calls["reload"])
                    self.assertEqual(0, calls["update"])
                    self.assertEqual(0, calls["refresh"])
        finally:
            sys.modules.pop(
                "custom_components.kwb_heating.init_language_test", None
            )
            for name, module in saved_modules.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module


class SensorPlatformTests(unittest.TestCase):
    """Exercise register and computed sensors without a Home Assistant install."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module_names = (
            "custom_components",
            "custom_components.kwb_heating",
            "custom_components.kwb_heating.const",
            "custom_components.kwb_heating.coordinator",
            "custom_components.kwb_heating.entity",
            "custom_components.kwb_heating.fuel_split",
            "custom_components.kwb_heating.fuel_split_entity_ids",
            "custom_components.kwb_heating.icon_utils",
            "custom_components.kwb_heating.register_utils",
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.sensor",
            "homeassistant.config_entries",
            "homeassistant.const",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.entity_platform",
            "homeassistant.helpers.entity",
            "homeassistant.helpers.update_coordinator",
            "homeassistant.helpers.restore_state",
        )
        cls.saved_modules = {
            name: sys.modules.get(name) for name in cls.module_names
        }

        package = types.ModuleType("custom_components")
        package.__path__ = []
        integration_package = types.ModuleType("custom_components.kwb_heating")
        integration_package.__path__ = [str(INTEGRATION_ROOT)]
        constants = types.ModuleType("custom_components.kwb_heating.const")
        constants.DOMAIN = "kwb_heating"
        coordinator_module = types.ModuleType("custom_components.kwb_heating.coordinator")
        coordinator_module.KWBDataUpdateCoordinator = object

        class KWBBaseEntity:
            def __init__(self, coordinator, register, _platform):
                self.coordinator = coordinator
                self._register = register
                self._address = register.get("starting_address")

            def _build_static_attrs(self):
                return {}

        entity_module = types.ModuleType("custom_components.kwb_heating.entity")
        entity_module.KWBBaseEntity = KWBBaseEntity
        icon_module = types.ModuleType("custom_components.kwb_heating.icon_utils")
        icon_module.get_entity_icon = lambda _register, _platform: "mdi:gauge"

        homeassistant = types.ModuleType("homeassistant")
        components = types.ModuleType("homeassistant.components")
        sensor_module = types.ModuleType("homeassistant.components.sensor")

        class SensorEntity:
            async def async_added_to_hass(self):
                return None

            def async_on_remove(self, remove_callback):
                self.remove_callback = remove_callback

            def async_write_ha_state(self):
                self.write_count = getattr(self, "write_count", 0) + 1

        sensor_module.SensorEntity = SensorEntity
        sensor_module.SensorDeviceClass = types.SimpleNamespace(
            TIMESTAMP="timestamp", ENERGY="energy"
        )
        sensor_module.SensorStateClass = types.SimpleNamespace(
            MEASUREMENT="measurement", TOTAL="total"
        )
        config_entries = types.ModuleType("homeassistant.config_entries")
        config_entries.ConfigEntry = object
        ha_const = types.ModuleType("homeassistant.const")
        ha_const.CONF_HOST = "host"
        ha_const.CONF_PORT = "port"
        ha_const.Platform = types.SimpleNamespace(
            SENSOR="sensor", NUMBER="number", SELECT="select", SWITCH="switch"
        )
        ha_const.UnitOfEnergy = types.SimpleNamespace(KILO_WATT_HOUR="kWh")
        ha_core = types.ModuleType("homeassistant.core")
        ha_core.HomeAssistant = object
        ha_core.callback = lambda function: function
        helpers = types.ModuleType("homeassistant.helpers")
        entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
        entity_platform.AddEntitiesCallback = object
        entity_helper = types.ModuleType("homeassistant.helpers.entity")
        entity_helper.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic")
        update_coordinator = types.ModuleType(
            "homeassistant.helpers.update_coordinator"
        )

        class CoordinatorEntity:
            def __init__(self, coordinator):
                self.coordinator = coordinator
                self.write_count = 0

            @property
            def available(self):
                return self.coordinator.last_update_success

            def async_write_ha_state(self):
                self.write_count += 1

        update_coordinator.CoordinatorEntity = CoordinatorEntity
        update_coordinator.DataUpdateCoordinator = object
        update_coordinator.UpdateFailed = RuntimeError
        restore_state = types.ModuleType("homeassistant.helpers.restore_state")

        class RestoreEntity:
            async def async_added_to_hass(self):
                return None

            async def async_get_last_state(self):
                return None

        restore_state.RestoreEntity = RestoreEntity
        sys.modules.update({
            "custom_components": package,
            "custom_components.kwb_heating": integration_package,
            "custom_components.kwb_heating.const": constants,
            "custom_components.kwb_heating.coordinator": coordinator_module,
            "custom_components.kwb_heating.entity": entity_module,
            "custom_components.kwb_heating.icon_utils": icon_module,
            "homeassistant": homeassistant,
            "homeassistant.components": components,
            "homeassistant.components.sensor": sensor_module,
            "homeassistant.config_entries": config_entries,
            "homeassistant.const": ha_const,
            "homeassistant.core": ha_core,
            "homeassistant.helpers": helpers,
            "homeassistant.helpers.entity_platform": entity_platform,
            "homeassistant.helpers.entity": entity_helper,
            "homeassistant.helpers.update_coordinator": update_coordinator,
            "homeassistant.helpers.restore_state": restore_state,
        })
        cls.sensor_module = _load_module(
            "custom_components.kwb_heating.sensor_firewood_test",
            INTEGRATION_ROOT / "sensor.py",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("custom_components.kwb_heating.sensor_firewood_test", None)
        for name, module in cls.saved_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def _setup(
        self,
        device_type: str,
        registers: list[dict],
        data=None,
        tracker=None,
        language="en",
        device_prefix="KWB",
        device_area=None,
        entity_registry=None,
    ) -> list:
        async def ensure_initialized():
            return None

        coordinator = types.SimpleNamespace(
            _registers=registers,
            registers=registers,
            config={"device_type": device_type},
            access_level="UserLevel",
            ensure_initialized=ensure_initialized,
            register_manager=types.SimpleNamespace(_language=language, alarm_codes=[]),
            host="192.0.2.10",
            slave_id=1,
            device_name_prefix=device_prefix,
            sanitize_for_entity_id=lambda value: value.lower(),
            device_info={},
            data=data or {},
            last_update_success=True,
            fuel_split_tracker=tracker,
        )
        entities = []
        hass = types.SimpleNamespace(
            data={"kwb_heating": {"entry-1": coordinator}}
        )
        entry = types.SimpleNamespace(entry_id="entry-1")

        def add_entities(new_entities):
            entities.extend(new_entities)
            if entity_registry is None:
                return
            for entity in new_entities:
                entity_id = getattr(entity, "entity_id", None)
                if entity_id is None:
                    # Model the 2026.8 default area/device/entity-name path so
                    # this test fails in the same way as the live deployment.
                    object_id = "_".join(
                        part
                        for part in (
                            device_area,
                            device_prefix,
                            getattr(entity, "_attr_name", None),
                        )
                        if part
                    ).lower()
                    object_id = (
                        object_id.replace("ä", "a")
                        .replace("ö", "o")
                        .replace("ü", "u")
                        .replace("ß", "ss")
                        .replace("-", "_")
                        .replace(" ", "_")
                    )
                    entity_id = f"sensor.{object_id}"
                    entity.entity_id = entity_id
                entity_registry[entity._attr_unique_id] = types.SimpleNamespace(
                    entity_id=entity_id,
                    unique_id=entity._attr_unique_id,
                    name=entity._attr_name,
                )

        asyncio.run(
            self.sensor_module.async_setup_entry(hass, entry, add_entities)
        )
        return entities

    async def _exercise_alarm_poll(self, later_response, expected_alarms):
        """Poll the real client and coordinator through the sensor setup path."""
        package = "custom_components.kwb_heating"
        with patch.dict(sys.modules):
            _load_module(f"{package}.const", INTEGRATION_ROOT / "const.py")
            for name, class_name in (
                ("data_conversion", "KWBDataConverter"),
                ("async_modular_register_manager", "AsyncModularRegisterManager"),
                ("version_manager", "VersionManager"),
                ("language_manager", "LanguageManager"),
            ):
                module_name = f"{package}.{name}"
                module = types.ModuleType(module_name)
                setattr(module, class_name, object)
                sys.modules[module_name] = module
            sys.modules["pymodbus.client"] = types.SimpleNamespace(AsyncModbusTcpClient=object)

            class ModbusException(Exception):
                pass

            sys.modules["pymodbus.exceptions"] = types.SimpleNamespace(
                ModbusException=ModbusException
            )
            client_module = _load_module(
                f"{package}.modbus_client", INTEGRATION_ROOT / "modbus_client.py"
            )
            coordinator_module = _load_module(
                f"{package}.coordinator", INTEGRATION_ROOT / "coordinator.py"
            )
            localization = _load_module(
                f"{package}.config_localization", INTEGRATION_ROOT / "config_localization.py"
            )

        def response(*, error=False, **payload):
            return types.SimpleNamespace(isError=lambda: error, **payload)

        client = client_module.KWBModbusClient(slave_id=7)
        calls = []

        async def read_input_registers(address, *, count, device_id):
            self.assertTrue(client._lock.locked())
            self.assertEqual((address, count, device_id), (128, 1, 7))
            return response(registers=[42])

        async def read_discrete_inputs(address, *, count, device_id):
            self.assertTrue(client._lock.locked())
            calls.append((address, count, device_id))
            if address == 7:
                # A later error must discard any alarms already read.
                active = expected_alarms is None
                return response(bits=[active] + [False] * 7)
            return later_response(response)

        client._client = types.SimpleNamespace(
            read_input_registers=read_input_registers,
            read_discrete_inputs=read_discrete_inputs,
        )
        client._connected = True
        firmware = INTEGRATION_ROOT / "config/versions/v26.6.1/alarm_codes.json"
        alarm_codes = json.loads(firmware.read_text(encoding="utf-8"))["alarm_codes"][:4]
        entry = types.SimpleNamespace(entry_id="entry-1")
        cls = coordinator_module.KWBDataUpdateCoordinator
        coordinator = cls.__new__(cls)
        coordinator.entry = entry
        coordinator.config = {}
        coordinator.connection_type = "tcp"
        coordinator.host = "192.0.2.10"
        coordinator.slave_id = 7
        coordinator.detected_version = "26.6.1"
        coordinator.access_level = "UserLevel"
        coordinator.fuel_split_tracker = None
        coordinator.modbus_client = client
        coordinator.register_manager = types.SimpleNamespace(
            alarm_codes=localization.localize_alarm_codes(alarm_codes, "de")
        )
        # Deliberately reuse a numeric address from the discrete input space.
        coordinator._registers = [
            {"starting_address": 128, "data_type": "04", "name": "Measurement"}
        ]
        coordinator._process_register_value = lambda register, value: {"value": value}
        coordinator.last_update_success = True
        coordinator.data = await coordinator._async_update_data()

        entities = []
        hass = types.SimpleNamespace(data={"kwb_heating": {entry.entry_id: coordinator}})
        await self.sensor_module.async_setup_entry(hass, entry, entities.extend)
        (sensor,) = entities
        self.assertIsInstance(sensor, self.sensor_module.KWBOpenAlarmsSensor)
        self.assertEqual(calls, [(7, 1, 7), (128, 3, 7)])
        self.assertEqual(coordinator.data[128], {"value": 42})
        if expected_alarms is None:
            self.assertFalse(sensor.available)
            self.assertIsNone(sensor.native_value)
            self.assertIsNone(sensor.extra_state_attributes)
        else:
            self.assertTrue(sensor.available)
            self.assertEqual(sensor.native_value, len(expected_alarms))
            self.assertEqual(sensor.extra_state_attributes, {"open_alarms": expected_alarms})

    def test_reports_multiple_open_alarms_with_localized_descriptions(self):
        expected = [
            {"alarm_id": "1.0", "description": "Temperatur im Abgas nach Zündung nicht erreicht 1!"},
            {"alarm_id": "1.2", "description": "Zündversuche erfolglos! (Pellets)"},
        ]
        asyncio.run(self._exercise_alarm_poll(
            lambda response: response(bits=[True, False, True]), expected
        ))

    def test_no_open_alarms_is_an_available_empty_list(self):
        asyncio.run(self._exercise_alarm_poll(
            lambda response: response(bits=[False, False, False]), []
        ))

    def test_alarm_read_failure_preserves_measurements(self):
        for later_response in (
            lambda response: response(error=True),
            lambda response: response(bits=[True]),
        ):
            with self.subTest(later_response=later_response):
                asyncio.run(self._exercise_alarm_poll(later_response, None))

    @staticmethod
    def _firewood_register(address: object = 9000) -> dict:
        return {
            "parameter": "CF2.kesselstatus_anzeige_sh",
            "starting_address": address,
            "user_level": "readwrite",
        }

    def test_register_exists_uses_actual_address(self) -> None:
        entities = self._setup(
            "Completely New Device",
            [self._firewood_register("9000")],
            {9000: {"raw_value": 41}, 8212: {"raw_value": 0}},
        )
        firewood = self.assert_single_firewood(entities)
        self.assertEqual(9000, firewood._firewood_status_address)
        self.assertEqual("sensor.kwb_last_firewood_fire", firewood.entity_id)
        self.assertFalse(hasattr(firewood, "_attr_entity_id"))
        self.assertEqual(
            "kwb_heating_192.0.2.10_1_kwb_last_firewood_fire",
            firewood._attr_unique_id,
        )
        firewood._handle_coordinator_update()
        self.assertTrue(firewood._was_firewood_active)
        self.assertEqual(41, firewood.extra_state_attributes["boiler_status_raw"])

    def test_register_absent_does_not_create_sensor(self) -> None:
        self.assertEqual([], self._setup("Unknown Device", []))

    def test_device_name_is_irrelevant_when_register_exists(self) -> None:
        entities = self._setup("Future Hybrid Model", [self._firewood_register()])
        self.assert_single_firewood(entities)

    def test_old_firewood_model_without_register_is_not_a_false_positive(self) -> None:
        self.assertEqual([], self._setup("KWB CF 2", []))

    def test_shared_tracker_creates_three_correctly_classified_sensors(self) -> None:
        tracker = types.SimpleNamespace(
            pellet_kwh=1.0,
            log_wood_kwh=2.0,
            unattributed_kwh=3.0,
            has_source_baseline=True,
            diagnostic_attributes=lambda: {"source_reset_count": 0},
        )
        entities = self._setup("Future Device", [], tracker=tracker)
        fuel_entities = [
            entity
            for entity in entities
            if isinstance(entity, self.sensor_module.KWBFuelSplitEnergySensor)
        ]
        self.assertEqual(3, len(fuel_entities))
        by_kind = {entity.kind: entity for entity in fuel_entities}
        self.assertEqual(1.0, by_kind["pellet"].native_value)
        self.assertEqual(2.0, by_kind["log_wood"].native_value)
        self.assertEqual(3.0, by_kind["unattributed"].native_value)
        for entity in fuel_entities:
            self.assertEqual("energy", entity._attr_device_class)
            self.assertEqual("kWh", entity._attr_native_unit_of_measurement)
            self.assertEqual("total", entity._attr_state_class)
            self.assertFalse(hasattr(entity, "_attr_last_reset"))
        self.assertEqual(
            "diagnostic", by_kind["unattributed"]._attr_entity_category
        )
        self.assertFalse(
            by_kind["unattributed"]._attr_entity_registry_enabled_default
        )

    def test_fuel_sensor_identity_is_language_independent(self) -> None:
        tracker = types.SimpleNamespace(
            pellet_kwh=1.0,
            log_wood_kwh=2.0,
            unattributed_kwh=3.0,
            has_source_baseline=True,
            diagnostic_attributes=lambda: {},
        )
        de = self._setup("Future Device", [], tracker=tracker, language="de")
        en = self._setup("Future Device", [], tracker=tracker, language="en")
        de_fuel = {
            entity.kind: entity
            for entity in de
            if isinstance(entity, self.sensor_module.KWBFuelSplitEnergySensor)
        }
        en_fuel = {
            entity.kind: entity
            for entity in en
            if isinstance(entity, self.sensor_module.KWBFuelSplitEnergySensor)
        }
        self.assertEqual(
            {kind: entity.entity_id for kind, entity in de_fuel.items()},
            {kind: entity.entity_id for kind, entity in en_fuel.items()},
        )
        self.assertEqual(
            {kind: entity._attr_unique_id for kind, entity in de_fuel.items()},
            {kind: entity._attr_unique_id for kind, entity in en_fuel.items()},
        )
        self.assertNotEqual(de_fuel["pellet"]._attr_name, en_fuel["pellet"]._attr_name)

    def test_fuel_sensor_registered_ids_ignore_area_and_localized_names(self) -> None:
        tracker = types.SimpleNamespace(
            pellet_kwh=1.0,
            log_wood_kwh=2.0,
            unattributed_kwh=3.0,
            has_source_baseline=True,
            diagnostic_attributes=lambda: {},
        )
        expected_ids = {
            "pellet": "sensor.heizung_pellet_energy_total",
            "log_wood": "sensor.heizung_log_wood_energy_total",
            "unattributed": "sensor.heizung_fuel_energy_unattributed",
        }
        expected_unique_ids = {
            "pellet": "kwb_heating_192.0.2.10_1_heizung_pellet_energy_total",
            "log_wood": "kwb_heating_192.0.2.10_1_heizung_log_wood_energy_total",
            "unattributed": (
                "kwb_heating_192.0.2.10_1_heizung_fuel_energy_unattributed"
            ),
        }

        registries = {}
        entities_by_language = {}
        for language in ("de", "en"):
            registry = {}
            entities = self._setup(
                "Future Device",
                [],
                tracker=tracker,
                language=language,
                device_prefix="heizung",
                device_area="Heizungsraum",
                entity_registry=registry,
            )
            fuel_entities = {
                entity.kind: entity
                for entity in entities
                if isinstance(entity, self.sensor_module.KWBFuelSplitEnergySensor)
            }
            registries[language] = registry
            entities_by_language[language] = fuel_entities

            self.assertEqual(
                expected_ids,
                {
                    kind: registry[entity._attr_unique_id].entity_id
                    for kind, entity in fuel_entities.items()
                },
            )
            self.assertEqual(
                expected_unique_ids,
                {kind: entity._attr_unique_id for kind, entity in fuel_entities.items()},
            )
            self.assertTrue(
                all(
                    not hasattr(entity, "_attr_entity_id")
                    for entity in fuel_entities.values()
                )
            )

        self.assertEqual(
            {
                "pellet": "Pellet-Energie Gesamt",
                "log_wood": "Stückholz-Energie Gesamt",
                "unattributed": "Nicht zugeordnete Brennstoffenergie",
            },
            {
                kind: entity._attr_name
                for kind, entity in entities_by_language["de"].items()
            },
        )
        self.assertEqual(
            {
                "pellet": "Pellet Energy Total",
                "log_wood": "Log Wood Energy Total",
                "unattributed": "Unattributed Fuel Energy",
            },
            {
                kind: entity._attr_name
                for kind, entity in entities_by_language["en"].items()
            },
        )
        self.assertEqual(
            set(registries["de"]),
            set(registries["en"]),
        )

    @staticmethod
    def _fuel_split_coordinator():
        return types.SimpleNamespace(
            host="192.0.2.10",
            slave_id=1,
            device_name_prefix="heizung",
            sanitize_for_entity_id=lambda value: value.lower(),
        )

    def _add_fuel_split_registry_entry(
        self,
        registry,
        kind,
        entity_id,
        *,
        automatic_entity_id=None,
        config_entry_id="entry-1",
        disabled_by=None,
        entity_category=None,
    ):
        identity_module = sys.modules[
            "custom_components.kwb_heating.fuel_split_entity_ids"
        ]
        unique_id, target_entity_id = identity_module.fuel_split_entity_identity(
            self._fuel_split_coordinator(), kind
        )
        entry = registry.add(
            entity_id,
            id=f"registry-id-{kind}",
            domain="sensor",
            platform="kwb_heating",
            unique_id=unique_id,
            config_entry_id=config_entry_id,
            device_id="device-1",
            disabled_by=disabled_by,
            entity_category=entity_category,
            automatic_entity_id=automatic_entity_id or entity_id,
        )
        return entry, target_entity_id

    def _run_fuel_split_entity_id_migration(self, registry):
        identity_module = sys.modules[
            "custom_components.kwb_heating.fuel_split_entity_ids"
        ]
        registry_module_name = "homeassistant.helpers.entity_registry"
        old_module = sys.modules.get(registry_module_name)
        helpers_module = sys.modules["homeassistant.helpers"]
        had_attribute = hasattr(helpers_module, "entity_registry")
        old_attribute = getattr(helpers_module, "entity_registry", None)
        registry_module = types.ModuleType(registry_module_name)
        registry_module.async_get = lambda _hass: registry
        sys.modules[registry_module_name] = registry_module
        helpers_module.entity_registry = registry_module
        try:
            identity_module.async_migrate_fuel_split_entity_ids(
                types.SimpleNamespace(),
                types.SimpleNamespace(entry_id="entry-1"),
                self._fuel_split_coordinator(),
            )
        finally:
            if old_module is None:
                sys.modules.pop(registry_module_name, None)
            else:
                sys.modules[registry_module_name] = old_module
            if had_attribute:
                helpers_module.entity_registry = old_attribute
            else:
                del helpers_module.entity_registry

    def test_live_fuel_split_registry_ids_are_migrated_idempotently(self) -> None:
        registry = _FakeEntityRegistry()
        old_ids = {
            "pellet": "sensor.heizungsraum_heizung_pellet_energie_gesamt",
            "log_wood": "sensor.heizungsraum_heizung_stuckholz_energie_gesamt",
            "unattributed": (
                "sensor.heizungsraum_heizung_nicht_zugeordnete_brennstoffenergie"
            ),
        }
        disabled_by = {
            "pellet": None,
            "log_wood": "user",
            "unattributed": "integration",
        }
        categories = {
            "pellet": None,
            "log_wood": None,
            "unattributed": "diagnostic",
        }
        target_ids = {}
        original_registry_ids = {}
        fuel_split_store = {
            "key": "kwb_heating.fuel_split.entry-1",
            "pellet_kwh": 12.5,
            "log_wood_kwh": 4.25,
            "unattributed_kwh": 0.5,
        }
        original_store = fuel_split_store.copy()

        for kind, old_entity_id in old_ids.items():
            entry, target_ids[kind] = self._add_fuel_split_registry_entry(
                registry,
                kind,
                old_entity_id,
                disabled_by=disabled_by[kind],
                entity_category=categories[kind],
            )
            original_registry_ids[kind] = entry.id

        self._run_fuel_split_entity_id_migration(registry)
        self.assertEqual(set(target_ids.values()), set(registry.entries))
        self.assertEqual(3, len(registry.update_calls))
        self.assertEqual(original_store, fuel_split_store)

        for kind, target_entity_id in target_ids.items():
            entry = registry.entries[target_entity_id]
            self.assertEqual(original_registry_ids[kind], entry.id)
            self.assertEqual("entry-1", entry.config_entry_id)
            self.assertEqual("device-1", entry.device_id)
            self.assertEqual(disabled_by[kind], entry.disabled_by)
            self.assertEqual(categories[kind], entry.entity_category)
            self.assertEqual(
                1,
                sum(
                    candidate.unique_id == entry.unique_id
                    for candidate in registry.entries.values()
                ),
            )

        self._run_fuel_split_entity_id_migration(registry)
        self.assertEqual(3, len(registry.update_calls))
        self.assertEqual(set(target_ids.values()), set(registry.entries))

    def test_custom_fuel_split_entity_id_is_preserved(self) -> None:
        registry = _FakeEntityRegistry()
        custom_id = "sensor.my_personal_pellet_counter"
        automatic_id = "sensor.heizungsraum_heizung_pellet_energie_gesamt"
        entry, _target = self._add_fuel_split_registry_entry(
            registry,
            "pellet",
            custom_id,
            automatic_entity_id=automatic_id,
        )

        with self.assertLogs(
            "custom_components.kwb_heating.fuel_split_entity_ids", "INFO"
        ) as logs:
            self._run_fuel_split_entity_id_migration(registry)

        self.assertIs(entry, registry.entries[custom_id])
        self.assertEqual([], registry.update_calls)
        self.assertIn("Preserving FuelSplit entity ID", "\n".join(logs.output))

    def test_fuel_split_target_collision_warns_without_appending_suffix(self) -> None:
        registry = _FakeEntityRegistry()
        old_id = "sensor.heizungsraum_heizung_pellet_energie_gesamt"
        fuel_entry, target_id = self._add_fuel_split_registry_entry(
            registry, "pellet", old_id
        )
        unrelated = registry.add(
            target_id,
            id="unrelated-registry-id",
            domain="sensor",
            platform="other_integration",
            unique_id="unrelated-unique-id",
            config_entry_id="other-entry",
            automatic_entity_id=target_id,
        )

        with self.assertLogs(
            "custom_components.kwb_heating.fuel_split_entity_ids", "WARNING"
        ) as logs:
            self._run_fuel_split_entity_id_migration(registry)

        self.assertIs(fuel_entry, registry.entries[old_id])
        self.assertIs(unrelated, registry.entries[target_id])
        self.assertNotIn(f"{target_id}_2", registry.entries)
        self.assertEqual([], registry.update_calls)
        self.assertIn("belongs to another registry entry", "\n".join(logs.output))

    def test_fuel_split_migration_requires_matching_config_entry(self) -> None:
        registry = _FakeEntityRegistry()
        old_id = "sensor.heizungsraum_heizung_pellet_energie_gesamt"
        entry, _target = self._add_fuel_split_registry_entry(
            registry,
            "pellet",
            old_id,
            config_entry_id="different-entry",
        )

        self._run_fuel_split_entity_id_migration(registry)

        self.assertIs(entry, registry.entries[old_id])
        self.assertEqual([], registry.update_calls)

    def assert_single_firewood(self, entities: list):
        firewood = [
            entity
            for entity in entities
            if isinstance(entity, self.sensor_module.KWBLastFirewoodFireSensor)
        ]
        self.assertEqual(1, len(firewood))
        return firewood[0]


class IdentityCompatibilityTests(unittest.TestCase):
    """Execute the production identity paths without a Home Assistant install."""

    def test_existing_noncolliding_entity_and_unique_ids_are_unchanged(self) -> None:
        module_names = (
            "custom_components",
            "custom_components.kwb_heating",
            "custom_components.kwb_heating.const",
            "custom_components.kwb_heating.data_conversion",
            "custom_components.kwb_heating.modbus_client",
            "custom_components.kwb_heating.async_modular_register_manager",
            "custom_components.kwb_heating.version_manager",
            "custom_components.kwb_heating.language_manager",
            "homeassistant",
            "homeassistant.config_entries",
            "homeassistant.const",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.update_coordinator",
        )
        saved_modules = {name: sys.modules.get(name) for name in module_names}

        try:
            custom_components = types.ModuleType("custom_components")
            custom_components.__path__ = []
            integration_package = types.ModuleType("custom_components.kwb_heating")
            integration_package.__path__ = [str(INTEGRATION_ROOT)]
            sys.modules["custom_components"] = custom_components
            sys.modules["custom_components.kwb_heating"] = integration_package

            homeassistant = types.ModuleType("homeassistant")
            config_entries = types.ModuleType("homeassistant.config_entries")
            config_entries.ConfigEntry = object
            ha_const = types.ModuleType("homeassistant.const")
            ha_const.CONF_HOST = "host"
            ha_const.CONF_PORT = "port"
            ha_core = types.ModuleType("homeassistant.core")
            ha_core.HomeAssistant = object
            ha_helpers = types.ModuleType("homeassistant.helpers")
            ha_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")

            class DataUpdateCoordinator:
                pass

            class CoordinatorEntity:
                def __init__(self, coordinator):
                    self.coordinator = coordinator

            ha_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
            ha_coordinator.CoordinatorEntity = CoordinatorEntity
            ha_coordinator.UpdateFailed = RuntimeError
            sys.modules.update({
                "homeassistant": homeassistant,
                "homeassistant.config_entries": config_entries,
                "homeassistant.const": ha_const,
                "homeassistant.core": ha_core,
                "homeassistant.helpers": ha_helpers,
                "homeassistant.helpers.update_coordinator": ha_coordinator,
            })

            constants = types.ModuleType("custom_components.kwb_heating.const")
            for name, value in {
                "DOMAIN": "kwb_heating", "CONF_CONNECTION_TYPE": "connection_type",
                "CONF_SLAVE_ID": "slave_id", "CONF_ACCESS_LEVEL": "access_level",
                "CONF_UPDATE_INTERVAL": "update_interval", "CONF_DEVICE_TYPE": "device_type",
                "CONF_DEVICE_NAME": "device_name", "CONF_SERIAL_PORT": "serial_port",
                "CONF_BAUDRATE": "baudrate", "CONF_PARITY": "parity",
                "CONF_STOPBITS": "stopbits", "CONF_BYTESIZE": "bytesize",
                "EQUIPMENT_KEYS": [], "CONNECTION_TYPE_TCP": "tcp",
                "CONNECTION_TYPE_SERIAL": "serial", "DEFAULT_PORT": 502,
                "DEFAULT_UPDATE_INTERVAL": 30, "DEFAULT_BAUDRATE": 19200,
                "DEFAULT_PARITY": "N", "DEFAULT_STOPBITS": 1, "DEFAULT_BYTESIZE": 8,
            }.items():
                setattr(constants, name, value)
            sys.modules[constants.__name__] = constants

            for module_name, class_name in (
                ("custom_components.kwb_heating.data_conversion", "KWBDataConverter"),
                ("custom_components.kwb_heating.modbus_client", "KWBModbusClient"),
                (
                    "custom_components.kwb_heating.async_modular_register_manager",
                    "AsyncModularRegisterManager",
                ),
                ("custom_components.kwb_heating.version_manager", "VersionManager"),
                ("custom_components.kwb_heating.language_manager", "LanguageManager"),
            ):
                module = types.ModuleType(module_name)
                setattr(module, class_name, object)
                sys.modules[module_name] = module

            coordinator_module = _load_module(
                "custom_components.kwb_heating.coordinator_identity_test",
                INTEGRATION_ROOT / "coordinator.py",
            )
            entity_module = _load_module(
                "custom_components.kwb_heating.entity_identity_test",
                INTEGRATION_ROOT / "entity.py",
            )
            coordinator = types.SimpleNamespace(
                connection_type="tcp",
                host="192.0.2.10",
                slave_id=1,
                config={},
                device_name_prefix="KWB",
                device_info={},
                last_update_success=True,
                data={},
                generate_entity_unique_id=lambda register: (
                    coordinator_module.KWBDataUpdateCoordinator.generate_entity_unique_id(
                        coordinator, register
                    )
                ),
                sanitize_for_entity_id=lambda value: value.lower(),
            )
            for address, published_id in (
                (8201, "boiler_pump_percent"),
                (8282, "boiler_temperature_setpoint_setting"),
                (8257, "full_load_hours_pm"),
            ):
                with self.subTest(entity_id=published_id):
                    register = {
                        "starting_address": address,
                        "entity_id": published_id,
                        "name": published_id.replace("_", " "),
                    }
                    entity = entity_module.KWBBaseEntity(
                        coordinator, register, "sensor"
                    )
                    self.assertEqual(f"sensor.kwb_{published_id}", entity.entity_id)
                    self.assertEqual(
                        f"192.0.2.10_1_{published_id}", entity._attr_unique_id
                    )
        finally:
            sys.modules.pop("custom_components.kwb_heating.coordinator_identity_test", None)
            sys.modules.pop("custom_components.kwb_heating.entity_identity_test", None)
            for name, module in saved_modules.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module


class WiringRegressionTests(unittest.TestCase):
    """Cover integration wiring without importing Home Assistant."""

    def test_access_level_selectors_preserve_legacy_runtime_values(self) -> None:
        const_tree = ast.parse(
            (INTEGRATION_ROOT / "const.py").read_text(encoding="utf-8")
        )
        access_levels_node = next(
            node.value
            for node in const_tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "ACCESS_LEVELS"
                for target in node.targets
            )
        )
        self.assertEqual(
            {"user": "UserLevel", "expert": "ExpertLevel"},
            ast.literal_eval(access_levels_node),
        )

        for relative_path in (
            "strings.json",
            "translations/en.json",
            "translations/de.json",
        ):
            translations = json.loads(
                (INTEGRATION_ROOT / relative_path).read_text(encoding="utf-8")
            )
            option_keys = translations["selector"]["access_level"]["options"]
            self.assertEqual({"user", "expert"}, set(option_keys), relative_path)

        flow_source = (INTEGRATION_ROOT / "config_flow.py").read_text(
            encoding="utf-8"
        )
        self.assertGreaterEqual(flow_source.count("_access_level_from_selector("), 3)
        self.assertGreaterEqual(flow_source.count("_access_level_to_selector("), 3)

    def test_fuel_split_registry_migration_precedes_platform_setup(self) -> None:
        source = (INTEGRATION_ROOT / "__init__.py").read_text(encoding="utf-8")
        migration_call = "async_migrate_fuel_split_entity_ids(hass, entry, coordinator)"
        platform_setup = "async_forward_entry_setups(entry, PLATFORMS)"
        self.assertIn(migration_call, source)
        self.assertLess(source.index(migration_call), source.index(platform_setup))

    def test_equipment_ranges_are_centralized_and_unchanged(self) -> None:
        const_tree = ast.parse((INTEGRATION_ROOT / "const.py").read_text(encoding="utf-8"))
        ranges_node = next(
            node.value
            for node in const_tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "EQUIPMENT_RANGES"
                for target in node.targets
            )
        )
        ranges = {
            key.id: ast.literal_eval(value)
            for key, value in zip(ranges_node.keys, ranges_node.values)
        }
        self.assertEqual(
            {
                "CONF_HEATING_CIRCUITS": {"default": 0, "min": 0, "max": 14},
                "CONF_BUFFER_STORAGE": {"default": 0, "min": 0, "max": 15},
                "CONF_DHW_STORAGE": {"default": 0, "min": 0, "max": 14},
                "CONF_SECONDARY_HEAT_SOURCES": {"default": 0, "min": 0, "max": 14},
                "CONF_CIRCULATION": {"default": 0, "min": 0, "max": 15},
                "CONF_SOLAR": {"default": 0, "min": 0, "max": 14},
                "CONF_BOILER_SEQUENCE": {"default": 0, "min": 0, "max": 8},
                "CONF_HEAT_METERS": {"default": 0, "min": 0, "max": 36},
                "CONF_TRANSFER_STATIONS": {"default": 0, "min": 0, "max": 14},
            },
            ranges,
        )

        flow_tree = ast.parse(
            (INTEGRATION_ROOT / "config_flow.py").read_text(encoding="utf-8")
        )
        calls = [
            node
            for node in ast.walk(flow_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_equipment_schema_fields"
        ]
        self.assertEqual(2, len(calls))

    def test_confirmed_dead_code_is_removed(self) -> None:
        self.assertFalse((PROJECT_ROOT / "complete_modular_setup.py").exists())
        sources = "\n".join(
            path.read_text(encoding="utf-8")
            for path in INTEGRATION_ROOT.rglob("*.py")
        )
        self.assertNotIn("_invoke_with_unit_kwarg", sources)
        self.assertNotIn("STEP_DEVICE_DATA_SCHEMA", sources)
        sensor_source = (INTEGRATION_ROOT / "sensor.py").read_text(encoding="utf-8")
        self.assertNotIn("FIREWOOD_DEVICE_TYPES", sensor_source)
        self.assertNotIn("FIREWOOD_STATUS_ADDRESS", sensor_source)

    def test_transfer_stations_are_a_canonical_equipment_key(self) -> None:
        tree = ast.parse((INTEGRATION_ROOT / "const.py").read_text(encoding="utf-8"))
        equipment_keys = next(
            node.value
            for node in tree.body
            if (
                isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name)
                    and target.id == "EQUIPMENT_KEYS"
                    for target in node.targets
                )
            )
            or (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "EQUIPMENT_KEYS"
            )
        )
        key_names = {
            element.id
            for element in equipment_keys.elts
            if isinstance(element, ast.Name)
        }
        self.assertIn("CONF_TRANSFER_STATIONS", key_names)

    def test_runtime_package_has_no_converter_dependency(self) -> None:
        references = []
        for path in INTEGRATION_ROOT.rglob("*.py"):
            if "modbusinfoConverter" in path.read_text(encoding="utf-8"):
                references.append(path.relative_to(PROJECT_ROOT).as_posix())
        self.assertEqual([], references)

    def test_poll_interval_update_is_guarded_when_no_fuel_tracker_exists(self) -> None:
        source = (INTEGRATION_ROOT / "coordinator.py").read_text(encoding="utf-8")
        self.assertIn("if self.fuel_split_tracker is not None:", source)
        self.assertIn(
            "self.fuel_split_tracker.update_expected_interval(new_interval)",
            source,
        )

    def test_duplicate_abort_is_not_swallowed_by_config_flow(self) -> None:
        tree = ast.parse(
            (INTEGRATION_ROOT / "config_flow.py").read_text(encoding="utf-8")
        )
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        for function_name in ("_async_step_network", "async_step_serial"):
            function = functions[function_name]
            abort_calls = [
                node
                for node in ast.walk(function)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_abort_if_unique_id_configured"
            ]
            swallowed_calls = {
                call
                for try_node in ast.walk(function)
                if isinstance(try_node, ast.Try)
                for call in ast.walk(try_node)
                if call in abort_calls
            }

            self.assertEqual(1, len(abort_calls), function_name)
            self.assertFalse(swallowed_calls, function_name)


class RtuOverTcpTests(unittest.TestCase):
    """Ensure RTU over TCP uses a TCP transport with an RTU framer."""

    def test_rtu_over_tcp_client_uses_rtu_framer(self) -> None:
        saved_modules = {
            name: sys.modules.get(name)
            for name in (
                "custom_components",
                "custom_components.kwb_heating",
                "custom_components.kwb_heating.const",
                "custom_components.kwb_heating.modbus_client",
                "pymodbus",
                "pymodbus.client",
                "pymodbus.exceptions",
                "pymodbus.framer",
            )
        }

        try:
            package = types.ModuleType("custom_components")
            package.__path__ = []
            sys.modules["custom_components"] = package
            integration_package = types.ModuleType("custom_components.kwb_heating")
            integration_package.__path__ = [str(INTEGRATION_ROOT)]
            sys.modules["custom_components.kwb_heating"] = integration_package

            constants = types.ModuleType("custom_components.kwb_heating.const")
            constants.CONNECTION_TYPE_TCP = "tcp"
            constants.CONNECTION_TYPE_RTU_TCP = "rtu_tcp"
            constants.CONNECTION_TYPE_SERIAL = "serial"
            constants.DEFAULT_BAUDRATE = 19200
            constants.DEFAULT_PARITY = "N"
            constants.DEFAULT_STOPBITS = 1
            constants.DEFAULT_BYTESIZE = 8
            sys.modules["custom_components.kwb_heating.const"] = constants

            class FramerType(enum.Enum):
                RTU = "rtu"

            class FakeTcpClient:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs

            class FakeModbusException(Exception):
                pass

            pymodbus = types.ModuleType("pymodbus")
            pymodbus.FramerType = FramerType
            pymodbus_client = types.ModuleType("pymodbus.client")
            pymodbus_client.AsyncModbusTcpClient = FakeTcpClient
            pymodbus_exceptions = types.ModuleType("pymodbus.exceptions")
            pymodbus_exceptions.ModbusException = FakeModbusException
            sys.modules["pymodbus"] = pymodbus
            sys.modules["pymodbus.client"] = pymodbus_client
            sys.modules["pymodbus.exceptions"] = pymodbus_exceptions

            module = _load_module(
                "custom_components.kwb_heating.modbus_client",
                INTEGRATION_ROOT / "modbus_client.py",
            )
            client = module.KWBModbusClient(
                connection_type="rtu_tcp", host="127.0.0.1", port=4001
            )._create_client()

            self.assertEqual("127.0.0.1", client.kwargs["host"])
            self.assertEqual(4001, client.kwargs["port"])
            self.assertIs(FramerType.RTU, client.kwargs["framer"])

            # pymodbus 3.6-3.8 exposes Framer instead of FramerType.
            del pymodbus.FramerType
            pymodbus.Framer = FramerType
            self.assertIs(FramerType.RTU, module._get_rtu_framer())

            # pymodbus 3.5 expects the concrete RTU framer class.
            del pymodbus.Framer

            class LegacyRtuFramer:
                pass

            pymodbus_framer = types.ModuleType("pymodbus.framer")
            pymodbus_framer.ModbusRtuFramer = LegacyRtuFramer
            sys.modules["pymodbus.framer"] = pymodbus_framer
            self.assertIs(LegacyRtuFramer, module._get_rtu_framer())

            class SlaveOnlyClient:
                def __init__(self):
                    self.read_kwargs = []
                    self.write_kwargs = []

                async def read_holding_registers(
                    self, address, *, count, **kwargs
                ):
                    self.read_kwargs.append(kwargs)
                    if "slave" not in kwargs:
                        raise TypeError("slave keyword required")
                    return "read"

                async def write_register(self, address, value, **kwargs):
                    self.write_kwargs.append(kwargs)
                    if "slave" not in kwargs:
                        raise TypeError("slave keyword required")
                    return "write"

            fake_client = SlaveOnlyClient()
            kwb_client = module.KWBModbusClient(slave_id=7)
            kwb_client._client = fake_client
            kwb_client._unit_kwarg = "unit"

            self.assertEqual(
                "read",
                asyncio.run(
                    kwb_client._invoke_read(
                        "read_holding_registers", address=100, count=1
                    )
                ),
            )
            self.assertEqual(
                "read",
                asyncio.run(
                    kwb_client._invoke_read(
                        "read_holding_registers", address=101, count=1
                    )
                ),
            )
            self.assertEqual(
                [{"unit": 7}, {"slave": 7}, {"slave": 7}],
                fake_client.read_kwargs,
            )

            kwb_client._unit_kwarg = "unit"
            self.assertEqual(
                "write",
                asyncio.run(
                    kwb_client._invoke_write(
                        "write_register", address=100, value=1
                    )
                ),
            )
            self.assertEqual(
                "write",
                asyncio.run(
                    kwb_client._invoke_write(
                        "write_register", address=101, value=0
                    )
                ),
            )
            self.assertEqual(
                [{"unit": 7}, {"slave": 7}, {"slave": 7}],
                fake_client.write_kwargs,
            )
        finally:
            for name, previous in saved_modules.items():
                if previous is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = previous


if __name__ == "__main__":
    unittest.main()
