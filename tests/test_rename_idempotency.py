"""Idempotency of device renames: running the same request again changes nothing.

Home Assistant is simulated: the registry is updated the way the rename worker
writes it, and states get the friendly names HA derives from the registry.
"""

import copy

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
import web_ui

DEVICE = "device-1"
MAPPINGS = {"humidity": "Feuchte"}


class FakeTypeMappings:
    @staticmethod
    def detect_integration(entity_id):
        return "example"

    @staticmethod
    def get_translation(type_key, language, integration, domain):
        return (type_key or domain).replace("_", " ").title()


def entity(entity_id, original_name, has_entity_name=True, **extra):
    return {
        "id": "reg-" + entity_id,
        "entity_id": entity_id,
        "device_id": DEVICE,
        "platform": "example",
        "original_name": original_name,
        "has_entity_name": has_entity_name,
        **extra,
    }


def build(tmp_path, preset):
    r = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / f"overrides-{preset}.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / f"templates-{preset}.json")),
    )
    r.naming_templates.apply_preset(preset)
    r.floors = {}
    r.areas = {"kitchen": {"area_id": "kitchen", "name": "Kitchen"}}
    r.devices = {DEVICE: {"id": DEVICE, "name": "Controller", "name_by_user": "Main Unit", "area_id": "kitchen"}}
    entities = [
        entity("sensor.main_unit_temperature", "Temperature", original_device_class="temperature"),
        entity("switch.main_unit", None),  # main entity: no name of its own
        entity("sensor.controller_power", "Controller Power", has_entity_name=False),  # legacy naming
        entity("sensor.main_unit_humidity", "Humidity", name="Air humidity"),  # user override
        entity("button.main_unit_identify", "Identify", name=""),  # explicit blank override
        entity("sensor.main_unit_battery", "battery"),
    ]
    helper = {
        "id": "reg-helper",
        "entity_id": "light.helper",
        "platform": "switch_as_x",
        "original_name": "Helper",
        "has_entity_name": True,
        "options": {"entity_id": "switch.main_unit"},
    }
    r.entities = {item["entity_id"]: item for item in entities} | {"light.helper": helper}
    return r


def states_for(r):
    """Friendly names as HA derives them from the registry."""
    states = []
    for entity_id, info in r.entities.items():
        device = r.devices.get(info.get("device_id") or "", {})
        device_name = device.get("name_by_user") or device.get("name")
        name = info["name"] if info.get("name") else info.get("original_name")
        if info.get("has_entity_name") and device_name:
            friendly = f"{device_name} {name}" if name else device_name
        else:
            # Nameless legacy entities of a device show its name (seen in practice).
            friendly = name or device_name or entity_id.partition(".")[2].replace("_", " ")
        states.append({"entity_id": entity_id, "attributes": {"friendly_name": friendly}})
    return states


def run(r, item, mappings=MAPPINGS):
    """Apply one device rename like ``_rename_device`` does; return what it changed."""
    states = states_for(r)
    preview = web_ui._preview_device_rename(r, {"device_id": DEVICE, **item}, states, mappings)
    preserved = web_ui._capture_device_entity_names(r, DEVICE, states)
    users = web_ui._capture_device_user_names(r, DEVICE)
    native = web_ui._capture_native_entity_names(r, DEVICE, states)
    derived = web_ui._capture_derived_suffixes(r, DEVICE, states)

    changed = []
    device = r.devices[DEVICE]
    if item.get("reset_device_name"):
        if web_ui._device_has_visible_override(device):
            r.devices = {**r.devices, DEVICE: {**device, "name_by_user": None}}
            changed.append(("device", device.get("name_by_user"), None))
    elif preview["device_changed"]:
        r.devices = {**r.devices, DEVICE: {**device, "name_by_user": preview["new_name"]}}
        changed.append(("device", device.get("name_by_user"), preview["new_name"]))

    plan = web_ui._plan_device_entity_changes(
        r,
        DEVICE,
        states,  # the worker keeps the states fetched before the device rename
        preserved,
        users,
        item.get("reset_entity_ids") is True,
        item.get("reset_entity_names") is True,
        item.get("entity_suffixes") or {},
        mappings,
        native_entity_names=native,
        derived_suffixes=derived,
    )
    entities = dict(r.entities)
    for old_id, new_id, name in plan:
        info = entities[old_id]
        if new_id == old_id and web_ui._entity_registry_name_matches(info, name):
            continue
        changed.append((old_id, new_id, info.get("name"), name))
        del entities[old_id]
        entities[new_id] = {**info, "entity_id": new_id, "name": name}
    r.entities = entities

    # The preview must have announced exactly what the worker did.
    announced = {e["old_id"] for e in preview["entities"] if e["changed"]}
    assert announced == {c[0] for c in changed if c[0] != "device"}
    return changed


