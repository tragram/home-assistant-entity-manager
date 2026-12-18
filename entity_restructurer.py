#!/usr/bin/env python3
"""Registry snapshot and naming: entity and device names from naming templates.

Names follow the hierarchy Area > Device > Entity. An entity's own part is
its name without the area and device; one without a name of its own is the
device's main entity and goes by the device name.
"""

import copy
import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from deviations import DeviationStore
from ha_client import HomeAssistantClient
from name_slug import normalize_name
from naming_overrides import NamingOverrides
from naming_templates import INTEGRATION_DEVICE_NAME, NamingTemplates

try:
    from type_mappings import TypeMappings
except ImportError:
    TypeMappings = None

logger = logging.getLogger(__name__)


# Separators a removed prefix leaves at the start of a name ("Kitchen - Lamp").
# Brackets and other punctuation belong to the name: "(Group) INT0000006".
_LEADING_SEPARATORS = re.compile(r"^[\s_\-–—|/·:,.]+")


def _prefix_cover(steps: Callable[[int], Iterable[Tuple[int, bool]]]) -> Dict[int, bool]:
    """Return every position a chain of prefixes can reach from 0.

    ``steps(start)`` yields ``(end, flag)`` for each prefix matching at
    ``start``. Each reached position maps to whether some chain reaching it
    used a flagged prefix. Trying every chain, not just the longest prefix
    first, finds the split that strips most: "c_1np_obyvak" +
    "apple_tv_music_assistant" rather than "c_1np_obyvak_apple_tv" + a rest.
    """
    reached = {0: False}
    pending = [0]
    while pending:
        start = pending.pop()
        for end, flag in steps(start):
            flag = flag or reached[start]
            if end not in reached or (flag and not reached[end]):
                reached[end] = flag
                pending.append(end)
    return reached


