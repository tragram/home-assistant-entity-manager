#!/usr/bin/env python3
"""Registry snapshot and naming: entity and device names from naming templates.

Names follow the hierarchy Area > Device > Entity. TypeMappings supplies
translated entity types for entities that have no name of their own.
"""

import copy
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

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


# Domains whose entity can be the device itself (its main entity), as opposed
# to a feature of it such as a firmware update, a button or a sensor reading.
MAIN_ENTITY_DOMAINS = frozenset(
    {
        "alarm_control_panel",
        "camera",
        "climate",
        "cover",
        "fan",
        "humidifier",
        "lawn_mower",
        "light",
        "lock",
        "media_player",
        "siren",
        "switch",
        "vacuum",
        "valve",
        "water_heater",
    }
)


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

        # Built-in entity type mappings used when TypeMappings is unavailable.
        self.entity_types = {
            "light": "light",
            "switch": "switch",
            "sensor": {
                "temperature": "temperature",
                "humidity": "humidity",
                "power": "power",
                "energy": "energy",
                "battery": "battery",
                "illuminance": "illuminance",
                "motion": "motion",
                "co2": "co2",
                "pressure": "pressure",
                "voltage": "voltage",
                "current": "current",
            },
            "binary_sensor": {
                "motion": "motion",
                "door": "door",
                "window": "window",
                "smoke": "smoke",
                "moisture": "moisture",
                "connectivity": "connectivity",
            },
            "climate": "climate",
            "cover": "cover",
            "media_player": "media_player",
        }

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

    def get_entity_type(
        self,
        entity_id: str,
        device_class: Optional[str] = None,
        language: Optional[str] = None,
    ) -> str:
        """
        Determine entity type based on domain and device class.

        Uses TypeMappings for translations if available, otherwise falls back
        to the built-in entity type mappings.

        Args:
            entity_id: The entity ID
            device_class: Optional device class for sensors
            language: Optional language code for translation

        Returns:
            Translated entity type name
        """
        domain = entity_id.split(".")[0]
        lang = language or self.language

        # If type_mappings is available, use it for translation
        if self.type_mappings:
            # Detect integration for more specific translations
            integration = self.type_mappings.detect_integration(entity_id)

            # Use device_class if available, otherwise domain
            type_key = device_class if device_class else domain

            return self.type_mappings.get_translation(
                type_key=type_key,
                language=lang,
                integration=integration,
                domain=domain,
            )

        # Fall back to built-in mappings.
        if domain in ["light", "switch", "climate", "cover", "media_player"]:
            return self.entity_types.get(domain, domain)

        if domain in ["sensor", "binary_sensor"] and device_class:
            type_map = self.entity_types.get(domain, {})
            if isinstance(type_map, dict):
                return type_map.get(device_class, device_class)

        # Fallback: Try to guess from entity name
        entity_name = entity_id.split(".")[-1].lower()
        for key, value in self.entity_types.get(domain, {}).items():
            if key in entity_name:
                return value

        return "sensor"  # Default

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
        context["entity"] = self._entity_suffix(entity_id, state_info, context, native)[0]
        return context

    def entity_suffix(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        device_id: Optional[str] = None,
        native: bool = False,
    ) -> Tuple[str, bool]:
        """Return an entity's name without area and device, and whether it is derived.

        This is the part of a name that templates put after the hierarchy: the
        user's name stored in HA (ignored with ``native``), otherwise the
        integration's name. An entity nobody named gets a suffix derived from
        its object ID or entity type instead; ``derived`` is then True, as such
        a suffix only keeps the ID distinct and is no name to write.
        """
        context = self._hierarchy_context(entity_id, state_info, device_id)
        return self._entity_suffix(entity_id, state_info, context, native)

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

    @staticmethod
    def strip_entity_hierarchy(name: str, prefixes: Tuple[str, ...]) -> str:
        """Strip area/device components accidentally stored as an entity suffix.

        Older integrations and previous Entity Manager versions can leave a
        main entity with its complete computed display name (for example,
        ``Area Device``) in the registry ``name`` field.  Remove every known
        leading hierarchy component so the main entity becomes the intentional
        empty suffix used by Home Assistant's entity-name model.
        """
        result = name.strip()
        # Longest first, restarting after each match: "Ground floor" must win
        # over a floor ID "ground" that would leave "floor" behind.
        known_prefixes = tuple(
            sorted({prefix.strip() for prefix in prefixes if prefix and prefix.strip()}, key=len, reverse=True)
        )
        changed = True
        while result and changed:
            changed = False
            for prefix in known_prefixes:
                if result.casefold() == prefix.casefold():
                    return ""
                if result.casefold().startswith(prefix.casefold() + " "):
                    result = result[len(prefix) :].strip()
                    changed = True
                    break
        # Names broken by earlier renames repeat hierarchy in other spellings
        # ("Strop L c_1pp_kardio Strop L" for device "Strop - L" in area
        # c_1pp_kardio), even glued into one word ("ground_vypinac"). Match
        # the leading slug tokens against each prefix's tokens.
        result = re.sub(r"^[\W_]+", "", result)  # separators such as "-" left by a prefix
        words = result.split()
        tokens = [
            (index, token) for index, word in enumerate(words) for token in normalize_name(word).split("_") if token
        ]
        prefix_tokens = sorted(
            {tuple(slug.split("_")) for slug in (normalize_name(prefix) for prefix in known_prefixes) if slug},
            key=len,
            reverse=True,
        )
        position = 0
        changed = True
        while position < len(tokens) and changed:
            changed = False
            for candidate in prefix_tokens:
                if tuple(token for _, token in tokens[position : position + len(candidate)]) == candidate:
                    position += len(candidate)
                    changed = True
                    break
        if position == 0:
            return result
        if position == len(tokens):
            return ""
        word_index = tokens[position][0]
        if tokens[position - 1][0] != word_index:
            return " ".join(words[word_index:])
        # The cut is inside a glued word: keep the rest of that word's tokens.
        rest = [token for index, token in tokens[position:] if index == word_index]
        return " ".join([*rest, *words[word_index + 1 :]])

    def _nameless_siblings(self, device_id: str, domain: str) -> int:
        """Count a device's entities of one domain that have no name at all.

        Several of them (relay channels of an integration without entity
        names) need distinct ID suffixes; a single one is the main entity.
        """
        return self._domain_counts(device_id, domain)[1]

    def _domain_counts(self, device_id: str, domain: str) -> Tuple[int, int]:
        """Return how many of a device's entities are in a domain, and how many of those are nameless."""
        if not device_id:
            return 0, 0
        entities = self._structure["entities"]
        cache = getattr(self, "_domain_count_cache", None)
        if cache is None or cache[0] is not entities:
            counts: Dict[Tuple[str, str], List[int]] = {}
            for entity_id, entity in entities.items():
                if not entity.get("device_id"):
                    continue
                count = counts.setdefault((entity["device_id"], entity_id.partition(".")[0]), [0, 0])
                count[0] += 1
                if not entity.get("original_name") and not entity.get("name"):
                    count[1] += 1
            cache = (entities, counts)
            self._domain_count_cache = cache
        total, nameless = cache[1].get((device_id, domain), (0, 0))
        return total, nameless

    def _is_bare_domain_name(self, suffix: str, entity_id: str, context: Dict[str, str]) -> bool:
        """Tell whether a suffix only names the domain of a device's sole entity in it.

        Names such as ``Strop L light`` (older Zigbee2MQTT discovery, or a
        full name stored by an earlier rename) leave ``light`` once the device
        is stripped: on the device's only light that is its main entity, which
        has no name of its own. Several entities of the domain keep it, as it
        may tell channels apart. Only domains that are what a device *is* can
        hold its main entity: an ``Update`` (firmware) or ``Button`` entity
        names a feature of the device, and so does any config or diagnostic
        entity.
        """
        domain = context["domain"]
        if not suffix or not context["device_id"] or domain not in MAIN_ENTITY_DOMAINS:
            return False
        if self.entities.get(entity_id, {}).get("entity_category"):
            return False
        names = {domain, domain.replace("_", " ")}
        if self.type_mappings:
            names.add(
                self.type_mappings.get_translation(
                    type_key=domain,
                    language=self.language,
                    integration=self.type_mappings.detect_integration(entity_id),
                    domain=domain,
                )
            )
        if suffix.replace("_", " ").strip().casefold() not in {name.casefold() for name in names if name}:
            return False
        return self._domain_counts(context["device_id"], domain)[0] == 1

    def _entity_suffix(
        self, entity_id: str, state: Dict[str, Any], context: Dict[str, str], native: bool
    ) -> Tuple[str, bool]:
        """Return ``entity_suffix`` for a prepared hierarchy context."""
        registry = self.entities.get(entity_id, {})
        device = self.devices.get(context["device_id"], {}) if context["device_id"] else {}
        raw_device_name = device.get("name_by_user") or device.get("name") or device.get("model", "")
        # Every spelling of the hierarchy a stored name may start with: the
        # integration's own device name too, as integrations without HA's
        # entity-name model prefix it ("Controller Power"), and the area and
        # floor IDs, which keep the slug of the name they were created with.
        hierarchy = (
            raw_device_name,
            context["floor"],
            context["area"],
            context["device"],
            device.get("name") or "",
            context["area_id"],
            context["floor_id"],
        )
        native_name = registry.get("original_name")
        user_name = None
        if not native:
            user_name = registry.get("name")
            if user_name is None:
                registry_id = registry.get("id")
                override = self.naming_overrides.get_entity_override(registry_id) if registry_id else None
                user_name = (override or {}).get("name") or None

        if user_name == "" and registry.get("name") == "":
            # An empty registry name is HA's explicit "main entity of the
            # device": it has no suffix, not even one derived from its type.
            return "", False
        if user_name is not None:
            stripped = self.strip_entity_hierarchy(user_name, hierarchy)
            # A user name that is all hierarchy ("Area Device"), or the device
            # name plus the domain ("Strop L light"), names the main entity.
            if self._is_bare_domain_name(stripped, entity_id, context):
                return "", False
            # All hierarchy on an entity without a native name leaves it nameless.
            if stripped or native_name:
                return stripped, False
        elif native_name:
            # Some integrations repeat the device (or an old area) name as the
            # native name of the main entity: that is an empty suffix.
            stripped = self.strip_entity_hierarchy(native_name, hierarchy)
            if self._is_bare_domain_name(stripped, entity_id, context):
                return "", False
            return stripped, False
        elif registry.get("name") is None:
            # The friendly name shows a user's name while one is stored, so it
            # only tells the entity's own name when there is none.
            friendly_name = state.get("attributes", {}).get("friendly_name") or ""
            friendly_name = self.strip_entity_hierarchy(friendly_name, hierarchy)
            if self._is_bare_domain_name(friendly_name, entity_id, context):
                return "", False
            if friendly_name:
                return friendly_name, False
        return self._derived_suffix(entity_id, registry, context, hierarchy, device), True

    def _derived_suffix(
        self,
        entity_id: str,
        registry: Dict[str, Any],
        context: Dict[str, str],
        hierarchy: Tuple[str, ...],
        device: Dict[str, Any],
    ) -> str:
        """Return the suffix of an entity that has no name at all.

        A device's entity keeps the rest of its object ID only when that ID
        starts with the device name, or when it shares device and domain with
        other nameless entities (relay channels): otherwise the rest may just be
        an outdated device or area name. A single nameless entity is the
        device's main entity, named like the device itself.
        """
        domain = context["domain"]
        if device:
            if registry.get("has_entity_name"):
                return ""
            device_slugs = {normalize_name(name) for name in (hierarchy[0], hierarchy[3], hierarchy[4])} - {""}
            # Longest first, so "strop_l" is not cut as "strop" leaving "l".
            slug_prefixes = sorted({normalize_name(name) for name in hierarchy if name} - {""}, key=len, reverse=True)
            object_id = context["entity_id"]
            follows_device = False
            changed = True
            while object_id and changed:
                changed = False
                for prefix in slug_prefixes:
                    if object_id == prefix or object_id.startswith(prefix + "_"):
                        object_id = object_id[len(prefix) + 1 :]
                        follows_device = follows_device or prefix in device_slugs
                        changed = True
                        break
            if object_id and (follows_device or self._nameless_siblings(context["device_id"], domain) > 1):
                return object_id.replace("_", " ").title()
            if not (context["device_class"] and domain in ("sensor", "binary_sensor")):
                return ""
        elif registry.get("has_entity_name") and not registry.get("original_name"):
            return ""
        return self.get_entity_type(entity_id, context["device_class"]).replace("_", " ").title()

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
            entity_name = self._entity_suffix(entity_id, state_info, context, native=False)[0]
        context["entity"] = entity_name
        new_object_id = self.naming_templates.render("entity_id", context, normalize=True) or object_id
        return f"{domain}.{new_object_id}", self.naming_templates.render("entity_name", context)
