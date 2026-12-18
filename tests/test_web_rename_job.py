"""Tests for the rename endpoints and jobs.

Endpoint tests check validation and enqueueing; the worker is not started, so
enqueued jobs stay queued. Job tests run a handler against fake HA services
and a real registry snapshot, planned by ``rename_planner``.
"""

import asyncio

import pytest

from entity_restructurer import EntityRestructurer
from jobs import TERMINAL_STATES, JobStore, JobWorker
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
from rename_planner import (
    DeviceRequest,
    RenameOptions,
    effective_registry_name,
    plan_device,
    registry_name_matches,
)
import web_ui


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path), terminal_states=TERMINAL_STATES)
    monkeypatch.setitem(web_ui.renamer_state, "job_store", store)
    monkeypatch.setitem(web_ui.renamer_state, "worker", JobWorker(store))
    web_ui.app.config["TESTING"] = True
    return web_ui.app.test_client(), store


def test_rename_device_enqueues_job(client):
    c, store = client
    resp = c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "Kitchen Light"})
    assert resp.status_code == 202
    body = resp.get_json()
    assert body["type"] == "rename_device"
    assert body["state"] == "queued"
    assert store.load(body["job_id"])["payload"] == {"device_id": "dev1", "base_name": "Kitchen Light"}


def test_blank_entity_override_is_distinct_from_cleared_name() -> None:
    """An explicit blank suppresses the native name; null exposes it."""
    assert effective_registry_name({"name": "", "original_name": "Native"}) == ""
    assert effective_registry_name({"name": None, "original_name": "Native"}) == "Native"
    assert registry_name_matches({"name": "", "original_name": "Native"}, "") is True
    assert registry_name_matches({"name": None, "original_name": "Native"}, "") is False
    assert registry_name_matches({"name": None, "original_name": None}, "") is True
    assert registry_name_matches({"name": None, "original_name": "Native"}, None) is True
    assert registry_name_matches({"name": "Custom", "original_name": "Native"}, None) is False


def test_entity_name_match_prefers_user_override() -> None:
    """A user override, including a stale one, takes precedence over the native name."""
    entity = {"name": "Old custom name", "original_name": "Firmware"}

    assert registry_name_matches(entity, "Firmware") is False
    assert registry_name_matches(entity, "Old custom name") is True


def test_rename_device_enqueues_entity_id_reset(client):
    """Single-device renames can explicitly rebuild every entity ID."""
    c, store = client

    response = c.post(
        "/api/rename_device",
        json={"device_id": "dev1", "base_name": "Kitchen Light", "reset_entity_ids": True},
    )

    assert response.status_code == 202
    job = response.get_json()
    assert store.load(job["job_id"])["payload"] == {
        "device_id": "dev1",
        "base_name": "Kitchen Light",
        "reset_entity_ids": True,
    }


def test_rename_device_missing_field_is_400(client):
    c, _ = client
    resp = c.post("/api/rename_device", json={"device_id": "dev1"})
    assert resp.status_code == 400


def test_rename_device_duplicate_job_is_409(client):
    """Only concurrent jobs for the same device are rejected."""
    c, _ = client
    assert c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "A"}).status_code == 202
    dup = c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "B"})
    assert dup.status_code == 409


def test_rename_devices_may_share_display_name(client):
    """HA permits separate devices to use the same display name."""
    c, _ = client

    assert c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "Lamp"}).status_code == 202
    assert c.post("/api/rename_device", json={"device_id": "dev2", "base_name": "Lamp"}).status_code == 202


def test_batch_device_rename_enqueues_sanitized_changes(client):
    """A batch request stores all independently editable device names."""
    c, store = client

    response = c.post(
        "/api/rename_devices",
        json={
            "devices": [
                {"device_id": "dev1", "base_name": " Hall Lamp ", "reset_entity_ids": True},
                {"device_id": "dev2", "base_name": "Kitchen Lamp"},
            ]
        },
    )

    assert response.status_code == 202
    job = response.get_json()
    assert job["type"] == "rename_devices"
    assert store.load(job["job_id"])["payload"]["devices"] == [
        {"device_id": "dev1", "base_name": "Hall Lamp", "reset_entity_ids": True},
        {"device_id": "dev2", "base_name": "Kitchen Lamp"},
    ]


