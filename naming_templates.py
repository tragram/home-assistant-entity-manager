"""Persistent, safe naming templates.

Home Assistant (2026.11) builds every displayed name from its parts: area,
device, entity. A device name is therefore only the device's own name and an
entity name only the entity's own part (empty for the device's main entity);
neither is configurable. Only the entity ID, which HA never composes for
existing entities, is rendered from a template. Name templates saved by older
versions are kept in the history, only to recognise names made with them.
"""

from copy import deepcopy
import json
import logging
from pathlib import Path
import re
from string import Formatter
import threading
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from atomic_json import write_json_atomic
from name_slug import normalize_name

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3
MAX_TEMPLATE_LENGTH = 255

ALLOWED_FIELDS = frozenset(
    {
        "floor",
        "floor_id",
        "area",
        "area_id",
        "device",
        "device_id",
        "entity",
        "entity_id",
        "domain",
        "device_class",
        "manufacturer",
        "model",
        "integration",
    }
)

PRESETS = {
    "home_assistant": {
        "label": "Home Assistant",
        "templates": {"entity_id": "{area} {device} {entity}"},
    },
    "with_floor": {
        "label": "Floor, area, device",
        "templates": {"entity_id": "{floor} {area} {device} {entity}"},
    },
}

# The names HA composes itself: each holds only its own part.
NAME_TEMPLATES = {"device_name": "{device}", "entity_name": "{entity}"}
# Name templates of earlier versions, to recognise names they produced.
_LEGACY_NAME_TEMPLATES = (
    {"device_name": "{area} {device}", "entity_name": "{area} {device} {entity}"},
    NAME_TEMPLATES,
)

_V1_HOME_ASSISTANT_TEMPLATES = {
    "device_name": "{device}",
    "entity_name": "{entity}",
    "entity_id": "{device} {entity}",
}

DEFAULT_PRESET = "home_assistant"
DEFAULT_TEMPLATES = PRESETS[DEFAULT_PRESET]["templates"]
REQUIRED_TEMPLATE_KEYS = frozenset(DEFAULT_TEMPLATES)
# Device name pushed to integrations that keep their own names (Zigbee2MQTT).
# Optional and independent of the presets; empty means "the HA device name".
INTEGRATION_DEVICE_NAME = "integration_device_name"
OPTIONAL_TEMPLATE_KEYS = frozenset({INTEGRATION_DEVICE_NAME})
TEMPLATE_KEYS = REQUIRED_TEMPLATE_KEYS | OPTIONAL_TEMPLATE_KEYS


class NamingTemplateError(ValueError):
    """Raised when a naming template is invalid."""


def _field_names(template: str) -> Tuple[str, ...]:
    """Return placeholder names from a format template."""
    try:
        return tuple(field for _, field, _, _ in Formatter().parse(template) if field)
    except ValueError as error:
        raise NamingTemplateError(f"Invalid template syntax: {error}") from error


def _clean_rendered_name(value: str) -> str:
    """Clean whitespace and separators left behind by empty placeholders."""
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"(?:\s*[-–—|/·]\s*){2,}", " - ", value)
    return value.strip(" \t\r\n_-–—|/·.,")


