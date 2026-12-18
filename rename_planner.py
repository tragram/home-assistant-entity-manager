"""Plan entity and device renames: the one place that decides new IDs and names.

The hierarchy view, every preview and every rename job call this module, so
what the UI shows is by construction what a job writes. Nothing here talks to
Home Assistant; callers pass a registry snapshot (``EntityRestructurer``) and
the current states.

Terms:

- *suffix*: the part of a name after area and device ("Temperature"); see
  ``EntityRestructurer.entity_suffix``. A *derived* suffix comes from the old
  object ID or the entity type of an entity nobody named: it keeps the ID
  distinct but is never written as a name.
- *registry name*: the user's name HA stores for an entity (``name``). ``None``
  means none, so HA shows the integration's name; ``""`` is an explicit blank.
"""

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
import re
from typing import Any, Mapping, Optional

from entity_restructurer import EntityRestructurer


@dataclass(frozen=True)
class EntitySuffixes:
    """An entity's suffixes, captured before its device changes.

    Afterwards the old device name can no longer be stripped from stored
    names and friendly names reliably.
    """

    current: str
    current_derived: bool
    native: str
    native_derived: bool


@dataclass(frozen=True)
class RenameOptions:
    """What a rename should change besides the names templates produce.

    ``reset_entity_ids`` rebuilds IDs from the integration's names (learned
    translations still apply); ``reset_entity_names`` additionally removes
    every registry name. ``suffixes`` holds explicit per-entity edits, which
    always win.
    """

    reset_entity_ids: bool = False
    reset_entity_names: bool = False
    suffixes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EntityPlan:
    """The planned outcome for one entity."""

    old_id: str
    new_id: str
    name: Optional[str]  # registry name to store; None removes the user's name
    suffix: str  # the suffix the new ID and name were built from
    old_name: str  # name HA shows now
    new_name: str  # name HA shows afterwards
    changed: bool
    clears_override: bool
    conflict: bool = False  # another entity already uses ``new_id``
    # Kept on purpose although the templates differ; the template's outcome:
    deviation: bool = False
    template_id: Optional[str] = None
    template_name: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DeviceRequest:
    """One device rename as the UI requests it.

    ``base_name`` is the device name without hierarchy; ``None`` keeps the
    current one. ``reset_device_name`` removes the user's device name instead.
    """

    device_id: str
    base_name: Optional[str] = None
    reset_device_name: bool = False
    options: RenameOptions = field(default_factory=RenameOptions)


@dataclass(frozen=True)
class DevicePlan:
    """The planned outcome for a device and every entity it affects."""

    device_id: str
    current_name: str
    new_name: str
    name_by_user: Optional[str]  # value to store; only meaningful if ``device_changed``
    device_changed: bool
    entities: list[EntityPlan]
    renamed: EntityRestructurer = field(repr=False, compare=False)  # registry after the device change
    deviation: bool = False  # the name is kept on purpose although the template differs

    def as_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "current_name": self.current_name,
            "new_name": self.new_name,
            "device_changed": self.device_changed,
            "deviation": self.deviation,
            "entities": [entity.as_dict() for entity in self.entities],
        }


def suffix_mapping(mappings: Mapping[str, str], suffix: str, domain: str) -> Optional[str]:
    """Return the user's learned translation for a suffix, if any.

    The suffix matches in space, underscore and hyphen spellings; a suffix
    that already is a translation maps to itself; the domain mapping (such as
    ``update`` -> "Firmware") applies only to an empty suffix or one that
    merely repeats the domain.
    """
    if not mappings:
        return None
    if suffix:
        lower = suffix.lower().strip()
        for variant in (
            lower,
            re.sub(r"[_-]", " ", lower),
            re.sub(r"[\s-]", "_", lower),
            re.sub(r"[\s_]", "-", lower),
        ):
            if variant in mappings:
                return mappings[variant]

        def normalize(value: str) -> str:
            return " ".join((value or "").split()).casefold()

        if any(normalize(value) == normalize(suffix) for value in mappings.values()):
            return suffix.strip()
        if lower != domain.lower():
            return None
    return mappings.get(domain.lower())


def effective_registry_name(entity_info: Mapping[str, Any]) -> str:
    """Return the name HA shows for an entity, keeping an explicit ``""``."""
    user_name = entity_info.get("name")
    if user_name is not None:
        return user_name
    return entity_info.get("original_name") or ""