@pytest.mark.parametrize(
    "devices,error",
    [
        ([], "Select at least one device"),
        ([{"device_id": "dev1", "base_name": ""}], "Invalid device name"),
        ([{"device_id": "dev1", "base_name": 3}], "Invalid device name"),
        (
            [
                {"device_id": "dev1", "base_name": "One"},
                {"device_id": "dev1", "base_name": "Two"},
            ],
            "appears more than once",
        ),
    ],
)
def test_batch_device_rename_rejects_invalid_changes(client, devices, error):
    """Malformed or duplicate device rows are rejected before enqueueing."""
    c, _ = client

    response = c.post("/api/rename_devices", json={"devices": devices})

    assert response.status_code == 400
    assert error in response.get_json()["error"]


def test_batch_device_rename_rejects_device_in_another_rename(client):
    """A device cannot be queued in both a single and batch rename."""
    c, _ = client
    assert c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "One"}).status_code == 202

    response = c.post(
        "/api/rename_devices",
        json={"devices": [{"device_id": "dev1", "base_name": "Two"}]},
    )

    assert response.status_code == 409
    assert response.get_json()["device_ids"] == ["dev1"]


def test_single_device_rename_rejects_device_in_batch(client):
    """The overlap guard works regardless of which rename type was queued first."""
    c, _ = client
    assert (
        c.post(
            "/api/rename_devices",
            json={"devices": [{"device_id": "dev1", "base_name": "One"}]},
        ).status_code
        == 202
    )

    response = c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "Two"})

    assert response.status_code == 409


def test_job_get_and_list(client):
    c, _ = client
    jid = c.post("/api/rename_device", json={"device_id": "dev1", "base_name": "A"}).get_json()["job_id"]
    assert c.get(f"/api/jobs/{jid}").get_json()["job_id"] == jid
    assert c.get("/api/jobs/does-not-exist").status_code == 404
    listing = c.get("/api/jobs").get_json()["jobs"]
    assert [j["job_id"] for j in listing] == [jid]


def test_batch_device_rename_accepts_name_reset_without_name(client):
    """A device-name reset needs no client name; flags are stored only when set."""
    c, store = client

    response = c.post(
        "/api/rename_devices",
        json={
            "devices": [
                {"device_id": "dev1", "reset_device_name": True, "reset_entity_names": True},
                {"device_id": "dev2", "base_name": "Lamp", "reset_device_name": False},
            ]
        },
    )

    assert response.status_code == 202
    assert store.load(response.get_json()["job_id"])["payload"]["devices"] == [
        {"device_id": "dev1", "reset_device_name": True, "reset_entity_names": True},
        {"device_id": "dev2", "base_name": "Lamp"},
    ]


# --- planning ------------------------------------------------------------------


class FakeTypeMappings:
    @staticmethod
    def detect_integration(entity_id):
        return "example"

    @staticmethod
    def get_translation(type_key, language, integration, domain):
        return (type_key or domain).replace("_", " ").title()


@pytest.fixture
def registry(tmp_path):
    """A real registry snapshot: device "Hall Lamp" (integration "Hue lamp") in the hall."""
    restructurer = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.floors = {}
    restructurer.areas = {"hall": {"area_id": "hall", "name": "Hall"}}
    restructurer.devices = {"dev1": {"id": "dev1", "name": "Hue lamp", "name_by_user": "Hall Lamp", "area_id": "hall"}}
    restructurer.entities = {}
    return restructurer


def add_entity(restructurer, entity_id, original_name, **extra):
    info = {
        "id": "reg-" + entity_id,
        "entity_id": entity_id,
        "device_id": "dev1",
        "platform": "example",
        "original_name": original_name,
        "has_entity_name": True,
        **extra,
    }
    restructurer.entities = {**restructurer.entities, entity_id: info}


def planned(restructurer, states_by_id=None, base_name="Wall Switch", **options):
    request = DeviceRequest("dev1", base_name=base_name, options=RenameOptions(**options))
    plan = plan_device(restructurer, request, states_by_id or {})
    return [(entity.old_id, entity.new_id, entity.name) for entity in plan.entities]


def test_device_rename_keeps_distinct_native_names(registry) -> None:
    add_entity(registry, "event.old_left", "Button Left")
    add_entity(registry, "event.old_right", "Button Right")

    assert planned(registry) == [
        ("event.old_left", "event.hall_wall_switch_button_left", None),
        ("event.old_right", "event.hall_wall_switch_button_right", None),
    ]