class EntityRestructurer:
    """
    Restructures Home Assistant entity names based on hierarchy.

    Generates new entity IDs following the pattern:
    {domain}.{area}_{device}_{entity_type}

    And friendly names like:
    "{Area} {Device} {EntityType}"
    """

    def __init__(
        self,
        client: HomeAssistantClient,
        naming_overrides: Optional[NamingOverrides] = None,
        type_mappings: Optional[Any] = None,
        naming_templates: Optional[NamingTemplates] = None,
        language: str = "en",
        deviations: Optional[DeviationStore] = None,
    ):
        """
        Initialize the entity restructurer.

        Args:
            client: Home Assistant REST API client
            naming_overrides: Optional override storage for custom names
            type_mappings: Optional TypeMappings instance for translations
            naming_templates: Optional naming-template configuration
            language: Language code for translations (default: "en")
            deviations: Names the user keeps although the templates differ
        """
        self.client = client
        self._structure: Dict[str, Dict[str, Dict[str, Any]]] = {
            "devices": {},
            "areas": {},
            "floors": {},
            "entities": {},
        }
        self.naming_overrides = naming_overrides or NamingOverrides()
        self.naming_templates = naming_templates or NamingTemplates()
        self.deviations = deviations if deviations is not None else DeviationStore()
        self.language = language

        # Initialize type mappings for translations
        if type_mappings:
            self.type_mappings = type_mappings
        elif TypeMappings:
            self.type_mappings = TypeMappings()
        else:
            self.type_mappings = None

    def _set_structure_part(self, key: str, value: Dict[str, Dict[str, Any]]) -> None:
        """Replace one registry while preserving immutable snapshot semantics."""
        self._structure = {**self._structure, key: value}

    @property
    def devices(self) -> Dict[str, Dict[str, Any]]:
        return self._structure["devices"]

    @devices.setter
    def devices(self, value: Dict[str, Dict[str, Any]]) -> None:
        self._set_structure_part("devices", value)

    @property
    def areas(self) -> Dict[str, Dict[str, Any]]:
        return self._structure["areas"]

    @areas.setter
    def areas(self, value: Dict[str, Dict[str, Any]]) -> None:
        self._set_structure_part("areas", value)

    @property
    def floors(self) -> Dict[str, Dict[str, Any]]:
        return self._structure["floors"]

    @floors.setter
    def floors(self, value: Dict[str, Dict[str, Any]]) -> None:
        self._set_structure_part("floors", value)

    @property
    def entities(self) -> Dict[str, Dict[str, Any]]:
        return self._structure["entities"]

    @entities.setter
    def entities(self, value: Dict[str, Dict[str, Any]]) -> None:
        self._set_structure_part("entities", value)

    def with_device_name(self, device_id: str, name_by_user: Optional[str]) -> "EntityRestructurer":
        """Return a copy that sees ``device_id`` with another user-assigned name.

        Previews use it to plan a device rename exactly as the worker does after
        HA accepted the new name, without touching the shared registry snapshot.
        """
        simulated = copy.copy(self)
        device = {**self.devices.get(device_id, {}), "name_by_user": name_by_user}
        simulated.devices = {**self.devices, device_id: device}
        return simulated

    @staticmethod
    async def _list_registry(ws_client: Any, registry: str) -> List[Dict[str, Any]]:
        """Return all entries from a Home Assistant registry."""
        message_id = await ws_client._send_message({"type": f"config/{registry}_registry/list"})
        response = await ws_client._receive_message()
        while response.get("id") != message_id:
            response = await ws_client._receive_message()
        if not response.get("success"):
            raise RuntimeError(f"Failed to load {registry} registry: {response}")
        return response.get("result", [])

    @staticmethod
    def _index_registry(
        entries: List[Dict[str, Any]],
        primary_key: str,
        fallback_key: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Index registry entries and normalize a renamed identifier field."""
        indexed = {}
        for entry in entries:
            entry_id = entry.get(primary_key) or (entry.get(fallback_key) if fallback_key else None)
            if not entry_id:
                logger.warning("Ignoring registry entry without %s: %s", primary_key, entry)
                continue
            normalized = dict(entry)
            normalized.setdefault(primary_key, entry_id)
            indexed[entry_id] = normalized
        return indexed

    async def load_structure(self, ws_client: Optional[Any] = None) -> None:
        """
        Load the complete structure from Home Assistant via WebSocket.

        Populates:
        - self.floors: Dict of floor_id -> floor data
        - self.areas: Dict of area_id -> area data
        - self.devices: Dict of device_id -> device data
        - self.entities: Dict of entity_id -> entity data
        """
        # If no WebSocket client was provided, use REST API fallback
        if not ws_client:
            logger.warning("No WebSocket client available, using limited mode")
            self._structure = {"areas": {}, "floors": {}, "devices": {}, "entities": {}}
            return

        registry_specs = (
            ("floors", "floor", "floor_id", "id", logging.WARNING),
            ("areas", "area", "area_id", "id", logging.ERROR),
            ("devices", "device", "id", None, logging.ERROR),
            ("entities", "entity", "entity_id", None, logging.ERROR),
        )
        loaded: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for attribute, registry, key, fallback_key, error_level in registry_specs:
            try:
                entries = await self._list_registry(ws_client, registry)
                indexed = self._index_registry(entries, key, fallback_key)
                loaded[attribute] = indexed
                logger.info("Loaded %d %s registry entries", len(indexed), registry)
            except Exception as error:
                # Floors do not exist on older Home Assistant versions.
                logger.log(error_level, "Failed to load %s registry: %s", registry, error)
                loaded[attribute] = {}

        # Publish one complete generation so readers cannot observe registries
        # from different refreshes.
        self._structure = loaded

        maintained_count = sum(1 for entity in self.entities.values() if "maintained" in entity.get("labels", []))
        if maintained_count:
            logger.info("Found %d entities with maintained label", maintained_count)

    def build_naming_context(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        device_id: Optional[str] = None,
        native: bool = False,
    ) -> Dict[str, str]:
        """Build the complete template context for an entity.

        ``entity`` is the entity's suffix as ``entity_suffix`` returns it.
        """
        context = self._hierarchy_context(entity_id, state_info, device_id)
        context["entity"] = self._entity_suffix(entity_id, context, native)
        return context

    def entity_suffix(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        device_id: Optional[str] = None,
        native: bool = False,
    ) -> str:
        """Return an entity's own name: the part of its name after area and device.

        With ``native`` it is the integration's name (``original_name``), the
        name the entity would get if its device were added now. Otherwise the
        user's name stored in HA wins, then a legacy override. Either way the
        area, floor and device names it starts with are removed, as Home
        Assistant puts the device name in front of every entity name itself.
        An empty suffix is the device's main entity, which goes by the device
        name alone: every entity without a name of its own.
        """
        context = self._hierarchy_context(entity_id, state_info, device_id)
        return self._entity_suffix(entity_id, context, native)

    def _hierarchy_context(
        self, entity_id: str, state_info: Dict[str, Any], device_id: Optional[str] = None
    ) -> Dict[str, str]:
        """Return the template context of an entity, without its suffix."""
        domain, _, object_id = entity_id.partition(".")
        entity_reg = self.entities.get(entity_id, {})
        device_id = device_id or entity_reg.get("device_id") or ""
        device = self.devices.get(device_id, {}) if device_id else {}

        area_id = entity_reg.get("area_id") or device.get("area_id") or ""
        area = self.areas.get(area_id, {}) if area_id else {}
        floor_id = area.get("floor_id") or ""
        floor = self.floors.get(floor_id, {}) if floor_id else {}

        device_class = (
            state_info.get("attributes", {}).get("device_class")
            or entity_reg.get("device_class")
            or entity_reg.get("original_device_class")
            or ""
        )
        integration = entity_reg.get("platform") or ""
        if not integration and self.type_mappings:
            integration = self.type_mappings.detect_integration(entity_id) or ""

        raw_device_name = device.get("name_by_user") or device.get("name") or device.get("model", "")
        context = {
            "floor": floor.get("name", ""),
            "floor_id": floor_id,
            "area": area.get("name", ""),
            "area_id": area_id,
            "device": "",
            "device_id": device_id,
            "entity": "",
            "entity_id": object_id,
            "domain": domain,
            "device_class": device_class,
            "manufacturer": device.get("manufacturer", ""),
            "model": device.get("model", ""),
            "integration": integration,
        }
        context["device"] = self._base_device_name(raw_device_name, context)
        return {key: str(value or "") for key, value in context.items()}

    def _base_device_name(self, name: str, context: Dict[str, str]) -> str:
        """Remove hierarchy previously added by a known device template."""
        extracted = self.naming_templates.extract_field("device_name", name, "device", context)
        name = extracted or name
        # Floor and area in any spelling ("C - 1PP - Kardio - Vypínač" in area
        # c_1pp_kardio), or the entity-ID template repeats them. A device
        # named only after its area keeps its name.
        hierarchy = (context["floor"], context["area"], context["floor_id"], context["area_id"])
        return self.strip_entity_hierarchy(name, hierarchy) or name

    def _entity_suffix(self, entity_id: str, context: Dict[str, str], native: bool) -> str:
        """Return ``entity_suffix`` for a prepared hierarchy context."""
        registry = self.entities.get(entity_id, {})
        name = None
        if not native:
            name = registry.get("name")
            if name is None:
                registry_id = registry.get("id")
                override = self.naming_overrides.get_entity_override(registry_id) if registry_id else None
                name = (override or {}).get("name") or None
        if name is None:
            name = registry.get("original_name") or ""
        device = self.devices.get(context["device_id"], {}) if context["device_id"] else {}
        # Every spelling of the hierarchy a name may start with: the user's and
        # the integration's device name (integrations such as ESPHome repeat
        # it: "C - 1PP - Relax - Hudba LED"), and the area and floor IDs, which
        # keep the slug of the name they were created with.
        hierarchy = (
            device.get("name_by_user") or "",
            device.get("name") or "",
            context["device"],
            context["floor"],
            context["area"],
            context["area_id"],
            context["floor_id"],
        )
        return self.strip_entity_hierarchy(name, hierarchy)

    @staticmethod
    def strip_entity_hierarchy(name: str, prefixes: Tuple[str, ...]) -> str:
        """Remove the area, floor and device names that ``name`` starts with.

        Names and prefixes are compared as slug tokens, so every spelling
        matches: "C - 1NP - Obývák", "c_1np_obyvak", "Strop L" for "Strop -
        L", even a prefix glued to the rest ("ground_vypinac"). Of all chains
        of prefixes, the one that removes most wins: area ID "c_1np_obyvak"
        covers more of "C - 1NP - Obývák - Projektor" than floor "C - 1NP".
        A name that is all hierarchy leaves "", the device's main entity.
        """
        name = _LEADING_SEPARATORS.sub("", name.strip())
        words = name.split()
        tokens = [
            (index, token) for index, word in enumerate(words) for token in normalize_name(word).split("_") if token
        ]
        slugs = tuple(token for _, token in tokens)
        slugged = (normalize_name(prefix) for prefix in prefixes if prefix)
        candidates = {tuple(slug.split("_")) for slug in slugged if slug}
        position = max(
            _prefix_cover(
                lambda start: (
                    (start + len(candidate), False)
                    for candidate in candidates
                    if slugs[start : start + len(candidate)] == candidate
                )
            )
        )
        if position == 0:
            return name
        if position == len(tokens):
            return ""
        word_index = tokens[position][0]
        if tokens[position - 1][0] != word_index:
            rest = " ".join(words[word_index:])
        else:
            # The cut is inside a glued word: keep the rest of that word's tokens.
            glued = [token for index, token in tokens[position:] if index == word_index]
            rest = " ".join([*glued, *words[word_index + 1 :]])
        return _LEADING_SEPARATORS.sub("", rest)  # separators such as "-" left by a prefix

    def generate_device_name(self, device_id: str, base_name: Optional[str] = None) -> str:
        """Generate a configured device name using its first entity for context.

        ``base_name`` replaces the device part (the name without hierarchy).
        """
        context = self._device_naming_context(device_id)
        if base_name is not None:
            context["device"] = base_name
        return self.naming_templates.render("device_name", context)

    def device_base_name(self, device_id: str) -> str:
        """Return the device's name without the hierarchy its template added."""
        return self._device_naming_context(device_id)["device"]

    def generate_integration_device_name(self, device_id: str, ha_name: Optional[str] = None) -> str:
        """Return the name an integration that keeps its own names should use.

        Zigbee2MQTT stores device names itself. With the optional integration
        template (e.g. ``{area} {device}``) they can keep a hierarchy that HA's
        own names drop; without it they simply mirror the HA name. ``ha_name``
        defaults to the device's current HA name.
        """
        device = self.devices.get(device_id, {})
        if ha_name is None:
            ha_name = device.get("name_by_user") or device.get("name") or device.get("model") or ""
        if not self.naming_templates.has_template(INTEGRATION_DEVICE_NAME):
            return ha_name
        context = self._device_naming_context(device_id)
        context["device"] = self._base_device_name(ha_name, context)
        return self.naming_templates.render(INTEGRATION_DEVICE_NAME, context) or ha_name

    def _device_naming_context(self, device_id: str) -> Dict[str, str]:
        """Return the naming context of a device: its own area, no entity."""
        context = self._hierarchy_context("", {}, device_id)
        platform = next(
            (entity.get("platform") for entity in self.entities.values() if entity.get("device_id") == device_id),
            None,
        )
        context["integration"] = platform or ""
        return context

    def generate_new_entity_id(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        entity_name: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Return the entity ID and entity name the templates give an entity.

        ``entity_name`` is the suffix to use; by default the entity's own.
        """
        domain, _, object_id = entity_id.partition(".")
        context = self._hierarchy_context(entity_id, state_info, device_id)
        if entity_name is None:
            entity_name = self._entity_suffix(entity_id, context, native=False)
        context["entity"] = entity_name
        new_object_id = self.naming_templates.render("entity_id", context, normalize=True) or object_id
        return f"{domain}.{new_object_id}", self.naming_templates.render("entity_name", context)
