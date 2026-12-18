"""Tests for applying naming templates to Home Assistant registry data."""

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates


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
    result = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    result.floors = {"ground": {"floor_id": "ground", "name": "Ground floor"}}
    result.areas = {
        "living_room": {
            "area_id": "living_room",
            "name": "Living room",
            "floor_id": "ground",
        }
    }
    result.devices = {
        "device-1": {
            "id": "device-1",
            "name": "Controller",
            "area_id": "living_room",
            "manufacturer": "Acme",
            "model": "Model 1",
        }
    }
    result.entities = {
        "sensor.existing_id": {
            "id": "registry-1",
            "entity_id": "sensor.existing_id",
            "device_id": "device-1",
            "platform": "example",
            "original_name": "Temperature",
            "original_device_class": "temperature",
            "has_entity_name": True,
        }
    }
    return result


@pytest.mark.parametrize(
    ("preset", "expected_id", "expected_entity_name", "expected_device_name"),
    [
        (
            "with_floor",
            "sensor.ground_floor_living_room_controller_temperature",
            "Temperature",
            "Controller",
        ),
        (
            "home_assistant",
            "sensor.living_room_controller_temperature",
            "Temperature",
            "Controller",
        ),
    ],
)
def test_presets_render_registry_context(
    restructurer,
    preset,
    expected_id,
    expected_entity_name,
    expected_device_name,
):
    restructurer.naming_templates.apply_preset(preset)

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}) == (
        expected_id,
        expected_entity_name,
    )
    assert restructurer.generate_device_name("device-1") == expected_device_name


def test_device_rename_cascades_to_generated_entity_id_without_reset(restructurer):
    """Changing a device name normally replaces its component in entity IDs."""
    restructurer.naming_templates.apply_preset("home_assistant")
    preserved_suffix = restructurer.build_naming_context("sensor.existing_id", {})["entity"]
    restructurer.devices["device-1"]["name"] = "Thermostat"

    assert restructurer.generate_new_entity_id(
        "sensor.existing_id",
        {},
        preserved_suffix,
    ) == ("sensor.living_room_thermostat_temperature", "Temperature")


@pytest.mark.parametrize(
    ("domain", "original_name", "expected_suffix"),
    [
        ("event", "Left action", "left_action"),
        ("event", "Right action", "right_action"),
        ("button", "Restart", "restart"),
        ("update", "Firmware", "firmware"),
    ],
)
def test_home_assistant_preset_preserves_native_entity_names(
    restructurer,
    domain,
    original_name,
    expected_suffix,
):
    restructurer.naming_templates.apply_preset("home_assistant")
    entity_id = f"{domain}.existing_id"
    restructurer.entities = {
        entity_id: {
            "id": f"registry-{domain}-{expected_suffix}",
            "entity_id": entity_id,
            "device_id": "device-1",
            "original_name": original_name,
            "has_entity_name": True,
        }
    }

    assert restructurer.generate_new_entity_id(entity_id, {}) == (
        f"{domain}.living_room_controller_{expected_suffix}",
        original_name,
    )


@pytest.mark.parametrize(
    ("entity_id", "registry", "state", "expected"),
    [
        (
            "switch.old_main",
            {"device_id": "device-1", "original_name": None, "has_entity_name": True},
            {"attributes": {"friendly_name": "Controller"}},
            ("switch.living_room_controller", ""),
        ),
        (
            "binary_sensor.old_standalone",
            {"device_id": None, "original_name": "Everyone is home", "has_entity_name": True},
            {},
            ("binary_sensor.everyone_is_home", "Everyone is home"),
        ),
    ],
)
def test_home_assistant_special_entity_shapes(restructurer, entity_id, registry, state, expected):
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {entity_id: {"id": "registry-special", "entity_id": entity_id, **registry}}

    assert restructurer.generate_new_entity_id(entity_id, state) == expected


def test_composed_user_name_is_reduced_to_its_suffix(restructurer):
    """A stored "Area Device Entity" name keeps only its entity part; a reset ignores it."""
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities["sensor.existing_id"]["name"] = "Living room Controller Sensor"

    assert restructurer.entity_suffix("sensor.existing_id", {}) == "Sensor"
    assert restructurer.entity_suffix("sensor.existing_id", {}, native=True) == "Temperature"


def test_native_entity_name_equal_to_device_name_is_empty_suffix(restructurer):
    """Resetting a main entity must not duplicate the device name forever."""
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.devices["device-1"]["name"] = "Keyboard (device 5)"
    restructurer.entities = {
        "binary_sensor.old_keyboard": {
            "id": "registry-keyboard",
            "entity_id": "binary_sensor.old_keyboard",
            "device_id": "device-1",
            "original_name": "Keyboard (device 5)",
            "has_entity_name": True,
        }
    }

    assert restructurer.generate_new_entity_id("binary_sensor.old_keyboard", {}) == (
        "binary_sensor.living_room_keyboard_device_5",
        "",
    )