ITEMS = [
    pytest.param({"base_name": "Main Unit"}, id="same-name"),
    pytest.param({"base_name": "Boiler"}, id="rename"),
    pytest.param({"base_name": "Boiler", "reset_entity_ids": True}, id="rename+reset-ids"),
    pytest.param({"base_name": "Boiler", "reset_entity_names": True}, id="rename+reset-names"),
    pytest.param({"reset_device_name": True}, id="reset-device"),
    pytest.param({"reset_device_name": True, "reset_entity_ids": True}, id="reset-device+ids"),
    pytest.param(
        {"reset_device_name": True, "reset_entity_ids": True, "reset_entity_names": True}, id="reset-all"
    ),
    pytest.param(
        {"base_name": "Boiler", "entity_suffixes": {"sensor.main_unit_temperature": "Water"}}, id="explicit-suffix"
    ),
]


@pytest.mark.parametrize("preset", ["home_assistant", "entity_manager"])
@pytest.mark.parametrize("item", ITEMS)
def test_second_identical_run_changes_nothing(tmp_path, preset, item) -> None:
    r = build(tmp_path, preset)
    run(r, item)
    after_first = copy.deepcopy((r.devices, r.entities))

    # A repeated request carries no explicit edits: those were applied already.
    repeat = {key: value for key, value in item.items() if key != "entity_suffixes"}
    assert run(r, repeat) == []
    assert (r.devices, r.entities) == after_first


def converges(preset, item) -> bool:
    """Whether the normal naming rules agree with the result of ``item``.

    Resetting names to the integration's deliberately departs from templates
    and learned translations that produce other names: the entity_manager
    device template adds the area, and name templates or mappings may rename
    entities. Afterwards the normal view proposes those names again.
    """
    if item.get("reset_entity_names"):
        return False
    return not (item.get("reset_device_name") and preset == "entity_manager")


@pytest.mark.parametrize("preset", ["home_assistant", "entity_manager"])
@pytest.mark.parametrize("item", ITEMS)
def test_plain_device_rename_afterwards_changes_nothing(tmp_path, preset, item) -> None:
    """After a run, re-saving the device under its current name is a no-op."""
    if not converges(preset, item):
        pytest.skip("a reset to integration names conflicts with these naming rules by design")
    r = build(tmp_path, preset)
    run(r, item)
    base = r._base_device_name(
        r.devices[DEVICE].get("name_by_user") or r.devices[DEVICE]["name"],
        r.build_naming_context("switch.main_unit" if "switch.main_unit" in r.entities else next(iter(r.entities)), {}),
    )
    assert run(r, {"base_name": base}) == []


@pytest.mark.parametrize("original_name", [None, "C - 1PP - Kardio"])
@pytest.mark.parametrize(
    "item",
    [
        {"base_name": "Vypínač"},
        {"base_name": "Vypínač", "reset_entity_names": True},
        {"base_name": "Vypínač", "reset_entity_ids": True},
    ],
)
def test_old_area_slug_in_entity_id_is_not_kept_as_suffix(tmp_path, original_name, item) -> None:
    """A legacy main entity whose object ID is just the area ID gets an empty suffix.

    The area was created as "C - 1PP - Kardio" (ID c_1pp_kardio) and later
    renamed to "Kardio"; the entity ID template uses ``{area_id}``.
    """
    r = build(tmp_path, "home_assistant")
    r.naming_templates.set_templates(
        {"device_name": "{device}", "entity_name": "{entity}", "entity_id": "{area_id} {device} {entity}"}
    )
    r.areas = {"c_1pp_kardio": {"area_id": "c_1pp_kardio", "name": "Kardio"}}
    r.devices = {
        DEVICE: {"id": DEVICE, "name": "Shelly Plus 1", "name_by_user": "C - 1PP - Kardio - Vypínač",
                 "area_id": "c_1pp_kardio"}
    }
    r.entities = {"switch.c_1pp_kardio": entity("switch.c_1pp_kardio", original_name, has_entity_name=False)}

    run(r, item)

    assert list(r.entities) == ["switch.c_1pp_kardio_vypinac"]
    assert run(r, item) == []
    if converges("home_assistant", item):
        assert run(r, {"base_name": "Vypínač"}) == []


