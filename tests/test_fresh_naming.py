"""Fresh naming: every entity named as if its device were added now.

Each row is one entity as Home Assistant 2026.11 reports it (taken from a real
installation unless noted) and what a full reset must make of it. The rule
under test:

* the suffix is the integration's name (``original_name``) without the area,
  floor and device names it starts with, in any spelling;
* an entity left without a name is the device's main entity, in any domain;
* a name is stored only where it differs from the integration's: nothing
  when the integration's is right, its cleaned form when it repeats the
  device, ``""`` (main entity) when nothing is left of it.

Inputs are only what the integration supplies plus the user's device name,
area and templates: the current entity ID, a name the user set and the
displayed (friendly) name never influence the result.
"""

from dataclasses import dataclass, field
from typing import Any, Optional

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
from rename_planner import DeviceRequest, RenameOptions, plan_device

TEMPLATES = {"entity_id": "{area_id} {device} {entity}"}
FLOORS = {
    "c_1np": "C - 1NP",
    "c_1pp": "C - 1PP",
    "a_1np": "A - 1NP",
    "b_1pp": "B - 1PP",
}
AREAS = {
    "c_1np_obyvak": ("C - Obývák", "c_1np"),
    "c_1pp_kardio": ("Kardio", "c_1pp"),
    "c_1pp_relax": ("Relax", "c_1pp"),
    "c_1pp_posilovna": ("Posilovna", "c_1pp"),
    "a_1np_chodba": ("A - 1 NP - Chodba", "a_1np"),
    "b_1pp_dolni_garaz": ("Dolní garáž", "b_1pp"),
    "living_room": ("Living room", None),
}


@dataclass
class Case:
    """One entity on its own device, and the expected fresh result."""

    entity_id: str
    original_name: Optional[str]
    area_id: str
    integration_device_name: str
    user_device_name: Optional[str]
    expected_id: str
    expected_name: Optional[str]  # registry name to store; None: the integration's
    registry: dict[str, Any] = field(default_factory=dict)  # extra registry fields


CASES = {
    # --- Integrations repeating the device name: HA shows it twice (A) ---
    "esphome name repeats the device": Case(
        "light.c_1pp_relax_hudba_c_1pp_relax_hudba_led",
        "C - 1PP - Relax - Hudba LED",
        "c_1pp_relax",
        "C - 1PP - Relax - Hudba",
        None,
        "light.c_1pp_relax_hudba_led",
        "LED",
    ),
    "shelly relay name repeats the device": Case(
        "switch.a_1np_chodba_strop_relay",
        "A - 1NP - Chodba - Strop Relay",
        "a_1np_chodba",
        "A - 1NP - Chodba - Strop",
        None,
        "switch.a_1np_chodba_strop_relay",
        "Relay",
    ),
    "shelly name repeats a renamed device": Case(
        "switch.b_1pp_dolni_garaz_vrata_door_open_close",
        "B - 1PP - Dolní garáž - Vrata - Door open/close",
        "b_1pp_dolni_garaz",
        "B - 1PP - Dolní garáž - Vrata",
        "Vrata",
        "switch.b_1pp_dolni_garaz_vrata_door_open_close",
        "Door open/close",
    ),
    "keyboard named exactly like its device (test case)": Case(
        "binary_sensor.old_keyboard",
        "Keyboard (device 5)",
        "living_room",
        "Keyboard (device 5)",
        None,
        "binary_sensor.living_room_keyboard_device_5",
        "",
    ),
    # --- Old full names: area or floor in another spelling ---
    "template switch named floor + area + device": Case(
        "switch.c_1np_obyvak_projektor",
        "C - 1NP - Obývák - Projektor",
        "c_1np_obyvak",
        "C - 1NP - Projektor",
        "Projektor",
        "switch.c_1np_obyvak_projektor",
        "",
        {"platform": "template"},
    ),
    # --- No name of its own: the main entity, in any domain (C) ---
    "music assistant player": Case(
        "media_player.c_1np_obyvak_apple_tv_music_assistant",
        None,
        "c_1np_obyvak",
        "C - 1NP - Obyvak - Apple TV",
        "Apple TV - Music Assistant",
        "media_player.c_1np_obyvak_apple_tv_music_assistant",
        None,
    ),
    "homematic window sensor keeps no _window": Case(
        "binary_sensor.c_1pp_kardio_okno_leve_window",
        None,
        "c_1pp_kardio",
        "HmIP-SWDO",
        "Okno - levé",
        "binary_sensor.c_1pp_kardio_okno_leve",
        None,
        {"original_device_class": "window", "translation_key": "state"},
    ),
    "zigbee2mqtt firmware update": Case(
        "update.c_1pp_kardio_strop_l",
        None,
        "c_1pp_kardio",
        "0x54ef441000a8df94",
        "Strop - L",
        "update.c_1pp_kardio_strop_l",
        None,
        {"original_device_class": "firmware", "entity_category": "config"},
    ),
    # --- Names that only repeat the domain are real names (B) ---
    "update entity named Update": Case(
        "update.c_1pp_kardio_okno_leve_update",
        "Update",
        "c_1pp_kardio",
        "HmIP-SWDO",
        "Okno - levé",
        "update.c_1pp_kardio_okno_leve_update",
        None,
        {"entity_category": "config"},
    ),
    "older zigbee2mqtt light named device + light (test case)": Case(
        "light.controller_light",
        "Controller_light",
        "living_room",
        "Controller",
        None,
        "light.living_room_controller_light",
        "light",
    ),
    # --- Ordinary names stay as the integration gives them ---
    "shelly power sensor": Case(
        "sensor.c_1np_obyvak_projektor_power",
        "Power",
        "c_1np_obyvak",
        "C - 1NP - Projektor",
        "Projektor",
        "sensor.c_1np_obyvak_projektor_power",
        None,
    ),
}