def test_legacy_main_entity_full_name_is_reduced_to_empty_suffix(restructurer):
    """An area plus device registry name must not be appended as a suffix."""
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.areas["living_room"]["name"] = "VIP"
    restructurer.devices["device-1"]["name"] = "Bodovka L1"
    restructurer.entities = {
        "light.vip_bodovka_l1_vip_bodovka_l1": {
            "id": "registry-main-light",
            "entity_id": "light.vip_bodovka_l1_vip_bodovka_l1",
            "device_id": "device-1",
            "original_name": None,
            "name": "VIP Bodovka L1",
            "has_entity_name": True,
        }
    }

    assert restructurer.generate_new_entity_id("light.vip_bodovka_l1_vip_bodovka_l1", {}) == (
        "light.vip_bodovka_l1",
        "",
    )


@pytest.mark.parametrize(
    "registry_name, original_name, friendly_name, expected",
    [
        ("Controller light", None, None, ("light.living_room_controller_light", "light")),
        (None, "Controller_light", None, ("light.living_room_controller_light", "light")),
        (None, None, "living_room_controller_light", ("light.living_room_controller", "")),
    ],
)
def test_device_name_plus_domain_keeps_the_domain_word(
    restructurer, registry_name, original_name, friendly_name, expected
):
    """``<device> light`` names the entity "light", as in HA; only a nameless entity is the main one."""
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {
        "light.controller_light": {
            "id": "registry-main-light",
            "entity_id": "light.controller_light",
            "device_id": "device-1",
            "original_name": original_name,
            "name": registry_name,
            "has_entity_name": True,
        },
        "sensor.controller_power": {
            "id": "registry-power",
            "entity_id": "sensor.controller_power",
            "device_id": "device-1",
            "original_name": "Power",
            "has_entity_name": True,
        },
    }
    state = {"attributes": {"friendly_name": friendly_name}} if friendly_name else {}

    assert restructurer.generate_new_entity_id("light.controller_light", state) == expected


@pytest.mark.parametrize("has_entity_name", [True, False])
def test_feature_entity_named_like_its_domain_keeps_its_name(restructurer, has_entity_name):
    """A firmware ``Update`` entity is a feature of the device, not its main entity."""
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {
        "update.controller_update": {
            "id": "registry-update",
            "entity_id": "update.controller_update",
            "device_id": "device-1",
            "name": None,
            "original_name": "Update",
            "original_device_class": "firmware",
            "entity_category": "config",
            "has_entity_name": has_entity_name,
        }
    }

    assert restructurer.generate_new_entity_id("update.controller_update", {}) == (
        "update.living_room_controller_update",
        "Update",
    )


@pytest.mark.parametrize("has_entity_name", [True, False])
def test_explicit_empty_name_is_main_entity_without_type_suffix(restructurer, has_entity_name):
    """``name: ""`` marks the main entity: no ``_window`` from its device class."""
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {
        "binary_sensor.living_room_controller": {
            "id": "registry-window",
            "entity_id": "binary_sensor.living_room_controller",
            "device_id": "device-1",
            "name": "",
            "original_name": None,
            "original_device_class": "window",
            "has_entity_name": has_entity_name,
        }
    }

    assert restructurer.generate_new_entity_id(
        "binary_sensor.living_room_controller", {"attributes": {"device_class": "window"}}
    ) == ("binary_sensor.living_room_controller", "")


def test_domain_name_is_kept_among_several_entities_of_the_domain(restructurer):
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {
        f"light.controller_{suffix}": {
            "id": f"registry-{suffix}",
            "entity_id": f"light.controller_{suffix}",
            "device_id": "device-1",
            "original_name": name,
            "has_entity_name": True,
        }
        for suffix, name in (("light", "Light"), ("night", "Night light"))
    }

    assert restructurer.generate_new_entity_id("light.controller_light", {}) == (
        "light.living_room_controller_light",
        "Light",
    )


def test_nameless_sensor_is_main_entity(restructurer):
    """No name of its own makes any entity the main one; its device class adds nothing."""
    restructurer.entities["sensor.existing_id"].update({"original_name": None, "name": None})

    context = restructurer.build_naming_context("sensor.existing_id", {})

    assert context["entity"] == ""


