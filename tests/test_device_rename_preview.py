"""Tests for the server-side device rename preview and its shared planner."""

import asyncio

import pytest

from dependency_updater import DependencyUpdater
from entity_restructurer import EntityRestructurer
from jobs import TERMINAL_STATES, JobStore, JobWorker, new_job
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
import web_ui


class FakeTypeMappings:
    """Small deterministic type-mapping test double."""

    @staticmethod
    def detect_integration(entity_id):
        return "example"

    @staticmethod
    def get_translation(type_key, language, integration, domain):
        return (type_key or domain).replace("_", " ").title()


@pytest.fixture
def restructurer(tmp_path):
    """A real restructurer with one device in one area, using HA-style names."""
    result = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    result.naming_templates.apply_preset("home_assistant")
    result.floors = {}
    result.areas = {"living_room": {"area_id": "living_room", "name": "Living room"}}
    result.devices = {"device-1": {"id": "device-1", "name": "Controller", "area_id": "living_room"}}
    result.entities = {
        "sensor.living_room_controller_temperature": {
            "id": "registry-1",
            "entity_id": "sensor.living_room_controller_temperature",
            "device_id": "device-1",
            "platform": "example",
            "original_name": "Temperature",
            "original_device_class": "temperature",
            "has_entity_name": True,
        }
    }
    return result


SENSOR = "sensor.living_room_controller_temperature"


def preview(restructurer, mappings=None, **item):
    """Preview one rename of ``device-1``."""
    return web_ui._preview_device_rename(restructurer, {"device_id": "device-1", **item}, [], mappings or {})


def test_preview_plans_device_rename_without_touching_registry(restructurer) -> None:
    """The preview simulates the new device name on a copy of the registry."""
    result = preview(restructurer, base_name="Thermostat")

    assert result["new_name"] == "Thermostat"
    assert result["device_changed"] is True
    assert result["entities"] == [
        {
            "old_id": SENSOR,
            "new_id": "sensor.living_room_thermostat_temperature",
            "old_name": "Temperature",
            "new_name": "Temperature",
            "registry_id": "registry-1",
            "changed": True,
            "clears_override": False,
        }
    ]
    assert restructurer.devices["device-1"].get("name_by_user") is None


def test_preview_strips_hierarchy_from_legacy_override(restructurer) -> None:
    """A full "Device Entity" override contributes only its entity part to the ID."""
    restructurer.entities[SENSOR]["name"] = "Controller Temperature"

    [entity] = preview(restructurer, base_name="Thermostat")["entities"]

    assert entity["new_id"] == "sensor.living_room_thermostat_temperature"
    # The override itself is preserved, as the rename worker does.
    assert entity["new_name"] == "Controller Temperature"


def test_preview_applies_learned_suffix_mapping(restructurer) -> None:
    """Learned translations shown in the entity list also drive device renames."""
    [entity] = preview(restructurer, {"temperature": "Temperatur"}, base_name="Controller")["entities"]

    assert entity["new_id"] == "sensor.living_room_controller_temperatur"
    assert entity["changed"] is True


def test_preview_uses_explicit_suffix_edit(restructurer) -> None:
    """A suffix typed in the UI wins over the stored and native names."""
    restructurer.entities[SENSOR]["name"] = "Custom"

    [entity] = preview(
        restructurer,
        {"temperature": "Temperatur"},
        base_name="Thermostat",
        entity_suffixes={SENSOR: "Inside"},
    )["entities"]

    assert (entity["new_id"], entity["new_name"]) == ("sensor.living_room_thermostat_inside", "Inside")


def test_preview_resets_device_and_entity_names(restructurer) -> None:
    """Name resets remove both overrides and derive IDs from integration names."""
    restructurer.devices["device-1"]["name_by_user"] = "Thermostat"
    restructurer.entities[SENSOR]["name"] = "Inside"
    restructurer.entities[SENSOR]["entity_id"] = "sensor.thermostat_inside"
    restructurer.entities = {"sensor.thermostat_inside": restructurer.entities[SENSOR]}

    result = preview(restructurer, reset_device_name=True, reset_entity_names=True)

    assert (result["current_name"], result["new_name"], result["device_changed"]) == (
        "Thermostat",
        "Controller",
        True,
    )
    assert result["entities"][0]["new_id"] == SENSOR
    assert result["entities"][0]["new_name"] == "Temperature"
    assert result["entities"][0]["clears_override"] is True


