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
        "lamp": {"id": "lamp", "name": "Kitchen Lamp", "name_by_user": "Lamp", "area_id": "kitchen",
                 "identifiers": [["mqtt", "zigbee2mqtt_0x1234"]]},
    }
    result.entities = {
        "light.kitchen_lamp": {"id": "r1", "entity_id": "light.kitchen_lamp", "device_id": "lamp",
                               "platform": "mqtt", "original_name": None, "has_entity_name": True},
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


def test_z2m_sync_sends_templated_name(restructurer, monkeypatch) -> None:
    sent = []

    class FakeBridge:
        async def rename_native(self, device_data, new_name):
            sent.append(new_name)
            return type("Result", (), {"native_supported": True, "success": True, "error": None})()

    async def fake_mqtt():
        return object()

    monkeypatch.setitem(web_ui.renamer_state, "restructurer", restructurer)
    monkeypatch.setattr(web_ui, "_ensure_mqtt_bridge", fake_mqtt)
    monkeypatch.setattr(web_ui, "build_bridge", lambda *args, **kwargs: FakeBridge())

    result = asyncio.run(web_ui._sync_z2m_name(object(), "lamp", "Ceiling light"))

    assert sent == ["Kitchen Ceiling light"]
    assert result == {"synced": True, "supported": True, "error": None, "name": "Kitchen Ceiling light"}