class NamingTemplates:
    """Validate, render, and persist the configured naming templates."""

    def __init__(self, storage_path: str = "naming_templates.json") -> None:
        """Initialize naming templates from ``storage_path``."""
        self.storage_path = Path(storage_path)
        self._lock = threading.RLock()
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load_data()

    def _default_data(self) -> Dict[str, Any]:
        """Return a fresh default configuration."""
        return {
            "version": SCHEMA_VERSION,
            "preset": DEFAULT_PRESET,
            "templates": deepcopy(DEFAULT_TEMPLATES),
            "history": [],
        }

    def _load_data(self) -> Dict[str, Any]:
        """Load stored templates, falling back safely to Entity Manager defaults."""
        if not self.storage_path.exists():
            return self._default_data()
        try:
            with self.storage_path.open("r", encoding="utf-8") as file:
                data = json.load(file)
            migrated = self._migrate(data)
            templates = data.get("templates", {})
            self.validate_templates(templates)
            data["version"] = SCHEMA_VERSION
            data.setdefault("preset", self.matching_preset(templates) or "custom")
            data.setdefault("history", [])
            if migrated:
                self._write_data(data)
            return data
        except (OSError, json.JSONDecodeError, NamingTemplateError) as error:
            logger.error("Failed to load naming templates: %s", error)
            return self._default_data()

    @staticmethod
    def _migrate(data: Dict[str, Any]) -> bool:
        """Bring stored configurations up to the current schema."""
        version = data.get("version", 1)
        if version >= SCHEMA_VERSION:
            return False
        templates = data.get("templates")
        if not isinstance(templates, dict):
            return False
        history = data.setdefault("history", [])
        if version < 2 and data.get("preset") == "home_assistant" and templates == _V1_HOME_ASSISTANT_TEMPLATES:
            history.insert(0, deepcopy(templates))
            templates = {**templates, **PRESETS["home_assistant"]["templates"]}
        if set(NAME_TEMPLATES) & set(templates):
            # Names are no longer templated; keep the old ones for parsing.
            if templates not in history:
                history.insert(0, deepcopy(templates))
            templates = {key: value for key, value in templates.items() if key not in NAME_TEMPLATES}
        data["templates"] = templates
        data["preset"] = NamingTemplates.matching_preset(templates) or "custom"
        return True

    def _write_data(self, data: Mapping[str, Any]) -> None:
        """Atomically write template data."""
        write_json_atomic(self.storage_path, data)

    def _save_data(self) -> None:
        """Atomically persist the current configuration."""
        self._write_data(self.data)

    @staticmethod
    def validate_template(template: str) -> None:
        """Validate one template's syntax and placeholders."""
        if not isinstance(template, str) or not template.strip():
            raise NamingTemplateError("Templates must be non-empty strings")
        if len(template) > MAX_TEMPLATE_LENGTH:
            raise NamingTemplateError(f"Templates may not exceed {MAX_TEMPLATE_LENGTH} characters")
        fields = _field_names(template)
        if not fields:
            raise NamingTemplateError("Templates must contain at least one placeholder")
        unknown = sorted(set(fields) - ALLOWED_FIELDS)
        if unknown:
            raise NamingTemplateError(f"Unknown placeholders: {', '.join(unknown)}")

    @classmethod
    def validate_templates(cls, templates: Mapping[str, str]) -> None:
        """Validate a complete template set."""
        if not isinstance(templates, Mapping):
            raise NamingTemplateError("Templates must be an object")
        missing = sorted(REQUIRED_TEMPLATE_KEYS - set(templates))
        extra = sorted(set(templates) - TEMPLATE_KEYS)
        if missing:
            raise NamingTemplateError(f"Missing templates: {', '.join(missing)}")
        if extra:
            raise NamingTemplateError(f"Unknown template types: {', '.join(extra)}")
        for key, template in templates.items():
            if key in OPTIONAL_TEMPLATE_KEYS and template == "":
                continue
            cls.validate_template(template)
        integration_template = templates.get(INTEGRATION_DEVICE_NAME)
        if integration_template and "device" not in _field_names(integration_template):
            raise NamingTemplateError("The integration device-name template must contain {device}")
        if not {"device", "entity"}.intersection(_field_names(templates["entity_id"])):
            raise NamingTemplateError("The entity-ID template must contain {device} or {entity}")

    @staticmethod
    def matching_preset(templates: Mapping[str, str]) -> Optional[str]:
        """Return the preset matching ``templates``, if any."""
        required = {key: value for key, value in templates.items() if key in REQUIRED_TEMPLATE_KEYS}
        for preset_id, preset in PRESETS.items():
            if required == preset["templates"]:
                return preset_id
        return None

    def get_templates(self) -> Dict[str, str]:
        """Return a copy of the active templates."""
        return deepcopy(self.data["templates"])

    def get_config(self) -> Dict[str, Any]:
        """Return the public configuration used by the Settings UI."""
        return {
            "preset": self.data.get("preset", "custom"),
            "templates": self.get_templates(),
            "presets": deepcopy(PRESETS),
            "allowed_fields": sorted(ALLOWED_FIELDS),
        }

    def set_templates(self, templates: Mapping[str, str]) -> Dict[str, Any]:
        """Validate and save templates, detecting whether they match a preset."""
        if not isinstance(templates, Mapping) or not all(isinstance(value, str) for value in templates.values()):
            raise NamingTemplateError("Templates must be strings")
        clean_templates = {key: value.strip() for key, value in templates.items()}
        self.validate_templates(clean_templates)
        # An empty optional template is the same as none at all.
        clean_templates = {
            key: value for key, value in clean_templates.items() if value or key not in OPTIONAL_TEMPLATE_KEYS
        }
        with self._lock:
            candidate = deepcopy(self.data)
            previous = deepcopy(candidate["templates"])
            if previous != clean_templates:
                history = candidate.setdefault("history", [])
                if previous not in history:
                    history.insert(0, previous)
                del history[5:]
            candidate.update(
                {
                    "version": SCHEMA_VERSION,
                    "preset": self.matching_preset(clean_templates) or "custom",
                    "templates": clean_templates,
                }
            )
            self._write_data(candidate)
            self.data = candidate
        return self.get_config()

    def apply_preset(self, preset: str) -> Dict[str, Any]:
        """Apply and persist a named preset."""
        if preset not in PRESETS:
            raise NamingTemplateError(f"Unknown preset: {preset}")
        # Presets cover HA's own names; keep the separate integration template.
        optional = {key: value for key, value in self.data["templates"].items() if key in OPTIONAL_TEMPLATE_KEYS}
        return self.set_templates({**PRESETS[preset]["templates"], **optional})

    def render(self, template_key: str, context: Mapping[str, Any], normalize: bool = False) -> str:
        """Render one active template (or a fixed name template) with a safe, flat context."""
        if template_key in NAME_TEMPLATES:
            return self.render_template(NAME_TEMPLATES[template_key], context, normalize=normalize)
        if template_key not in TEMPLATE_KEYS:
            raise NamingTemplateError(f"Unknown template type: {template_key}")
        if template_key not in self.data["templates"]:
            raise NamingTemplateError(f"Template not configured: {template_key}")
        return self.render_template(self.data["templates"][template_key], context, normalize=normalize)

    def has_template(self, template_key: str) -> bool:
        """Return whether an optional template is configured."""
        return bool(self.data["templates"].get(template_key))

    @classmethod
    def render_template(cls, template: str, context: Mapping[str, Any], normalize: bool = False) -> str:
        """Render an already validated template without changing configuration."""
        cls.validate_template(template)
        values = {field: str(context.get(field) or "") for field in ALLOWED_FIELDS}
        rendered = template.format_map(values)
        cleaned = _clean_rendered_name(rendered)
        return normalize_name(cleaned) if normalize else cleaned

    def candidate_templates(self, template_key: str) -> Iterable[str]:
        """Yield active, historical, and built-in templates for parsing existing names."""
        seen = set()
        groups = [self.data.get("templates", {})]
        groups.extend(self.data.get("history", []))
        groups.extend(preset["templates"] for preset in PRESETS.values())
        groups.extend(_LEGACY_NAME_TEMPLATES)
        for templates in groups:
            template = templates.get(template_key)
            if template and template not in seen:
                seen.add(template)
                yield template

    def extract_field(
        self,
        template_key: str,
        rendered_name: str,
        field_name: str,
        context: Mapping[str, Any],
    ) -> Optional[str]:
        """Extract one placeholder value from a name rendered by a known template."""
        if not rendered_name or field_name not in ALLOWED_FIELDS:
            return None
        candidates = list(self.candidate_templates(template_key))
        candidates.sort(
            key=lambda template: (
                sum(1 for field in _field_names(template) if field != field_name and context.get(field)),
                len(template),
            ),
            reverse=True,
        )
        for template in candidates:
            if _field_names(template).count(field_name) != 1:
                continue
            pattern_parts = []
            for literal, field, _, _ in Formatter().parse(template):
                pattern_parts.append(re.escape(literal))
                if not field:
                    continue
                if field == field_name:
                    pattern_parts.append(r"(?P<target>.+?)")
                else:
                    value = str(context.get(field) or "")
                    pattern_parts.append(re.escape(value))
            match = re.fullmatch("".join(pattern_parts), rendered_name.strip(), flags=re.IGNORECASE)
            if match:
                return _clean_rendered_name(match.group("target"))
        return None