def test_device_rename_reset_ids_uses_native_names(registry) -> None:
    """An ID reset ignores the user's suffix for the ID and the name."""
    add_entity(registry, "sensor.custom_id", "Temperature", name="My displayed temperature")

    assert planned(registry, reset_entity_ids=True) == [
        ("sensor.custom_id", "sensor.hall_wall_switch_temperature", None)
    ]


def test_device_rename_reset_names_clears_overrides(registry) -> None:
    add_entity(registry, "sensor.custom_id", "Temperature", name="My displayed temperature")

    assert planned(registry, reset_entity_names=True) == [
        ("sensor.custom_id", "sensor.hall_wall_switch_temperature", None)
    ]


def test_device_rename_includes_switch_as_light_helper(registry) -> None:
    """Helpers linked by source entity ID or registry UUID are named after the device."""
    add_entity(registry, "switch.hall_lamp", None)
    registry.entities = {
        **registry.entities,
        "light.hall_lamp": {
            "id": "helper-registry-id",
            "entity_id": "light.hall_lamp",
            "device_id": None,
            "platform": "switch_as_x",
            "options": {"switch_as_x": {"entity_id": "reg-switch.hall_lamp", "invert": False}},
            "original_name": None,
            "has_entity_name": True,
        },
        "sensor.unrelated": {"entity_id": "sensor.unrelated", "options": {"x": {"entity_id": "sensor.elsewhere"}}},
    }

    assert planned(registry) == [
        ("switch.hall_lamp", "switch.hall_wall_switch", None),
        ("light.hall_lamp", "light.hall_wall_switch", None),
    ]


def test_device_rename_uses_names_captured_before_device_change(registry) -> None:
    """Legacy names starting with the old device name keep only their entity part."""
    add_entity(registry, "sensor.hall_lamp_energy", "Hall Lamp Energy", has_entity_name=False)
    add_entity(registry, "sensor.hall_lamp_voltage", "Hall Lamp Voltage", has_entity_name=False)

    assert planned(registry) == [
        ("sensor.hall_lamp_energy", "sensor.hall_wall_switch_energy", "Energy"),
        ("sensor.hall_lamp_voltage", "sensor.hall_wall_switch_voltage", "Voltage"),
    ]


def test_device_rename_preserves_explicit_ha_entity_name(registry) -> None:
    """Renaming a device keeps the entity name the user assigned in HA."""
    add_entity(registry, "sensor.hall_lamp_power", "Switch power", name="Power")

    assert planned(registry) == [("sensor.hall_lamp_power", "sensor.hall_wall_switch_power", "Power")]


# --- jobs against fake HA services ---------------------------------------------------


class FakeContext:
    def progress(self, completed: int, total: int, **details) -> None:
        """Accept a progress update."""

    def log(self, level: str, message: str) -> None:
        """Accept a worker log entry."""


