"""Deliberate deviations: kept names the planner and the UI leave alone."""

import pytest

from deviations import DeviationStore
from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
from rename_planner import DeviceRequest, RenameOptions, capture_suffixes, plan_device, plan_entities
import web_ui

CUSTOM = "sensor.my_custom_temperature"


class FakeTypeMappings:
    @staticmethod
    def detect_integration(entity_id):
        return "example"

    @staticmethod
    def get_translation(type_key, language, integration, domain):
        return (type_key or domain).replace("_", " ").title()


@pytest.fixture
def store(tmp_path):
    return DeviationStore(str(tmp_path / "deviations.json"))


@pytest.fixture
def restructurer(tmp_path, store):
    """One device whose sensor has an ID the templates would change."""
    result = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
        deviations=store,
    )
    result.naming_templates.apply_preset("home_assistant")
    result.floors = {}
    result.areas = {"living_room": {"area_id": "living_room", "name": "Living room"}}
    result.devices = {"device-1": {"id": "device-1", "name": "Controller", "area_id": "living_room"}}
    result.entities = {
        CUSTOM: {
            "id": "registry-1",
            "entity_id": CUSTOM,
            "device_id": "device-1",
            "platform": "example",
            "original_name": "Temperature",
            "original_device_class": "temperature",
            "has_entity_name": True,
        }
    }
    return result


def plan(restructurer, options=RenameOptions()):
    captured = capture_suffixes(restructurer, [CUSTOM], {})
    return plan_entities(restructurer, [CUSTOM], {}, captured, options)[0]


def test_store_persists_and_clears(tmp_path, store) -> None:
    store.mark("entities", "registry-1", {"entity_id": CUSTOM})
    store.mark("devices", "device-1", {"name": "Controller"})

    reloaded = DeviationStore(str(tmp_path / "deviations.json"))
    assert reloaded.has_entity("registry-1")
    assert reloaded.has_device("device-1")
    assert reloaded.all()["entities"]["registry-1"]["entity_id"] == CUSTOM

    assert reloaded.unmark("entities", "registry-1") is True
    assert reloaded.unmark("entities", "registry-1") is False
    assert reloaded.clear() == 1
    assert DeviationStore(str(tmp_path / "deviations.json")).all() == {"entities": {}, "devices": {}, "z2m": {}}


def test_store_without_path_stays_in_memory() -> None:
    store = DeviationStore()
    store.mark("devices", "device-1")
    assert store.has_device("device-1")
    assert not store.has_device(None)


def test_deviated_entity_is_kept_with_template_outcome(restructurer, store) -> None:
    template = plan(restructurer)
    assert template.changed is True

    store.mark("entities", "registry-1")
    kept = plan(restructurer)

    assert kept.changed is False
    assert kept.new_id == CUSTOM
    assert kept.deviation is True
    assert kept.template_id == template.new_id
    assert kept.template_name == template.new_name


def test_explicit_suffix_overrides_deviation(restructurer, store) -> None:
    store.mark("entities", "registry-1")
    edited = plan(restructurer, RenameOptions(suffixes={CUSTOM: "Heat"}))

    assert edited.changed is True
    assert edited.deviation is False
    assert edited.new_id != CUSTOM


def test_device_rename_keeps_deviated_entity(restructurer, store) -> None:
    store.mark("entities", "registry-1")
    device_plan = plan_device(restructurer, DeviceRequest("device-1", base_name="Thermostat"), {})

    assert device_plan.device_changed is True
    assert [entity.new_id for entity in device_plan.entities] == [CUSTOM]
    assert device_plan.entities[0].deviation is True


def test_deviated_device_name_is_kept_unless_edited(restructurer, store) -> None:
    restructurer.devices["device-1"]["name_by_user"] = "Living room Controller"
    unchanged = plan_device(restructurer, DeviceRequest("device-1"), {})
    assert unchanged.device_changed is True  # the area leaves the device name

    store.mark("devices", "device-1")
    kept = plan_device(restructurer, DeviceRequest("device-1"), {})
    assert kept.device_changed is False
    assert kept.deviation is True
    assert kept.new_name == "Living room Controller"

    same_base = plan_device(restructurer, DeviceRequest("device-1", base_name=kept_base(restructurer)), {})
    assert same_base.device_changed is False

    edited = plan_device(restructurer, DeviceRequest("device-1", base_name="Thermostat"), {})
    assert edited.device_changed is True
    assert edited.deviation is False


def kept_base(restructurer):
    return restructurer.device_base_name("device-1")


@pytest.fixture
def client(restructurer, store, monkeypatch):
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", restructurer)
    monkeypatch.setitem(web_ui.renamer_state, "deviations", store)
    monkeypatch.setattr(web_ui, "_enforce_api_access", lambda: None, raising=False)
    web_ui.app.config["TESTING"] = True
    return web_ui.app.test_client()


