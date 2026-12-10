#!/usr/bin/env python3
"""
Home Assistant Entity Restructurer

Creates completely new entity IDs based on the actual structure:
- Area
- Device
- Entity (what it is)

Integrates with:
- HierarchyManager: For cascade updates when renaming areas/devices
- TypeMappings: For multilingual entity type translations
"""

import copy
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from ha_client import HomeAssistantClient
from hierarchy_manager import normalize_name
from naming_overrides import NamingOverrides
from naming_templates import INTEGRATION_DEVICE_NAME, NamingTemplates

# Import new modules - optional for backward compatibility
try:
    from hierarchy_manager import HierarchyManager
except ImportError:
    HierarchyManager = None

try:
    from type_mappings import TypeMappings
except ImportError:
    TypeMappings = None

logger = logging.getLogger(__name__)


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
    ):
        """
        Initialize the entity restructurer.

        Args:
            client: Home Assistant REST API client
            naming_overrides: Optional override storage for custom names
            type_mappings: Optional TypeMappings instance for translations
            naming_templates: Optional naming-template configuration
            language: Language code for translations (default: "en")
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
        self.language = language

        # Initialize type mappings for translations
        if type_mappings:
            self.type_mappings = type_mappings
        elif TypeMappings:
            self.type_mappings = TypeMappings()
        else:
            self.type_mappings = None

        # Initialize hierarchy manager for cascade updates
        if HierarchyManager:
            self.hierarchy_manager = HierarchyManager(self.naming_overrides)
        else:
            self.hierarchy_manager = None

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
        - self.hierarchy_manager: If available, also populated for cascade updates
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

        # Populate hierarchy manager for cascade updates
        if self.hierarchy_manager:
            self._populate_hierarchy_manager()

    def _populate_hierarchy_manager(self) -> None:
        """Populate the hierarchy manager with loaded data."""
        if not self.hierarchy_manager:
            return

        try:
            self.hierarchy_manager.load_from_ha(
                areas=self.areas,
                devices=self.devices,
                entities=self.entities,
            )
            logger.info("Hierarchy manager populated")
        except Exception as e:
            logger.error(f"Error populating hierarchy manager: {e}")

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
        source: Optional[List[str]] = None,
    ) -> Dict[str, str]:
        """Build the complete template context for an entity.

        ``source``, if given, receives ``"name"`` when the entity suffix comes
        from a real name, or ``"fallback"`` when it was derived from the object
        ID or entity type of an entity nobody named.
        """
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
        registry_id = entity_reg.get("id", "")
        entity_override = self.naming_overrides.get_entity_override(registry_id) if registry_id else None

        integration = entity_reg.get("platform") or ""
        if not integration and self.type_mappings:
            integration = self.type_mappings.detect_integration(entity_id) or ""

        raw_device_name = device.get("name_by_user") or device.get("name") or device.get("model", "")
        partial_context = {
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
        device_name = self._base_device_name(raw_device_name, partial_context)
        partial_context["device"] = device_name
        partial_context["entity"] = self._base_entity_name(
            entity_id,
            entity_reg,
            state_info,
            entity_override,
            device_class,
            # The integration's own device name too: integrations without HA's
            # entity-name model prefix their names with it ("Controller Power").
            (
                raw_device_name,
                partial_context["floor"],
                partial_context["area"],
                device_name,
                device.get("name") or "",
            ),
            # Registry IDs keep the slug of the name an area or floor was
            # created with, which old entity IDs often still contain.
            (area_id, floor_id),
            needs_distinct_suffix=self._nameless_siblings(device_id, domain) > 1,
            device_names=(raw_device_name, device_name, device.get("name") or "") if device else (),
            source=source,
        )
        return {key: str(value or "") for key, value in partial_context.items()}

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
        if not device_id:
            return 0
        entities = self._structure["entities"]
        cache = getattr(self, "_nameless_cache", None)
        if cache is None or cache[0] is not entities:
            counts: Dict[Tuple[str, str], int] = {}
            for entity_id, entity in entities.items():
                if entity.get("device_id") and not entity.get("original_name") and not entity.get("name"):
                    key = (entity["device_id"], entity_id.partition(".")[0])
                    counts[key] = counts.get(key, 0) + 1
            cache = (entities, counts)
            self._nameless_cache = cache
        return cache[1].get((device_id, domain), 0)

    def _base_entity_name(
        self,
        entity_id: str,
        registry: Dict[str, Any],
        state: Dict[str, Any],
        override: Optional[Dict[str, Any]],
        device_class: str,
        prefixes: Tuple[str, ...],
        id_prefixes: Tuple[str, ...] = (),
        needs_distinct_suffix: bool = False,
        device_names: Tuple[str, ...] = (),
        source: Optional[List[str]] = None,
    ) -> str:
        """Return the entity-specific name supplied by Home Assistant.

        ``prefixes`` are hierarchy names (device, area) that may lead a name;
        ``id_prefixes`` are registry IDs that only match in slug form.
        ``device_names`` are the device's current names (empty without a
        device). A nameless entity keeps the rest of its object ID as suffix
        only when that ID starts with one of them, or when it shares device
        and domain with other nameless entities (``needs_distinct_suffix``):
        otherwise the rest may just be an outdated device or area name.
        """
        slug_prefixes = tuple(
            dict.fromkeys(normalize_name(prefix) for prefix in prefixes + id_prefixes if prefix and prefix.strip())
        )
        # Longest first, so "strop_l" is not cut as "strop" leaving "l".
        slug_prefixes = tuple(sorted((prefix for prefix in slug_prefixes if prefix), key=len, reverse=True))
        candidates = (
            override.get("name") if override else None,
            registry.get("original_name"),
            registry.get("name"),
            state.get("original_name"),
            state.get("name"),
        )
        if source is not None:
            source[:] = ["name"]
        name = next((candidate for candidate in candidates if candidate), None)
        native_named = any((candidates[1], candidates[3], candidates[4]))
        if name is not None:
            # Some integrations expose the device name again as the native
            # name of their main entity. Treat it as an empty entity suffix;
            # otherwise a reset repeatedly produces "Device Device" IDs and
            # immediately proposes the same rename again after reloading.
            # Area/floor IDs too: a name that is just an old area or device
            # name in another spelling ("C - 1PP - Kardio" for c_1pp_kardio).
            stripped = self.strip_entity_hierarchy(name, prefixes + id_prefixes)
            if stripped or native_named:
                return stripped
            # Only a user name that is all hierarchy ("Area Device", written
            # for an entity without a native name): the entity is still
            # nameless, so its ID suffix comes from the fallback below.
        else:
            name = state.get("attributes", {}).get("friendly_name")
            if name is not None:
                name = self.strip_entity_hierarchy(name, prefixes + id_prefixes)
                if name:
                    return name

        if source is not None:
            source[:] = ["fallback"]

        if device_names:
            if registry.get("has_entity_name"):
                # The device's main entity: HA names it after the device.
                return ""
            device_slugs = {normalize_name(name) for name in device_names} - {""}
            object_id = entity_id.partition(".")[2]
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
            if object_id and (follows_device or needs_distinct_suffix):
                # Integrations without native entity names may expose only
                # the device name. Keep their existing object-ID suffix.
                return object_id.replace("_", " ").title()
            if not (device_class and entity_id.partition(".")[0] in ("sensor", "binary_sensor")):
                return ""

        # A device-scoped entity using HA's entity-name model with no native
        # name is the device's main entity. Its empty suffix is intentional.
        if registry.get("has_entity_name") and not registry.get("original_name"):
            return ""

        entity_type = self.get_entity_type(entity_id, device_class)
        return entity_type.replace("_", " ").title()

    def entity_name_is_fallback(
        self, entity_id: str, state_info: Dict[str, Any], device_id: Optional[str] = None
    ) -> bool:
        """Return whether the entity suffix is derived rather than a real name."""
        source: List[str] = []
        self.build_naming_context(entity_id, state_info, device_id=device_id, source=source)
        return source == ["fallback"]

    def generate_device_name(self, device_id: str, base_name: Optional[str] = None) -> str:
        """Generate a configured device name using its first entity for context.

        ``base_name`` replaces the device part (the name without hierarchy).
        """
        context = self._device_naming_context(device_id)
        if base_name is not None:
            context["device"] = base_name
        return self.naming_templates.render("device_name", context)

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
        """Return the naming context of a device, using its first entity if any."""
        entity_id = next(
            (entity_id for entity_id, entity in self.entities.items() if entity.get("device_id") == device_id),
            "",
        )
        if entity_id:
            context = self.build_naming_context(entity_id, self.entities.get(entity_id, {}))
        else:
            device = self.devices.get(device_id, {})
            area_id = device.get("area_id") or ""
            area = self.areas.get(area_id, {}) if area_id else {}
            floor_id = area.get("floor_id") or ""
            floor = self.floors.get(floor_id, {}) if floor_id else {}
            raw_name = device.get("name_by_user") or device.get("name") or device.get("model", "")
            context = {
                "floor": floor.get("name", ""),
                "floor_id": floor_id,
                "area": area.get("name", ""),
                "area_id": area_id,
                "device": raw_name,
                "device_id": device_id,
                "entity": "",
                "entity_id": "",
                "domain": "",
                "device_class": "",
                "manufacturer": device.get("manufacturer", ""),
                "model": device.get("model", ""),
                "integration": "",
            }
        return context

    def generate_new_entity_id(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        entity_name: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Generate an entity ID and entity-registry name from active templates."""
        domain = entity_id.split(".", 1)[0]
        context = self.build_naming_context(entity_id, state_info, device_id=device_id)
        if entity_name is not None:
            context["entity"] = entity_name
        object_id = self.naming_templates.render("entity_id", context, normalize=True)
        entity_name = self.naming_templates.render("entity_name", context)
        if not object_id:
            object_id = entity_id.split(".", 1)[-1]
        return f"{domain}.{object_id}", entity_name

    def calculate_new_entity_name(self, entity_id: str, force_recalculate: bool = False) -> Tuple[str, str]:
        """
        Berechne neuen Entity Namen basierend auf aktuellen Device/Area Daten

        Returns:
            Tuple[new_entity_id, new_friendly_name]
        """
        # Hole Entity aus Registry
        entity = self.entities.get(entity_id, {})
        if not entity:
            return entity_id, entity_id  # Fallback wenn Entity nicht gefunden

        # Calculate new name with current data
        new_id, friendly_name = self.generate_new_entity_id(entity_id, entity)

        return new_id, friendly_name

    async def analyze_entities(
        self,
        states: List[Dict],
        skip_reviewed: bool = False,
        show_reviewed: bool = False,
    ) -> Dict[str, Tuple[str, str]]:
        """Analyze all entities and create mapping"""
        # Structure should already be loaded - don't load again!

        mapping = {}
        skipped_count = 0

        for state in states:
            entity_id = state["entity_id"]

            # Check if entity has already been processed
            entity_reg = self.entities.get(entity_id, {})
            has_maintained_label = "maintained" in entity_reg.get("labels", [])

            # Filter basierend auf Optionen
            if skip_reviewed and has_maintained_label:
                skipped_count += 1
                continue
            elif show_reviewed and not has_maintained_label:
                continue

            new_entity_id, friendly_name = self.generate_new_entity_id(entity_id, state)

            # ALWAYS include in mapping, even if nothing changes
            # The maintained label decides whether it's skipped
            mapping[entity_id] = (new_entity_id, friendly_name)
            logger.info(f"Would process: {entity_id} -> {new_entity_id}")

        if skipped_count > 0:
            logger.info(f"Skipped {skipped_count} entities with maintained label")

        return mapping

    # === Cascade Update Methods ===

    def update_area_name(self, area_id: str, new_name: str) -> Dict[str, Tuple[str, str]]:
        """
        Update area name and get all affected entity names.

        Uses HierarchyManager for efficient cascade if available.

        Args:
            area_id: The area to update
            new_name: The new display name

        Returns:
            Dict of affected entity_id -> (new_entity_id, friendly_name)
        """
        if self.hierarchy_manager:
            # Use hierarchy manager for efficient cascade
            affected = self.hierarchy_manager.update_area_name(area_id, new_name)
            # Convert registry_id keys to entity_id keys
            return {
                self.hierarchy_manager.entities[rid].id: names
                for rid, names in affected.items()
                if rid in self.hierarchy_manager.entities
            }

        # No hierarchy manager - areas are renamed via HA API directly
        return {}

    def update_device_name(self, device_id: str, new_name: str) -> Dict[str, Tuple[str, str]]:
        """
        Update device name and get all affected entity names.

        Uses HierarchyManager for efficient cascade if available.

        Args:
            device_id: The device to update
            new_name: The new base name

        Returns:
            Dict of affected entity_id -> (new_entity_id, friendly_name)
        """
        if self.hierarchy_manager:
            # Use hierarchy manager for efficient cascade
            affected = self.hierarchy_manager.update_device_name(device_id, new_name)
            # Convert registry_id keys to entity_id keys
            return {
                self.hierarchy_manager.entities[rid].id: names
                for rid, names in affected.items()
                if rid in self.hierarchy_manager.entities
            }

        # No hierarchy manager - devices are renamed via HA API directly
        return {}

    def update_entity_name(self, registry_id: str, new_name: str, learn_mapping: bool = False) -> Tuple[str, str]:
        """
        Update entity base name.

        Args:
            registry_id: The entity registry ID
            new_name: The new base name
            learn_mapping: If True, also learn this as a type mapping

        Returns:
            Tuple of (new_entity_id, friendly_name)
        """
        # If learning is enabled and we have type_mappings
        if learn_mapping and self.type_mappings:
            # Find the entity to get its device_class
            entity = None
            for eid, edata in self.entities.items():
                if edata.get("id") == registry_id:
                    entity = edata
                    break

            if entity:
                device_class = entity.get("device_class") or entity.get("original_device_class")
                if device_class:
                    self.type_mappings.set_user_mapping(device_class, new_name)
                    logger.info(f"Learned type mapping: {device_class} -> {new_name}")

        if self.hierarchy_manager:
            return self.hierarchy_manager.update_entity_name(registry_id, new_name)

        # Fallback: Just save the override
        self.naming_overrides.set_entity_override(registry_id, new_name)
        return ("", "")

    # === Type Mapping Methods ===

    def set_language(self, language: str) -> None:
        """Set the language for type translations."""
        self.language = language
        logger.info(f"Language set to: {language}")

    def get_type_suggestion(self, entity_id: str, device_class: Optional[str] = None) -> str:
        """
        Get a translated type suggestion for an entity.

        Checks user mappings first, then system defaults.

        Args:
            entity_id: The entity ID
            device_class: Optional device class

        Returns:
            Translated type suggestion
        """
        return self.get_entity_type(entity_id, device_class, self.language)

    def learn_type_mapping(self, type_key: str, translation: str) -> None:
        """
        Learn a user's preferred translation for a type key.

        Args:
            type_key: The type key (e.g., "battery")
            translation: The user's preferred translation (e.g., "Batterieladung")
        """
        if self.type_mappings:
            self.type_mappings.set_user_mapping(type_key, translation)

    def get_all_type_mappings(self) -> List[Dict[str, Any]]:
        """
        Get all known type mappings with user overrides.

        Returns:
            List of type info dicts with key, system_default, user_mapping
        """
        if self.type_mappings:
            return self.type_mappings.get_all_known_types(self.language)
        return []

    def get_hierarchy_info(self, entity_id: str) -> Dict[str, Any]:
        """
        Get hierarchy information for an entity.

        Args:
            entity_id: The entity ID

        Returns:
            Dict with area, device, entity info
        """
        if self.hierarchy_manager:
            # Find registry_id from entity_id
            entity = self.hierarchy_manager.get_entity_by_id(entity_id)
            if entity:
                return self.hierarchy_manager.get_hierarchy_for_entity(entity.registry_id)
        return {}