def build(tmp_path, case: Case, user_name: Optional[str] = None) -> EntityRestructurer:
    restructurer = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=None,
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    restructurer.type_mappings = None
    restructurer.naming_templates.set_templates(TEMPLATES)
    restructurer.floors = {floor_id: {"floor_id": floor_id, "name": name} for floor_id, name in FLOORS.items()}
    restructurer.areas = {
        area_id: {"area_id": area_id, "name": name, "floor_id": floor_id} for area_id, (name, floor_id) in AREAS.items()
    }
    restructurer.devices = {
        "device": {
            "id": "device",
            "name": case.integration_device_name,
            "name_by_user": case.user_device_name,
            "area_id": case.area_id,
        }
    }
    restructurer.entities = {
        case.entity_id: {
            "id": "registry-1",
            "entity_id": case.entity_id,
            "device_id": "device",
            "platform": "example",
            "original_name": case.original_name,
            "name": user_name,
            **case.registry,
        }
    }
    return restructurer


def fresh_plan(restructurer: EntityRestructurer):
    request = DeviceRequest("device", options=RenameOptions(reset_entity_ids=True, reset_entity_names=True))
    [entity] = plan_device(restructurer, request, {}).entities
    return entity


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_fresh_rename(tmp_path, case: Case) -> None:
    plan = fresh_plan(build(tmp_path, case))

    assert (plan.new_id, plan.name) == (case.expected_id, case.expected_name)


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_fresh_rename_ignores_user_names_and_old_ids(tmp_path, case: Case) -> None:
    """A name the user set and a stale entity ID do not change the result."""
    restructurer = build(tmp_path, case, user_name="C - 1NP - Something else entirely")
    stale_id = f"{case.entity_id.partition('.')[0]}.stale_leftover_of_an_old_rename"
    restructurer.entities = {stale_id: {**restructurer.entities[case.entity_id], "entity_id": stale_id}}

    plan = fresh_plan(restructurer)

    assert (plan.new_id, plan.name) == (case.expected_id, case.expected_name)


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_fresh_rename_twice_changes_nothing(tmp_path, case: Case) -> None:
    restructurer = build(tmp_path, case)
    plan = fresh_plan(restructurer)
    info = restructurer.entities[case.entity_id]
    restructurer.entities = {plan.new_id: {**info, "entity_id": plan.new_id, "name": plan.name}}

    assert fresh_plan(restructurer).changed is False


@pytest.mark.parametrize(
    "name, prefixes, expected",
    [
        # Area ID spans the floor name the text would match first.
        ("C - 1NP - Obývák - Projektor", ("C - 1NP", "C - Obývák", "c_1np_obyvak", "Projektor"), ""),
        # Integration device name and user device name overlap in an old ID.
        (
            "c_1np_obyvak_apple_tv_music_assistant",
            ("c_1np_obyvak", "C - 1NP - Obyvak - Apple TV", "Apple TV - Music Assistant"),
            "",
        ),
        # Longest prefix first would cut "Strop" and leave "L".
        ("Strop L Power", ("Strop", "Strop - L"), "Power"),
        # A prefix glued to the rest of a word.
        ("ground_vypinac", ("Ground floor", "ground"), "vypinac"),
        # Nothing to remove.
        ("Power", ("Kitchen", "Lamp"), "Power"),
        # A name that only shares a word with the area keeps it.
        ("Living light", ("Living room",), "Living light"),
        # Brackets belong to the name, with or without a removed prefix.
        ("(Group) INT0000006", ("Kitchen",), "(Group) INT0000006"),
        ("Kitchen - (Group) Lamp", ("Kitchen",), "(Group) Lamp"),
    ],
)
def test_strip_entity_hierarchy(name, prefixes, expected) -> None:
    assert EntityRestructurer.strip_entity_hierarchy(name, prefixes) == expected


def test_device_name_in_brackets_is_kept(tmp_path) -> None:
    """A device named "(Group) INT0000006" keeps its opening bracket."""
    case = Case("light.group", "Light", "living_room", "(Group) INT0000006", None, "", None)
    restructurer = build(tmp_path, case)

    assert restructurer.device_base_name("device") == "(Group) INT0000006"
    assert fresh_plan(restructurer).new_id == "light.living_room_group_int0000006_light"