@pytest.fixture
def ha(registry, monkeypatch):
    """Fake HA services around ``registry``; records what a job writes."""
    calls = {"device": [], "entity": [], "dashboards": []}
    states = []

    class FakeWebSocket:
        def __init__(self, url: str, token: str) -> None:
            """Accept connection details."""

        async def connect(self) -> None:
            """Open the fake connection."""

        async def disconnect(self) -> None:
            """Close the fake connection."""

    class FakeDependencyUpdater:
        def __init__(self, base_url: str, token: str) -> None:
            """Accept connection settings."""

        async def get_states(self) -> list[dict]:
            return states

        async def update_all_dependencies_batch(self, *args, **kwargs) -> dict:
            raise RuntimeError("automation API unavailable")

    class FakeReferenceUpdater:
        def __init__(self, *args) -> None:
            """Accept updater dependencies."""

        async def scan_config_renames(self, rename_pairs, stale_candidates) -> list:
            return []

        async def update_dashboards(self, rename_pairs: list) -> dict:
            calls["dashboards"].append(rename_pairs)
            return {"updated": ["lovelace"], "manual": []}

    class FakeDeviceRegistry:
        def __init__(self, websocket) -> None:
            """Accept the worker WebSocket."""

        async def rename_device(self, device_id: str, new_name) -> bool:
            calls["device"].append((device_id, new_name))
            return True

    class FakeEntityRegistry:
        def __init__(self, websocket) -> None:
            """Accept the worker WebSocket."""

        async def rename_entity(self, old_id: str, new_id, name, enable: bool = False) -> None:
            calls["entity"].append((old_id, new_id, name))

    async def no_reload(websocket) -> None:
        """Keep the prepared registry snapshot."""

    async def fake_init_client() -> None:
        """Keep the prepared restructurer."""

    async def fake_sync(*args) -> dict:
        return {"supported": False, "synced": False}

    monkeypatch.setattr(registry, "load_structure", no_reload)
    monkeypatch.setenv("HA_URL", "http://homeassistant:8123")
    monkeypatch.setenv("HA_TOKEN", "token")
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", registry)
    monkeypatch.setattr(web_ui, "HomeAssistantWebSocket", FakeWebSocket)
    monkeypatch.setattr(web_ui, "DependencyUpdater", FakeDependencyUpdater)
    monkeypatch.setattr(web_ui, "ReferenceUpdater", FakeReferenceUpdater)
    monkeypatch.setattr(web_ui, "LovelaceUpdater", lambda websocket: object())
    monkeypatch.setattr(web_ui, "DeviceRegistry", FakeDeviceRegistry)
    monkeypatch.setattr(web_ui, "EntityRegistry", FakeEntityRegistry)
    monkeypatch.setattr(web_ui, "init_client", fake_init_client)
    monkeypatch.setattr(web_ui, "_sync_z2m_name", fake_sync)
    monkeypatch.setattr(web_ui, "_suffix_mappings", lambda: {})
    monkeypatch.setattr(web_ui, "_unfinished_job_for_entity", lambda entity_id: None)
    return calls


def test_device_rename_reset_clears_device_name_override(registry, ha) -> None:
    """A device-name reset removes name_by_user and reports the integration name."""
    add_entity(registry, "light.hall_lamp", None, name="Ceiling")

    payload = {"device_id": "dev1", "reset_device_name": True, "reset_entity_names": True}
    result = asyncio.run(web_ui.rename_device_handler({"payload": payload}, FakeContext()))

    assert ha["device"] == [("dev1", None)]
    assert ha["entity"] == [("light.hall_lamp", "light.hall_hue_lamp", None)]
    assert result["new_name"] == "Hue lamp"
    assert result["message"].startswith("Device reset to: Hue lamp")


def test_device_rename_updates_dashboards_when_dependency_update_fails(registry, ha) -> None:
    """A REST failure cannot discard a successful entity rename from the dashboard batch."""
    add_entity(registry, "light.old_lamp", None)

    payload = {"device_id": "dev1", "base_name": "New Lamp"}
    result = asyncio.run(web_ui.rename_device_handler({"payload": payload}, FakeContext()))

    assert ha["device"] == [("dev1", "New Lamp")]
    assert result["entities_updated"] == 1
    assert result["entities_failed"] == 0
    assert result["dashboards_updated"] == ["lovelace"]
    assert ha["dashboards"] == [[("light.old_lamp", "light.hall_new_lamp")]]


def test_execute_direct_plans_on_the_server(registry, ha) -> None:
    """Entity batches carry only entity IDs and edits; the job plans the rest."""
    add_entity(registry, "sensor.old_temperature", "Temperature")
    add_entity(registry, "sensor.hall_lamp_humidity", "Humidity")

    job = {
        "payload": {
            "entities": [
                {"entity_id": "sensor.old_temperature", "suffix": "Inside"},
                {"entity_id": "sensor.hall_lamp_humidity"},
                {"entity_id": "sensor.gone"},
            ]
        }
    }
    result = asyncio.run(web_ui.execute_direct_handler(job, FakeContext()))

    assert ha["entity"] == [("sensor.old_temperature", "sensor.hall_lamp_inside", "Inside")]
    assert [item["entity_id"] for item in result["skipped"]] == ["sensor.hall_lamp_humidity"]
    assert result["failed"] == [{"entity_id": "sensor.gone", "error": "Unknown entity"}]


def rename_entity(body):
    with web_ui.app.test_request_context("/api/rename_entity", method="POST", json=body):
        return asyncio.run(web_ui._rename_entity_async())