def test_api_marks_lists_and_unmarks(client, store) -> None:
    assert client.post("/api/deviations", json={"entity_id": CUSTOM}).status_code == 200
    assert client.post("/api/deviations", json={"device_id": "device-1"}).status_code == 200
    assert store.has_entity("registry-1") and store.has_device("device-1")

    listed = client.get("/api/deviations").get_json()
    assert [item["entity_id"] for item in listed["entities"]] == [CUSTOM]
    assert [item["name"] for item in listed["devices"]] == ["Controller"]

    assert client.delete("/api/deviations/entity/registry-1").status_code == 200
    assert client.delete("/api/deviations/entity/registry-1").status_code == 404
    assert client.delete("/api/deviations").get_json()["removed"] == 1
    assert store.all() == {"entities": {}, "devices": {}, "z2m": {}}


def test_api_rejects_unknown_targets(client) -> None:
    assert client.post("/api/deviations", json={"entity_id": "sensor.nope"}).status_code == 404
    assert client.post("/api/deviations", json={"device_id": "nope"}).status_code == 404
    assert client.post("/api/deviations", json={}).status_code == 400
    assert client.delete("/api/deviations/area/x").status_code == 400


def test_notes_survive_remarking_and_bulk_unmark(store) -> None:
    store.mark("entities", "registry-1")
    assert store.set_note("entities", "registry-1", "  sounds better  ") is True
    store.mark_many("entities", {"registry-1": {"entity_id": CUSTOM}, "registry-2": {}})

    assert store.all()["entities"]["registry-1"]["note"] == "sounds better"
    assert store.set_note("entities", "unknown", "x") is False
    assert store.unmark_many("entities", ["registry-1", "registry-2", "nope"]) == 2


def test_api_marks_many_and_annotates(client, store, restructurer) -> None:
    second = "sensor.other_custom"
    restructurer.entities = {**restructurer.entities, second: {**restructurer.entities[CUSTOM], "id": "registry-2"}}

    response = client.post("/api/deviations", json={"entity_ids": [CUSTOM, second]})
    assert response.status_code == 200
    assert set(response.get_json()["ids"]) == {"registry-1", "registry-2"}
    assert client.post("/api/deviations", json={"entity_ids": []}).status_code == 400

    assert client.patch("/api/deviations/entity/registry-1", json={"note": "legacy"}).status_code == 200
    assert client.patch("/api/deviations/entity/missing", json={"note": "x"}).status_code == 404
    listed = {item["id"]: item for item in client.get("/api/deviations").get_json()["entities"]}
    assert listed["registry-1"]["note"] == "legacy"


def test_api_lists_and_prunes_stale_marks(client, store, restructurer) -> None:
    store.mark("entities", "registry-1")  # the template still differs: needed
    store.mark("entities", "registry-gone", {"entity_id": "sensor.gone"})
    store.mark("devices", "device-1")  # home_assistant preset: name already matches

    listed = client.get("/api/deviations").get_json()
    stale = {item["id"]: item["stale"] for kind in ("entities", "devices") for item in listed[kind]}
    assert stale == {"registry-1": False, "registry-gone": True, "device-1": True}
    kept = next(item for item in listed["entities"] if item["id"] == "registry-1")
    assert kept["template_id"] and kept["template_id"] != CUSTOM

    assert client.post("/api/deviations/prune").get_json()["removed"] == 2
    assert store.all()["entities"].keys() == {"registry-1"}
    assert store.all()["devices"] == {}


def test_kept_z2m_name_is_not_drift_or_synced(client, store, restructurer, monkeypatch) -> None:
    restructurer.devices = {
        "device-1": {**restructurer.devices["device-1"], "identifiers": [["mqtt", "zigbee2mqtt_0xabc"]]}
    }
    monkeypatch.setattr(web_ui, "extract_z2m_ieee", lambda device: "0xabc" if device.get("identifiers") else None)

    async def names():
        return {"0xabc": "my zigbee name"}

    monkeypatch.setattr(web_ui, "_z2m_names", names)
    drifting = web_ui._hierarchy_device(restructurer, "device-1", restructurer.devices["device-1"], {"0xabc": "x"})
    assert drifting["z2m_drift"] is True

    assert client.post("/api/deviations", json={"z2m_device_id": "device-1"}).status_code == 200
    assert store.all()["z2m"]["device-1"]["name"] == "my zigbee name"
    kept = web_ui._hierarchy_device(restructurer, "device-1", restructurer.devices["device-1"], {"0xabc": "x"})
    assert (kept["z2m_drift"], kept["z2m_kept"]) == (False, True)

    plan = plan_device(restructurer, DeviceRequest("device-1", base_name="Thermostat"), {})
    preview = web_ui._z2m_rename(restructurer, plan, {}, {"0xabc": "x"})
    assert preview == {"current_name": "x", "new_name": "x", "changed": False, "kept": True}


def test_api_rejects_z2m_mark_for_other_devices(client) -> None:
    assert client.post("/api/deviations", json={"z2m_device_id": "device-1"}).status_code == 400