def registry_name_matches(entity_info: Mapping[str, Any], desired: Optional[str]) -> bool:
    """Return whether storing ``desired`` would change nothing visible.

    ``None`` removes the user's name; an override identical to the
    integration's name already looks like that. ``""`` on an entity without
    any name is already blank. Otherwise the shown name must equal ``desired``.
    """
    user_name = entity_info.get("name")
    if desired is None:
        return user_name is None or user_name == entity_info.get("original_name")
    if user_name is not None:
        return desired == user_name
    if desired == "":
        return not entity_info.get("original_name")
    return desired == (entity_info.get("original_name") or "")


def device_has_visible_name_override(device: Mapping[str, Any]) -> bool:
    """Return whether removing the user's device name changes the shown name."""
    name_by_user = device.get("name_by_user")
    return name_by_user is not None and name_by_user != (device.get("name") or device.get("model") or "")


def _references_any(value: Any, references: set[str]) -> bool:
    if isinstance(value, str):
        return value in references
    if isinstance(value, dict):
        return any(_references_any(item, references) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_references_any(item, references) for item in value)
    return False


def device_entity_scope(restructurer: EntityRestructurer, device_id: str) -> list[str]:
    """Return a device's entities plus the helpers wrapping them, in registry order.

    Helpers such as switch_as_x have no device of their own but are named
    after the entity they wrap; chains of helpers are followed too.
    """
    entity_ids = {entity_id for entity_id, info in restructurer.entities.items() if info.get("device_id") == device_id}
    references = entity_ids | {
        info["id"] for entity_id, info in restructurer.entities.items() if entity_id in entity_ids and info.get("id")
    }
    changed = True
    while changed:
        changed = False
        for entity_id, info in restructurer.entities.items():
            if entity_id in entity_ids or not _references_any(info.get("options", {}), references):
                continue
            entity_ids.add(entity_id)
            references.add(entity_id)
            if info.get("id"):
                references.add(info["id"])
            changed = True
    return [entity_id for entity_id in restructurer.entities if entity_id in entity_ids]


def _device_kwargs(restructurer: EntityRestructurer, entity_id: str, device_id: Optional[str]) -> dict[str, str]:
    """Name a helper with the device it wraps; other entities with their own."""
    if not device_id or restructurer.entities.get(entity_id, {}).get("device_id") == device_id:
        return {}
    return {"device_id": device_id}


def capture_suffixes(
    restructurer: EntityRestructurer,
    entity_ids: list[str],
    states_by_id: Mapping[str, Mapping[str, Any]],
    device_id: Optional[str] = None,
) -> dict[str, EntitySuffixes]:
    """Capture the current and native suffix of each entity."""
    captured = {}
    for entity_id in entity_ids:
        state = states_by_id.get(entity_id, {})
        kwargs = _device_kwargs(restructurer, entity_id, device_id)
        current, current_derived = restructurer.entity_suffix(entity_id, state, **kwargs)
        native, native_derived = restructurer.entity_suffix(entity_id, state, native=True, **kwargs)
        captured[entity_id] = EntitySuffixes(current, current_derived, native, native_derived)
    return captured


def plan_entities(
    restructurer: EntityRestructurer,
    entity_ids: list[str],
    states_by_id: Mapping[str, Mapping[str, Any]],
    captured: Mapping[str, EntitySuffixes],
    options: RenameOptions = RenameOptions(),
    mappings: Optional[Mapping[str, str]] = None,
    device_id: Optional[str] = None,
) -> list[EntityPlan]:
    """Plan the given entities with ``restructurer`` as the registry afterwards.

    ``captured`` must come from the registry before any device change.
    """
    plans = [
        _plan_entity(
            restructurer,
            entity_id,
            states_by_id.get(entity_id, {}),
            captured[entity_id],
            options,
            mappings or {},
            _device_kwargs(restructurer, entity_id, device_id),
        )
        for entity_id in entity_ids
    ]
    # A new ID conflicts when another planned entity gets it too, or when an
    # entity that keeps its ID already has it.
    targets = Counter(plan.new_id for plan in plans)
    moving_away = {plan.old_id for plan in plans if plan.new_id != plan.old_id}
    return [
        (
            replace(plan, conflict=True)
            if targets[plan.new_id] > 1
            or (plan.new_id != plan.old_id and plan.new_id in restructurer.entities and plan.new_id not in moving_away)
            else plan
        )
        for plan in plans
    ]