def test_single_entity_rename_can_store_blank_name(registry, ha) -> None:
    """An explicitly empty suffix stores "" instead of being treated as missing."""
    add_entity(registry, "light.hall_hall_lamp_ceiling", "Ceiling")

    response = rename_entity({"entity_id": "light.hall_hall_lamp_ceiling", "suffix": ""})

    assert response.get_json()["success"] is True
    assert ha["entity"] == [("light.hall_hall_lamp_ceiling", "light.hall_lamp", "")]


def test_single_entity_rename_can_remove_friendly_name_override(registry, ha) -> None:
    """``reset_name`` removes the user's name and keeps the ID."""
    add_entity(registry, "light.kitchen_lamp", "Ceiling", name="Custom")

    response = rename_entity({"entity_id": "light.kitchen_lamp", "reset_name": True})

    assert response.get_json()["success"] is True
    assert ha["entity"] == [("light.kitchen_lamp", None, None)]


def test_init_client_recreates_missing_restructurer(monkeypatch) -> None:
    """A worker can restore the restructurer when the REST client already exists."""
    client = object()
    monkeypatch.setitem(web_ui.renamer_state, "client", client)
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", None)

    assert asyncio.run(web_ui.init_client()) is client
    assert web_ui.renamer_state["restructurer"].client is client


def test_batch_device_rename_continues_after_individual_failure(monkeypatch) -> None:
    """A failed device is recorded without preventing later devices from running."""
    calls = []

    async def fake_rename_device(payload: dict, ctx: object, update_references: bool = True, session=None) -> dict:
        """Return a success, failure, and warning for three generic devices."""
        device_id = payload["device_id"]
        calls.append(device_id)
        assert update_references is False
        assert session is not None
        if device_id == "dev2":
            raise RuntimeError("registry unavailable")
        return {
            "entities_failed": 1 if device_id == "dev3" else 0,
            "z2m_failed": None,
            "rename_pairs": [(f"light.{device_id}_old", f"light.{device_id}_new")],
        }

    class RecordingContext:
        def __init__(self) -> None:
            self.progress_events = []
            self.log_events = []

        def progress(self, done: int, total: int, current: str = "") -> None:
            self.progress_events.append((done, total, current))

        def log(self, step: str, message: str) -> None:
            self.log_events.append((step, message))

    reference_calls = []

    async def fake_references(rename_pairs: list, ctx: object) -> dict:
        """Accept the batch's single reference update."""
        reference_calls.append(rename_pairs)
        return {
            "dependencies_updated": 0,
            "dependency_errors": [],
            "dashboards_updated": [],
            "dashboard_manual_updates": [],
            "action_required": [],
        }

    sessions = []

    class FakeSession:
        closed = False

        async def close(self) -> None:
            self.closed = True

    async def fake_open_session() -> FakeSession:
        sessions.append(FakeSession())
        return sessions[-1]

    monkeypatch.setattr(web_ui, "_rename_device", fake_rename_device)
    monkeypatch.setattr(web_ui, "_update_batch_references", fake_references)
    monkeypatch.setattr(web_ui, "_open_rename_session", fake_open_session)
    context = RecordingContext()
    job = {
        "payload": {
            "devices": [
                {"device_id": "dev1", "base_name": "One"},
                {"device_id": "dev2", "base_name": "Two"},
                {"device_id": "dev3", "base_name": "Three"},
            ]
        }
    }

    result = asyncio.run(web_ui.rename_devices_handler(job, context))

    assert calls == ["dev1", "dev2", "dev3"]
    assert (result["completed"], result["warnings"], result["failed"]) == (1, 1, 1)
    assert [device["status"] for device in result["devices"]] == ["completed", "failed", "warning"]
    assert (3, 4, "Finished Three") in context.progress_events
    assert context.progress_events[-1] == (4, 4, "Done")
    # References are rewritten once, for every device that succeeded.
    assert reference_calls == [[("light.dev1_old", "light.dev1_new"), ("light.dev3_old", "light.dev3_new")]]
    assert all("rename_pairs" not in device.get("result", {}) for device in result["devices"])
    # One session for dev1; the failure of dev2 replaces it for dev3. Both are closed.
    assert len(sessions) == 2
    assert all(session.closed for session in sessions)


