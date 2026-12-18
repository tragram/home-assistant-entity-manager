"""Tests for configurable naming templates."""

import json

import pytest

from naming_templates import NamingTemplateError, NamingTemplates


@pytest.fixture
def manager(tmp_path):
    return NamingTemplates(str(tmp_path / "naming_templates.json"))


def sample_context():
    return {
        "floor": "Ground floor",
        "floor_id": "ground_floor",
        "area": "Living room",
        "area_id": "living_room",
        "device": "Thermostat",
        "device_id": "device_123",
        "entity": "Temperature",
        "entity_id": "thermostat_temperature",
        "domain": "sensor",
        "device_class": "temperature",
        "manufacturer": "Acme",
        "model": "T1000",
        "integration": "matter",
    }


def test_home_assistant_is_default(manager):
    context = sample_context()
    assert manager.get_config()["preset"] == "home_assistant"
    assert manager.get_templates() == {"entity_id": "{area} {device} {entity}"}
    assert manager.render("entity_id", context, normalize=True) == "living_room_thermostat_temperature"


@pytest.mark.parametrize("preset", ["home_assistant", "with_floor"])
def test_names_hold_only_their_own_part(manager, preset):
    """HA composes names from their parts, so no preset adds area or device to them."""
    manager.apply_preset(preset)
    context = sample_context()
    assert manager.render("device_name", context) == "Thermostat"
    assert manager.render("entity_name", context) == "Temperature"


def test_with_floor_preset_adds_the_floor_to_entity_ids(manager):
    manager.apply_preset("with_floor")
    assert manager.render("entity_id", sample_context(), normalize=True) == (
        "ground_floor_living_room_thermostat_temperature"
    )


@pytest.mark.parametrize("key", ["device_name", "entity_name"])
def test_name_templates_cannot_be_set(manager, key):
    with pytest.raises(NamingTemplateError, match=f"Unknown template types: {key}"):
        manager.set_templates({**manager.get_templates(), key: "{area} {device}"})


def test_custom_template_supports_extended_context(manager):
    manager.set_templates({"entity_id": "{floor} {area_id} {integration} {device} {device_class}"})
    assert manager.render("entity_id", sample_context(), normalize=True) == (
        "ground_floor_living_room_matter_thermostat_temperature"
    )


def test_empty_optional_values_are_cleaned(manager):
    manager.set_templates({"entity_id": "{floor} - {area} - {device} - {entity}"})
    context = sample_context()
    context["floor"] = ""
    context["area"] = ""
    assert manager.render("entity_id", context, normalize=True) == "thermostat_temperature"


def test_unknown_placeholder_is_rejected(manager):
    with pytest.raises(NamingTemplateError, match="Unknown placeholders: building"):
        manager.set_templates({"entity_id": "{building} {device} {entity}"})


def test_required_component_is_rejected(manager):
    with pytest.raises(NamingTemplateError, match=r"must contain \{device\} or \{entity\}"):
        manager.set_templates({"entity_id": "{area}"})


def test_old_device_name_template_is_still_recognised(manager):
    """Device names made by the former Entity Manager preset yield their base."""
    context = sample_context()
    context["device"] = ""
    assert manager.extract_field("device_name", "Living room Thermostat", "device", context) == "Thermostat"


def test_configuration_persists(manager):
    manager.apply_preset("with_floor")
    reloaded = NamingTemplates(str(manager.storage_path))
    assert reloaded.get_config()["preset"] == "with_floor"
    assert reloaded.get_templates() == {"entity_id": "{floor} {area} {device} {entity}"}


def test_modified_preset_is_saved_as_custom(manager):
    config = manager.set_templates({"entity_id": "{area_id} {device} {entity}"})

    assert config["preset"] == "custom"


def write_config(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return NamingTemplates(str(path))


def test_v1_home_assistant_preset_is_migrated(tmp_path):
    storage_path = tmp_path / "naming_templates.json"
    old = {"device_name": "{device}", "entity_name": "{entity}", "entity_id": "{device} {entity}"}
    migrated = write_config(storage_path, {"version": 1, "preset": "home_assistant", "templates": old, "history": []})

    assert migrated.get_config()["preset"] == "home_assistant"
    assert migrated.get_templates() == {"entity_id": "{area} {device} {entity}"}
    assert json.loads(storage_path.read_text(encoding="utf-8"))["version"] == 3


def test_v2_name_templates_are_dropped_but_kept_for_parsing(tmp_path):
    """Saved name templates no longer apply; names made with them are still recognised."""
    storage_path = tmp_path / "naming_templates.json"
    old = {
        "device_name": "{device} ({area})",
        "entity_name": "{area} {device} {entity}",
        "entity_id": "{area_id} {device} {entity}",
        "integration_device_name": "{area} {device}",
    }
    migrated = write_config(storage_path, {"version": 2, "preset": "custom", "templates": old, "history": []})

    assert migrated.get_templates() == {
        "entity_id": "{area_id} {device} {entity}",
        "integration_device_name": "{area} {device}",
    }
    assert migrated.get_config()["preset"] == "custom"
    context = {**sample_context(), "device": ""}
    assert migrated.extract_field("device_name", "Thermostat (Living room)", "device", context) == "Thermostat"
    assert migrated.render("device_name", sample_context()) == "Thermostat"
    stored = json.loads(storage_path.read_text(encoding="utf-8"))
    assert stored["version"] == 3 and stored["templates"] == migrated.get_templates()


def test_v2_entity_manager_preset_becomes_home_assistant(tmp_path):
    old = {
        "device_name": "{area} {device}",
        "entity_name": "{area} {device} {entity}",
        "entity_id": "{area} {device} {entity}",
    }
    migrated = write_config(
        tmp_path / "naming_templates.json", {"version": 2, "preset": "entity_manager", "templates": old}
    )

    assert migrated.get_config()["preset"] == "home_assistant"


HA_TEMPLATES = {"entity_id": "{area} {device} {entity}"}


def test_integration_device_name_template_is_optional(manager):
    """Without the Zigbee2MQTT template the configuration stays a plain preset."""
    config = manager.set_templates({**HA_TEMPLATES, "integration_device_name": "  "})

    assert config["preset"] == "home_assistant"
    assert "integration_device_name" not in config["templates"]
    assert manager.has_template("integration_device_name") is False


def test_integration_device_name_template_keeps_preset_and_survives_switching(manager):
    """The Zigbee2MQTT template is independent of the entity-ID presets."""
    config = manager.set_templates({**HA_TEMPLATES, "integration_device_name": "{area} {device}"})
    assert config["preset"] == "home_assistant"
    assert manager.render("integration_device_name", sample_context()) == "Living room Thermostat"

    config = manager.apply_preset("with_floor")

    assert config["templates"]["integration_device_name"] == "{area} {device}"
    assert config["templates"]["entity_id"] == "{floor} {area} {device} {entity}"


def test_integration_device_name_template_requires_device(manager):
    with pytest.raises(NamingTemplateError, match="integration device-name"):
        manager.set_templates({**HA_TEMPLATES, "integration_device_name": "{area}"})