def _plan_entity(
    restructurer: EntityRestructurer,
    entity_id: str,
    state: Mapping[str, Any],
    suffixes: EntitySuffixes,
    options: RenameOptions,
    mappings: Mapping[str, str],
    device_kwargs: dict[str, str],
) -> EntityPlan:
    explicit = options.suffixes.get(entity_id)
    if explicit is not None:
        suffix, derived = explicit, False
    else:
        if options.reset_entity_ids or options.reset_entity_names:
            suffix, derived = suffixes.native, suffixes.native_derived
        else:
            suffix, derived = suffixes.current, suffixes.current_derived
        # A name reset goes back to the integration's names on purpose;
        # everything else follows the user's learned translations.
        mapped = None if options.reset_entity_names else suffix_mapping(mappings, suffix, entity_id.partition(".")[0])
        if mapped is not None:
            suffix, derived = mapped, False

    new_id, rendered = restructurer.generate_new_entity_id(entity_id, dict(state), suffix, **device_kwargs)
    if derived and suffix:
        # Only the ID keeps a derived suffix; the name is built without it.
        rendered = restructurer.generate_new_entity_id(entity_id, dict(state), "", **device_kwargs)[1]
    name = None if options.reset_entity_names and explicit is None else rendered

    info = restructurer.entities.get(entity_id, {})
    plan = EntityPlan(
        old_id=entity_id,
        new_id=new_id,
        name=name,
        suffix=suffix,
        old_name=effective_registry_name(info),
        new_name=effective_registry_name({**info, "name": name}),
        changed=new_id != entity_id or not registry_name_matches(info, name),
        clears_override=name is None and not registry_name_matches(info, None),
    )
    # A deliberate deviation keeps the entity as it is, unless its suffix is
    # edited explicitly.
    if plan.changed and explicit is None and restructurer.deviations.has_entity(info.get("id")):
        return _kept_plan(plan, info)
    return plan


def _kept_plan(plan: EntityPlan, info: Mapping[str, Any]) -> EntityPlan:
    """Turn ``plan`` into one that keeps the entity, remembering the template's outcome."""
    return replace(
        plan,
        new_id=plan.old_id,
        name=info.get("name"),
        new_name=plan.old_name,
        changed=False,
        clears_override=False,
        deviation=True,
        template_id=plan.new_id,
        template_name=plan.new_name,
    )


def current_device_name(device: Mapping[str, Any]) -> str:
    """Return the device name HA shows."""
    return device.get("name_by_user") or device.get("name") or device.get("model") or ""


def plan_device(
    restructurer: EntityRestructurer,
    request: DeviceRequest,
    states_by_id: Mapping[str, Mapping[str, Any]],
    mappings: Optional[Mapping[str, str]] = None,
) -> DevicePlan:
    """Plan a device rename and its effect on every entity it names."""
    device_id = request.device_id
    device = restructurer.devices.get(device_id)
    if device is None:
        raise KeyError(f"Unknown device {device_id}")

    current_name = current_device_name(device)
    current_base = restructurer.device_base_name(device_id)
    base_name = current_base if request.base_name is None else request.base_name
    if request.reset_device_name:
        new_name = device.get("name") or device.get("model") or ""
        name_by_user = None
        device_changed = device_has_visible_name_override(device)
    else:
        new_name = restructurer.generate_device_name(device_id, base_name)
        name_by_user = new_name
        device_changed = new_name != current_name
    # A deliberate deviation keeps the device's name unless the user edits it.
    deviation = (
        device_changed
        and not request.reset_device_name
        and base_name == current_base
        and restructurer.deviations.has_device(device_id)
    )
    if deviation:
        new_name, name_by_user, device_changed = current_name, device.get("name_by_user"), False
    renamed = restructurer.with_device_name(device_id, name_by_user) if device_changed else restructurer

    scope = device_entity_scope(restructurer, device_id)
    captured = capture_suffixes(restructurer, scope, states_by_id, device_id)
    entities = plan_entities(renamed, scope, states_by_id, captured, request.options, mappings, device_id)
    return DevicePlan(device_id, current_name, new_name, name_by_user, device_changed, entities, renamed, deviation)


def plan_name_reset(restructurer: EntityRestructurer, entity_id: str) -> EntityPlan:
    """Plan removing an entity's user name, so HA shows the integration's; the ID stays."""
    info = restructurer.entities.get(entity_id, {})
    has_user_name = info.get("name") is not None
    return EntityPlan(
        old_id=entity_id,
        new_id=entity_id,
        name=None,
        suffix="",
        old_name=effective_registry_name(info),
        new_name=effective_registry_name({**info, "name": None}),
        changed=has_user_name,
        clears_override=has_user_name,
    )
