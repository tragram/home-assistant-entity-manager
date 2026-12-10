"""Randomized checks of the ID algorithm against messy, previously broken names.

Every case builds one device with leftovers of earlier renames (old area names
in area IDs, hierarchy repeated in other spellings, broken user names and
object IDs), renames it like the job does and checks three properties:

* the entity part of every new ID is exactly what the entity's kind implies;
* no hierarchy piece appears twice in an ID;
* repeating the same request changes nothing.
"""

import random

import pytest
from test_rename_idempotency import DEVICE, build, entity, run

from name_slug import normalize_name

ID_TEMPLATES = [
    "{area} {device} {entity}",
    "{area_id} {device} {entity}",
    "{floor} {area} {device} {entity}",
    "{device} {entity}",
]
AREAS = [
    ("c_1pp_kardio", "Kardio", "C - 1PP - Kardio"),
    ("living_room", "Living room", "Living room"),
    ("obyvak", "Obývák", "Obývák"),
]
FLOORS = [None, ("c_1pp", "C - 1PP"), ("ground", "Ground floor")]
BASES = ["Strop - L", "Vypínač", "Lamp", "Ceiling light 2"]
INTEGRATION_NAMES = ["shelly1-ABC", "Controller", "C 1PP Kardio"]


def spell(rng, text):
    """Spell ``text`` like earlier renames did: dashes dropped, case changed, slugged."""
    return rng.choice([text, text.replace(" - ", " "), text.title(), text.lower(), normalize_name(text)])


def junk(rng, pieces, k):
    """A sequence of hierarchy pieces in random spellings, as broken names contain."""
    return " ".join(spell(rng, rng.choice(pieces)) for _ in range(k))


def make_case(seed, tmp_path):
    rng = random.Random(seed)
    area_id, area_name, old_area_name = rng.choice(AREAS)
    floor = rng.choice(FLOORS)
    base = rng.choice(BASES)
    integration = rng.choice(INTEGRATION_NAMES)
    template = rng.choice(ID_TEMPLATES)

    r = build(tmp_path, "home_assistant")
    r.naming_templates.set_templates(
        {
            "device_name": rng.choice(["{device}", "{area} {device}", "{floor} {area} {device}"]),
            "entity_name": rng.choice(["{entity}", "{area} {device} {entity}"]),
            "entity_id": template,
        }
    )
    r.floors = {floor[0]: {"floor_id": floor[0], "name": floor[1]}} if floor else {}
    r.areas = {area_id: {"area_id": area_id, "name": area_name, **({"floor_id": floor[0]} if floor else {})}}
    hierarchy = [area_name, old_area_name, area_id] + ([floor[1], floor[0]] if floor else [])
    # A device name that may still carry hierarchy from earlier templates.
    device_name = " - ".join([*rng.sample(hierarchy, rng.randint(0, 2)), base]) if rng.random() < 0.5 else base
    r.devices = {DEVICE: {"id": DEVICE, "name": integration, "name_by_user": device_name, "area_id": area_id}}

    pieces = hierarchy + [base, device_name, integration]
    old = lambda suffix="": normalize_name(" ".join([junk(rng, pieces, rng.randint(0, 3)), suffix]))  # noqa: E731
    entities, expected = [], {}

    def add(domain, suffix_expected, **registry):
        object_id = old(registry.pop("_suffix", "")) or f"x{len(entities)}"
        entity_id = f"{domain}.{object_id}"
        if any(e["entity_id"] == entity_id for e in entities):
            return
        entities.append(entity(entity_id, registry.pop("original_name", None), **registry))
        expected[entities[-1]["id"]] = suffix_expected

    add("sensor", "Power", original_name="Power", has_entity_name=True, _suffix="power")
    add("switch", "", original_name=None, has_entity_name=True)
    add("sensor", "Energy", original_name=f"{integration} Energy", has_entity_name=False, _suffix="energy")
    add(
        "update",
        "",
        original_name=rng.choice([None, ""]),
        has_entity_name=rng.random() < 0.5,
        name=junk(rng, pieces, rng.randint(1, 3)),
    )
    add("light", "", original_name=None, has_entity_name=False)
    r.entities = {e["entity_id"]: e for e in entities}
    clean_base = base
    return r, expected, clean_base, hierarchy + [integration], template


ITEMS = [
    {"reset_entity_ids": True, "reset_entity_names": True},
    {"reset_entity_ids": True},
    {"reset_entity_names": True},
    {},
]


@pytest.mark.parametrize("seed", range(400))
def test_random_broken_names_converge(tmp_path, seed) -> None:
    r, expected, base, hierarchy, template = make_case(seed, tmp_path)
    item = {"base_name": base, **ITEMS[seed % len(ITEMS)]}
    resets = item.get("reset_entity_ids") or item.get("reset_entity_names")

    run(r, item)

    device_context = r._device_naming_context(DEVICE)
    for entity_id, info in r.entities.items():
        context = r.build_naming_context(entity_id, info)
        prefix = normalize_name(r.naming_templates.render("entity_id", {**context, "device": base, "entity": ""}))
        object_id = entity_id.partition(".")[2]
        assert object_id == prefix or object_id.startswith(prefix + "_"), (entity_id, prefix)
        suffix = object_id[len(prefix) + 1 :]
        if resets or info.get("name") is None:
            # Without a reset a user's own name is kept, so only check the rest.
            assert suffix == normalize_name(expected[info["id"]]), (entity_id, info)
        for piece in hierarchy + [base]:
            slug = normalize_name(piece)
            assert not (slug and (suffix == slug or suffix.startswith(slug + "_"))), (entity_id, piece)
    assert device_context["device"] == base
    assert run(r, item) == []