MAIN_SWITCH = "switch.living_room_kitchen_light"


def add_main_switch(restructurer) -> list:
    """Add a main entity (no native name) to a device the user renamed "Kitchen light"."""
    restructurer.devices["device-1"]["name_by_user"] = "Kitchen light"
    restructurer.entities = {
        **restructurer.entities,
        MAIN_SWITCH: {
            "id": "registry-2",
            "entity_id": MAIN_SWITCH,
            "device_id": "device-1",
            "platform": "example",
            "original_name": None,
            "has_entity_name": True,
        },
    }
    # HA's friendly name of a main entity is the current device name.
    return [{"entity_id": MAIN_SWITCH, "attributes": {"friendly_name": "Kitchen light"}}]


@pytest.mark.parametrize(
    "item, expected_id",
    [
        ({"reset_device_name": True}, "switch.living_room_controller"),
        ({"reset_device_name": True, "reset_entity_names": True}, "switch.living_room_controller"),
        ({"reset_entity_ids": True, "base_name": "Lamp"}, "switch.living_room_lamp"),
        ({"reset_entity_names": True, "base_name": "Lamp"}, "switch.living_room_lamp"),
    ],
)
def test_reset_keeps_main_entity_suffix_empty(restructurer, item, expected_id) -> None:
    """The old device name in the friendly name must not become an entity suffix."""
    states = add_main_switch(restructurer)

    result = web_ui._preview_device_rename(restructurer, {"device_id": "device-1", **item}, states, {})

    [switch] = [entity for entity in result["entities"] if entity["old_id"] == MAIN_SWITCH]
    assert switch["new_id"] == expected_id


def test_worker_plan_uses_names_captured_before_device_rename(restructurer) -> None:
    """The worker plans after reloading the renamed device but with older states."""
    states = add_main_switch(restructurer)
    native = web_ui._capture_native_entity_names(restructurer, "device-1", states)
    renamed = restructurer.with_device_name("device-1", None)

    changes = web_ui._plan_device_entity_changes(
        renamed, "device-1", states, reset_entity_ids=True, native_entity_names=native
    )

    assert dict((old, new) for old, new, _name in changes)[MAIN_SWITCH] == "switch.living_room_controller"


def test_reset_ignores_override_identical_to_integration_name(restructurer) -> None:
    """Clearing an override equal to the native name changes nothing and is not listed."""
    restructurer.entities[SENSOR]["name"] = "Temperature"
    restructurer.devices["device-1"]["name_by_user"] = "Controller"

    result = preview(restructurer, reset_device_name=True, reset_entity_names=True)

    assert result["device_changed"] is False
    assert result["entities"][0]["changed"] is False
    assert result["entities"][0]["clears_override"] is False


def test_preview_includes_helpers_wrapping_device_entities(restructurer) -> None:
    """Device-less helpers that the worker renames are part of the preview."""
    restructurer.entities = {
        **restructurer.entities,
        "light.helper": {
            "id": "registry-2",
            "entity_id": "light.helper",
            "platform": "switch_as_x",
            "original_name": "Helper",
            "has_entity_name": True,
            "options": {"entity_id": SENSOR},
        },
    }

    entities = preview(restructurer, base_name="Thermostat")["entities"]

    assert [entity["old_id"] for entity in entities] == [SENSOR, "light.helper"]
    assert entities[1]["new_id"] == "light.living_room_thermostat_helper"