@pytest.mark.parametrize("has_entity_name", [True, False])
@pytest.mark.parametrize("original_name", [None, ""])
@pytest.mark.parametrize(
    "device_name, entity_id, broken_name",
    [
        ("Strop - L", "update.c_1pp_kardio_strop_l_strop_l_c_1pp_kardio_strop_l", "Strop L c_1pp_kardio Strop L"),
        ("Strop - R", "update.c_1pp_kardio_strop_r_c_1pp_kardio_c_1pp_kardio_strop_r",
         "C 1Pp Kardio C 1Pp Kardio Strop R"),
    ],
)
def test_reset_repairs_names_broken_by_earlier_renames(
    tmp_path, has_entity_name, original_name, device_name, entity_id, broken_name
) -> None:
    """A stored name that only repeats hierarchy must not end up in the ID again."""
    r = build(tmp_path, "home_assistant")
    r.naming_templates.set_templates(
        {"device_name": "{device}", "entity_name": "{entity}", "entity_id": "{area_id} {device} {entity}"}
    )
    r.areas = {"c_1pp_kardio": {"area_id": "c_1pp_kardio", "name": "Kardio"}}
    r.devices = {DEVICE: {"id": DEVICE, "name": "shelly1-ABC", "name_by_user": device_name, "area_id": "c_1pp_kardio"}}
    r.entities = {entity_id: entity(entity_id, original_name, has_entity_name=has_entity_name, name=broken_name)}
    item = {"base_name": device_name, "reset_entity_ids": True, "reset_entity_names": True}
    expected = "update.c_1pp_kardio_" + device_name.replace(" - ", "_").lower()

    run(r, item)

    assert list(r.entities) == [expected]
    assert r.entities[expected]["name"] is None
    assert run(r, item) == []


@pytest.mark.parametrize("preset", ["home_assistant", "entity_manager"])
@pytest.mark.parametrize("entity_id", ["binary_sensor.c_1pp_kardio_okno_leve_okno",
                                       "binary_sensor.c_1pp_kardio_okno_leve_window"])
@pytest.mark.parametrize(
    "item",
    [
        pytest.param({"base_name": "Okno - levé"}, id="same-name"),
        pytest.param({"base_name": "Okno - levé", "reset_entity_ids": True}, id="reset-ids"),
        pytest.param({"base_name": "Okno - levé", "reset_entity_names": True}, id="reset-names"),
    ],
)
def test_object_id_suffix_of_nameless_entity_is_not_written_as_name(tmp_path, preset, entity_id, item) -> None:
    """A suffix kept from the object ID only keeps the ID distinct; it is no name."""
    r = build(tmp_path, preset)
    r.naming_templates.set_templates(
        {**r.naming_templates.get_templates(), "entity_id": "{area_id} {device} {entity}"}
    )
    r.areas = {"c_1pp_kardio": {"area_id": "c_1pp_kardio", "name": "Kardio"}}
    r.devices = {DEVICE: {"id": DEVICE, "name": "HmIP-SWDO", "name_by_user": "Okno - levé", "area_id": "c_1pp_kardio"}}
    r.entities = {entity_id: entity(entity_id, None, has_entity_name=False, original_device_class="window")}

    changed = run(r, item)

    if preset == "home_assistant":
        assert changed == []
        assert r.entities[entity_id].get("name") is None
    else:
        # Full names from the template, but without the object-ID fragment.
        assert [entity_id] == list(r.entities)
        assert r.entities[entity_id].get("name") in (None, "Kardio Okno - levé")
    assert run(r, item) == []