def test_device_type_prefers_control_domain_over_diagnostics() -> None:
    """Device browsing categories use the most useful exposed domain."""
    assert web_ui._device_type_from_domains(["sensor", "binary_sensor", "light"]) == "light"
    assert web_ui._device_type_from_domains(["sensor", "binary_sensor"]) == "sensor"
    assert web_ui._device_type_from_domains([]) is None


def test_batch_rename_enqueues_entities_without_device(client):
    """Entities without a device ride along in the device batch, with the batch's reset options."""
    c, store = client

    response = c.post(
        "/api/rename_devices",
        json={
            "devices": [{"device_id": "dev1", "base_name": "Hall Lamp"}],
            "entities": [{"entity_id": "automation.lights"}, {"entity_id": "script.night", "suffix": " Night "}],
            "entity_options": {"reset_entity_ids": True, "reset_entity_names": False},
        },
    )

    assert response.status_code == 202
    payload = store.load(response.get_json()["job_id"])["payload"]
    assert payload["entities"] == [{"entity_id": "automation.lights"}, {"entity_id": "script.night", "suffix": "Night"}]
    assert payload["entity_options"] == {"reset_entity_ids": True}


def test_batch_rename_accepts_only_entities(client):
    c, store = client

    response = c.post("/api/rename_devices", json={"devices": [], "entities": [{"entity_id": "automation.lights"}]})

    assert response.status_code == 202
    assert store.load(response.get_json()["job_id"])["payload"]["devices"] == []


@pytest.mark.parametrize(
    "body,error",
    [
        ({"devices": [], "entities": []}, "Select at least one device or entity"),
        ({"entities": [{"entity_id": "automation.lights"}, {"entity_id": "automation.lights"}]}, "more than once"),
        ({"entities": [{"entity_id": "automation.lights"}], "entity_options": []}, "entity_options"),
    ],
)
def test_batch_rename_rejects_invalid_entities(client, body, error):
    c, _ = client

    response = c.post("/api/rename_devices", json=body)

    assert response.status_code == 400
    assert error in response.get_json()["error"]


def add_automation(restructurer, entity_id, original_name, **extra):
    """An entity without a device, assigned to the hall like an automation."""
    add_entity(restructurer, entity_id, original_name, device_id=None, area_id="hall", platform="automation", **extra)


def test_batch_job_renames_devices_and_entities_without_device(registry, ha) -> None:
    """One job renames the device and the automations; references are rewritten once for both."""
    add_entity(registry, "light.old_lamp", None)
    add_automation(registry, "automation.old_lights", "Lights")
    add_automation(registry, "automation.hall_motion", "Motion")  # already right

    job = {
        "payload": {
            "devices": [{"device_id": "dev1", "base_name": "New Lamp"}],
            "entities": [{"entity_id": "automation.old_lights"}, {"entity_id": "automation.hall_motion"}],
            "entity_options": {},
        }
    }
    result = asyncio.run(web_ui.rename_devices_handler(job, FakeContext()))

    assert ha["entity"] == [
        ("light.old_lamp", "light.hall_new_lamp", None),
        ("automation.old_lights", "automation.hall_lights", None),
    ]
    assert result["entities"]["renamed"] == [
        {"old_id": "automation.old_lights", "new_id": "automation.hall_lights", "name": "Lights"}
    ]
    assert result["entities"]["skipped"] == ["automation.hall_motion"]
    assert ha["dashboards"] == [
        [("light.old_lamp", "light.hall_new_lamp"), ("automation.old_lights", "automation.hall_lights")]
    ]
    assert result["message"].startswith("1 devices renamed; 1 entities without a device renamed")


def test_batch_preview_plans_entities_without_device(registry, ha) -> None:
    add_automation(registry, "automation.old_lights", "Lights", name="Hall Lights")
    web_ui.app.config["TESTING"] = True

    response = web_ui.app.test_client().post(
        "/api/rename_devices/preview",
        json={
            "entities": [{"entity_id": "automation.old_lights"}],
            "entity_options": {"reset_entity_ids": True, "reset_entity_names": True},
        },
    )

    assert response.status_code == 200
    [entity] = response.get_json()["entities"]
    assert (entity["old_id"], entity["new_id"], entity["new_name"]) == (
        "automation.old_lights",
        "automation.hall_lights",
        "Lights",
    )