@pytest.mark.parametrize(
    ("base_name", "domain", "expected"),
    [
        ("Effect color", "light", "Effektfarbe"),
        ("effect_color", "light", "Effektfarbe"),
        ("Effektfarbe", "light", "Effektfarbe"),
        ("Brightness", "light", None),
        ("", "update", "Firmware"),
        ("update", "update", "Firmware"),
    ],
)
def test_user_suffix_mapping_matches_ui_lookup(base_name, domain, expected) -> None:
    """Spelling variants, translated names and domain fallbacks resolve like the UI."""
    mappings = {"effect color": "Effektfarbe", "update": "Firmware"}

    assert web_ui._user_suffix_mapping(mappings, base_name, domain) == expected


class ConfigStoreUpdater(DependencyUpdater):
    """Serve editable configs from memory; anything else is not editable."""

    def __init__(self, configs: dict) -> None:
        self.configs = configs
        self.requested = []

    async def _get_config(self, kind: str, config_id: str):
        self.requested.append((kind, config_id))
        return self.configs.get((kind, config_id))

    async def _save_config(self, kind: str, config_id: str, config: dict) -> bool:
        self.configs[(kind, config_id)] = config
        return True

    async def get_group_config_entries(self) -> list:
        return []


def test_non_editable_configs_are_not_failures() -> None:
    """YAML automations are reported separately instead of failing the rename."""
    updater = ConfigStoreUpdater({})
    states = [{"entity_id": "automation.yaml_only", "attributes": {"id": "123"}}]

    result = asyncio.run(updater.update_all_dependencies_batch([("light.a", "light.b")], states))

    assert (result["total_failed"], result["errors"]) == (0, [])
    assert result["not_editable"] == [{"kind": "automations", "id": "automation.yaml_only"}]


def test_renamed_script_is_loaded_by_its_config_key() -> None:
    """A script whose entity ID was renamed is still found and updated."""
    updater = ConfigStoreUpdater({("script", "morning"): {"sequence": [{"entity_id": "light.a"}]}})
    states = [{"entity_id": "script.wake_up", "attributes": {}}]

    result = asyncio.run(
        updater.update_all_dependencies_batch(
            [("light.a", "light.b")],
            states,
            script_config_ids={"script.wake_up": "morning"},
        )
    )

    assert updater.requested == [("script", "morning")]
    assert result["scripts"]["success"] == ["script.wake_up"]
    assert updater.configs[("script", "morning")] == {"sequence": [{"entity_id": "light.b"}]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "jobs"), terminal_states=TERMINAL_STATES)
    monkeypatch.setitem(web_ui.renamer_state, "job_store", store)
    monkeypatch.setitem(web_ui.renamer_state, "worker", JobWorker(store))
    web_ui.app.config["TESTING"] = True
    return web_ui.app.test_client(), store


def test_device_rename_stores_explicit_entity_suffixes(client) -> None:
    """Unapplied suffix edits travel with the device job instead of being dropped."""
    c, store = client

    response = c.post(
        "/api/rename_device",
        json={"device_id": "dev1", "new_name": "Lamp", "entity_suffixes": {"light.lamp": " Ceiling ", "light.x": ""}},
    )

    assert response.status_code == 202
    assert store.load(response.get_json()["job_id"])["payload"]["entity_suffixes"] == {
        "light.lamp": "Ceiling",
        "light.x": "",
    }


def test_device_rename_rejects_malformed_entity_suffixes(client) -> None:
    c, _ = client

    response = c.post("/api/rename_device", json={"device_id": "dev1", "new_name": "Lamp", "entity_suffixes": []})

    assert response.status_code == 400


def test_entity_rename_waits_for_queued_device_job(client, restructurer, monkeypatch) -> None:
    """A direct entity rename cannot race a device job that will rename it."""
    c, store = client
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", restructurer)
    job = new_job("rename_devices", {"devices": [{"device_id": "device-1", "new_name": "X"}]}, job_id="job-1")
    store.save(job)

    response = c.post("/api/rename_entity", json={"old_entity_id": SENSOR, "new_friendly_name": None})

    assert response.status_code == 409
    assert response.get_json()["job_id"] == "job-1"