def test_main_entity_keeps_empty_name_without_state_data(restructurer):
    """An HA main entity must not gain a redundant domain suffix."""
    entity_id = "light.old_main"
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {
        entity_id: {
            "id": "registry-main-light",
            "entity_id": entity_id,
            "device_id": "device-1",
            "original_name": None,
            "name": None,
            "has_entity_name": True,
        }
    }

    assert restructurer.generate_new_entity_id(entity_id, {}) == (
        "light.living_room_controller",
        "",
    )


def test_custom_entity_id_template_can_use_floor_and_metadata(restructurer):
    restructurer.naming_templates.set_templates({"entity_id": "{floor_id} {integration} {device} {entity}"})

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}) == (
        "sensor.ground_example_controller_temperature",
        "Temperature",
    )
    assert restructurer.generate_device_name("device-1") == "Controller"


def test_entity_area_overrides_device_area(restructurer):
    restructurer.areas["office"] = {"area_id": "office", "name": "Office"}
    restructurer.entities["sensor.existing_id"]["area_id"] = "office"

    context = restructurer.build_naming_context("sensor.existing_id", {})

    assert (context["area_id"], context["area"]) == ("office", "Office")


class FakeRegistryWebSocket:
    """Return generic registry payloads using current HA identifier fields."""

    RESULTS = {
        "config/floor_registry/list": [{"id": "ground", "name": "Ground floor"}],
        "config/area_registry/list": [{"id": "living_room", "name": "Living room", "floor_id": "ground"}],
        "config/device_registry/list": [{"id": "device-1", "name": "Controller", "area_id": "living_room"}],
        "config/entity_registry/list": [
            {
                "id": "registry-1",
                "entity_id": "sensor.controller_temperature",
                "device_id": "device-1",
                "original_name": "Temperature",
            }
        ],
    }

    def __init__(self):
        self.message_id = 0
        self.responses = []

    async def _send_message(self, message):
        self.message_id += 1
        self.responses.append(
            {
                "id": self.message_id,
                "success": True,
                "result": self.RESULTS[message["type"]],
            }
        )
        return self.message_id

    async def _receive_message(self):
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_registry_loader_accepts_current_ha_identifier_fields(restructurer):
    await restructurer.load_structure(FakeRegistryWebSocket())

    context = restructurer.build_naming_context("sensor.controller_temperature", {})

    assert (context["floor"], context["area"]) == ("Ground floor", "Living room")


def test_explicit_blank_entity_name_is_kept(restructurer) -> None:
    """A blank HA name must not fall through to the native name or the ID."""
    restructurer.entities["sensor.existing_id"]["name"] = ""

    assert restructurer.entity_suffix("sensor.existing_id", {}) == ""
    assert restructurer.entity_suffix("sensor.existing_id", {}, native=True) == "Temperature"


def test_area_id_spanning_a_stripped_floor_name_is_stripped_too(restructurer):
    """Floor "C - 1NP" must not hide area ID c_1np_obyvak in an old full name."""
    restructurer.floors = {"c_1np": {"floor_id": "c_1np", "name": "C - 1NP"}}
    restructurer.areas = {"c_1np_obyvak": {"area_id": "c_1np_obyvak", "name": "C - Obývák", "floor_id": "c_1np"}}
    restructurer.devices = {
        "device-1": {
            "id": "device-1",
            "name": "C - 1NP - Projektor",
            "name_by_user": "Projektor",
            "area_id": "c_1np_obyvak",
        }
    }
    restructurer.entities = {
        "switch.c_1np_obyvak_projektor": {
            "id": "registry-1",
            "entity_id": "switch.c_1np_obyvak_projektor",
            "device_id": "device-1",
            "platform": "template",
            "original_name": "C - 1NP - Obývák - Projektor",
        }
    }

    assert restructurer.entity_suffix("switch.c_1np_obyvak_projektor", {}) == ""


def test_nameless_entity_is_main_entity_whatever_its_object_id(restructurer):
    """An old ID that splits badly ("..._apple_tv" + "music_assistant") adds no suffix."""
    restructurer.areas = {"c_1np_obyvak": {"area_id": "c_1np_obyvak", "name": "C - Obývák"}}
    restructurer.devices = {
        "device-1": {
            "id": "device-1",
            "name": "C - 1NP - Obyvak - Apple TV",
            "name_by_user": "Apple TV - Music Assistant",
            "area_id": "c_1np_obyvak",
        }
    }
    entity_id = "media_player.c_1np_obyvak_apple_tv_music_assistant"
    restructurer.entities = {
        entity_id: {"id": "registry-1", "entity_id": entity_id, "device_id": "device-1", "platform": "music_assistant"}
    }

    assert restructurer.entity_suffix(entity_id, {}) == ""
