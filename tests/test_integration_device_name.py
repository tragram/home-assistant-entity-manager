"""The optional device-name template for integrations that keep their own names (Zigbee2MQTT)."""

import asyncio

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
import web_ui

HA_TEMPLATES = {"device_name": "{device}", "entity_name": "{entity}", "entity_id": "{area} {device} {entity}"}


class FakeTypeMappings:
    @staticmethod
    def detect_integration(entity_id):
        return "mqtt"

    @staticmethod
    def get_translation(*args, **kwargs):
        return "Light"


@pytest.fixture
def restructurer(tmp_path):
    result = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    result.naming_templates.set_templates({**HA_TEMPLATES, "integration_device_name": "{area} {device}"})
    result.floors = {}
    result.areas = {"kitchen": {"area_id": "kitchen", "name": "Kitchen"}}
    result.devices = {
        "lamp": {
            "id": "lamp",
            "name": "Kitchen Lamp",
            "name_by_user": "Lamp",
            "area_id": "kitchen",
            "identifiers": [["mqtt", "zigbee2mqtt_0x1234"]],
        },
    }
    result.entities = {
        "light.kitchen_lamp": {
            "id": "r1",
            "entity_id": "light.kitchen_lamp",
            "device_id": "lamp",
            "platform": "mqtt",
            "original_name": None,
            "has_entity_name": True,
        },
    }
    return result


@pytest.mark.parametrize(
    "ha_name, expected",
    [
        ("Lamp", "Kitchen Lamp"),
        # A name that already contains the area is not prefixed twice.
        ("Kitchen Lamp", "Kitchen Lamp"),
        ("Ceiling light", "Kitchen Ceiling light"),
    ],
)
def test_integration_name_adds_hierarchy_to_ha_name(restructurer, ha_name, expected) -> None:
    assert restructurer.generate_integration_device_name("lamp", ha_name) == expected


def test_integration_name_defaults_to_current_ha_name(restructurer) -> None:
    assert restructurer.generate_integration_device_name("lamp") == "Kitchen Lamp"


def test_without_template_integration_gets_ha_name(restructurer) -> None:
    restructurer.naming_templates.set_templates(HA_TEMPLATES)

    assert restructurer.generate_integration_device_name("lamp", "Ceiling light") == "Ceiling light"


@pytest.fixture
def z2m(restructurer, monkeypatch):
    """Fake Zigbee2MQTT: current names by IEEE address, and the renames sent."""
    state = {"names": {"0x1234": "Lamp"}, "sent": []}

    class FakeMqtt:
        async def get_z2m_names(self):
            return dict(state["names"])

    class FakeBridge:
        async def rename_native(self, device_data, new_name):
            state["sent"].append(new_name)
            return type("Result", (), {"native_supported": True, "success": True, "error": None})()

    async def fake_mqtt():
        return FakeMqtt()

    monkeypatch.setitem(web_ui.renamer_state, "restructurer", restructurer)
    monkeypatch.setattr(web_ui, "_ensure_mqtt_bridge", fake_mqtt)
    monkeypatch.setattr(web_ui, "build_bridge", lambda *args, **kwargs: FakeBridge())
    return state


def test_z2m_sync_sends_templated_name(z2m) -> None:
    result = asyncio.run(web_ui._sync_z2m_name(object(), "lamp", "Ceiling light"))

    assert z2m["sent"] == ["Kitchen Ceiling light"]
    assert result == {"synced": True, "supported": True, "error": None, "name": "Kitchen Ceiling light"}


def test_z2m_sync_skips_name_z2m_already_has(z2m) -> None:
    z2m["names"]["0x1234"] = "Kitchen Lamp"

    result = asyncio.run(web_ui._sync_z2m_name(object(), "lamp", "Lamp"))

    assert z2m["sent"] == []
    assert result["unchanged"] is True


@pytest.mark.parametrize(
    "item, expected",
    [
        # HA name unchanged: only Z2M lacks the area, and the batch fixes it.
        ({"base_name": "Lamp"}, {"current_name": "Lamp", "new_name": "Kitchen Lamp", "changed": True}),
        (
            {"base_name": "Ceiling light"},
            {"current_name": "Lamp", "new_name": "Kitchen Ceiling light", "changed": True},
        ),
        ({"reset_device_name": True}, {"current_name": "Lamp", "new_name": "Kitchen Lamp", "changed": True}),
    ],
)
def test_batch_preview_reports_z2m_name(restructurer, z2m, item, expected) -> None:
    result = web_ui._preview_device_rename(restructurer, {"device_id": "lamp", **item}, {}, {}, z2m["names"])

    assert result["z2m"] == expected


def test_batch_preview_keeps_z2m_name_when_reset_falls_back_to_model(restructurer, z2m) -> None:
    restructurer.devices["lamp"] = {**restructurer.devices["lamp"], "name": None, "model": "TS0505B"}

    result = web_ui._preview_device_rename(
        restructurer, {"device_id": "lamp", "reset_device_name": True}, {}, {}, z2m["names"]
    )

    assert result["z2m"]["changed"] is False


def test_hierarchy_suggestions_use_live_friendly_names(restructurer, monkeypatch) -> None:
    """The entity list must agree with the rename job on nameless legacy entities.

    Without the live state, a nameless legacy entity looked like an unnamed
    entity of its type ("Switch"), so after a batch rename the list proposed
    ``switch.<device>_switch`` although the job had correctly left it as is.
    """
    restructurer.naming_templates.set_templates(HA_TEMPLATES)
    restructurer.entities = {
        "switch.kitchen_lamp": {
            "id": "r2",
            "entity_id": "switch.kitchen_lamp",
            "device_id": "lamp",
            "platform": "shelly",
            "original_name": None,
            "has_entity_name": False,
        },
    }

    async def fake_load():
        web_ui.renamer_state["states_by_id"] = {
            "switch.kitchen_lamp": {"entity_id": "switch.kitchen_lamp", "attributes": {"friendly_name": "Lamp"}}
        }

    async def no_mqtt():
        return None

    monkeypatch.setitem(web_ui.renamer_state, "restructurer", restructurer)
    monkeypatch.setitem(web_ui.renamer_state, "entities_by_area", {})
    monkeypatch.setitem(web_ui.renamer_state, "states_by_id", {})
    monkeypatch.setattr(web_ui, "load_areas_and_entities", fake_load)
    monkeypatch.setattr(web_ui, "_ensure_mqtt_bridge", no_mqtt)

    with web_ui.app.test_request_context():
        response = asyncio.run(web_ui._get_hierarchy_async())
    [entity] = response.get_json()["entities"]

    assert entity["suggested_entity_id"] == "switch.kitchen_lamp"
    assert entity["native_base_name"] == ""
