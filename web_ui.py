#!/usr/bin/env python3
"""
Web UI für Home Assistant Entity Renamer - Add-on Version
"""

import asyncio
import copy
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import re
import time
from typing import Any, Optional
import unicodedata
import uuid

from flask import Flask, abort, jsonify, make_response, render_template, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

from access_control import authorize_direct_api
from api_token_store import ApiTokenStore
from bridge_adapters import build_bridge
from dependency_updater import DependencyUpdater
from device_registry import DeviceRegistry
import device_swap
from device_swap import SwapExecutor, SwapJobStore, propose_mapping
from entity_registry import EntityRegistry
from entity_restructurer import EntityRestructurer
from ha_client import HomeAssistantClient
from ha_http import ha_client_session
from ha_websocket import HomeAssistantWebSocket
from hierarchy_manager import normalize_name
from integration_bridge import extract_z2m_ieee
from jobs import TERMINAL_STATES, JobStore, JobWorker, new_job
from lovelace_updater import LovelaceUpdater
from logging_config import configure_logging
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplateError, NamingTemplates
from reference_checker import ReferenceChecker
from reference_updater import ReferenceUpdater
from rename_log import RenameLog
from type_mappings import TypeMappings

# Don't load .env in Add-on mode - use environment variables from Supervisor
# load_dotenv()

# Language-independent constant for entities without area assignment
UNASSIGNED_AREA = "__unassigned__"


class _CapturePeerIP:
    """WSGI middleware recording the real TCP peer address.

    Installed as the outermost layer so it sees the untouched ``REMOTE_ADDR``
    before ProxyFix rewrites it from forwarded headers. This lets the API gate
    tell genuine Ingress traffic (from the Supervisor network) apart from direct
    port access, which a client cannot forge via request headers.
    """

    def __init__(self, wsgi_app: object) -> None:
        self.wsgi_app = wsgi_app

    def __call__(self, environ: dict, start_response: object) -> object:
        environ["entity_manager.peer_addr"] = environ.get("REMOTE_ADDR", "")
        return self.wsgi_app(environ, start_response)


app = Flask(__name__, static_folder="static", static_url_path="/static")
# Ingress proxy header support. _CapturePeerIP wraps the outside so it records
# the real TCP peer before ProxyFix trusts forwarded headers (X-Forwarded-For).
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.wsgi_app = _CapturePeerIP(app.wsgi_app)

# HA Supervisor's internal Docker network (hassio). Ingress proxies add-on
# requests from this range; direct host/LAN access originates elsewhere.
_SUPERVISOR_NETWORK = ipaddress.ip_network("172.30.32.0/23")

def _is_ingress_request() -> bool:
    """Return True when the request's real TCP peer is in the Supervisor network.

    Uses the address captured before ProxyFix, so it cannot be spoofed by a
    client setting forwarded/ingress headers on a direct connection.
    """
    peer = request.environ.get("entity_manager.peer_addr", "")
    try:
        return ipaddress.ip_address(peer) in _SUPERVISOR_NETWORK
    except ValueError:
        return False


def _provided_token() -> str:
    """Extract the bearer token from Authorization (or the X-API-Key header)."""
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[len("Bearer ") :].strip()
    return request.headers.get("X-API-Key", "").strip()


@app.before_request
def _enforce_api_access() -> None:
    """Gate direct /api/* routes according to the explicit access mode.

    Ingress requests are trusted because Home Assistant already authenticated
    the user. Direct access is disabled by default. Local development can opt
    into ``DIRECT_ACCESS_MODE=trusted``; API clients can use ``token`` mode.
    """
    path = request.path
    if not path.startswith("/api/"):
        return None
    if _is_ingress_request():
        return None
    store = renamer_state["api_token_store"]
    provided = _provided_token()
    decision = authorize_direct_api(
        mode=os.getenv("DIRECT_ACCESS_MODE"),
        path=path,
        token_configured=store.exists(),
        token_valid=bool(provided) and store.verify(provided),
    )
    if not decision.allowed:
        abort(decision.status or 403)
    return None


# Supervisor captures stdout. Local file logging is opt-in through LOG_FILE.
configure_logging()
logger = logging.getLogger(__name__)

# Persistent data directory. Defaults to the add-on's /data mount; overridable
# via DATA_DIR for local runs, tests and CI where /data is not available.
DATA_DIR = os.getenv("DATA_DIR", "/data")

# Global state
renamer_state = {
    "client": None,
    "restructurer": None,
    "areas": {},
    "entities_by_area": {},
    "proposed_changes": {},
    "naming_overrides": NamingOverrides(os.path.join(DATA_DIR, "naming_overrides.json")),
    "naming_templates": NamingTemplates(os.path.join(DATA_DIR, "naming_templates.json")),
    "type_mappings": TypeMappings(user_mappings_path=os.path.join(DATA_DIR, "user_type_mappings.json")),
    "swap_store": SwapJobStore(os.path.join(DATA_DIR, "device_swaps")),
    "rename_log": RenameLog(os.path.join(DATA_DIR, "rename_log.jsonl")),
    "api_token_store": ApiTokenStore(os.path.join(DATA_DIR, "api_token.json")),
    # Generic background-job infrastructure for long-running operations. Jobs run
    # serially on a single worker thread, off the request path (load_structure
    # rebuilds the restructurer by reassignment and handlers work on snapshots,
    # so no cross-thread lock is needed).
    "job_store": JobStore(os.path.join(DATA_DIR, "jobs"), terminal_states=TERMINAL_STATES),
}
renamer_state["worker"] = JobWorker(renamer_state["job_store"])

# Share the audit log with every EntityRegistry instance so all rename paths
# (single, batch, device cascade) get recorded centrally.
EntityRegistry.rename_log = renamer_state["rename_log"]


# =============================================================================
# Input Sanitization
# =============================================================================

# Maximum lengths for different input types
MAX_NAME_LENGTH = 255
MAX_ENTITY_ID_LENGTH = 255
MAX_REGISTRY_ID_LENGTH = 64
MAX_BATCH_ENTITY_RENAMES = 5000

# Valid characters for entity IDs (Home Assistant format: domain.object_id)
ENTITY_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*\.[a-z0-9_]+$")

# Valid characters for registry IDs (typically alphanumeric with some special chars)
REGISTRY_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def sanitize_string(value: str, max_length: int = MAX_NAME_LENGTH) -> str:
    """
    Sanitize a general string input.
    - Strips whitespace
    - Removes control characters
    - Escapes HTML entities
    - Limits length
    """
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)

    # Strip whitespace
    value = value.strip()

    # Remove control characters (keep newlines and tabs for multi-line text)
    value = "".join(char for char in value if unicodedata.category(char) != "Cc" or char in "\n\t")

    # Remove null bytes and other dangerous characters
    value = value.replace("\x00", "")

    # Limit length
    value = value[:max_length]

    return value


def sanitize_name(value: str, max_length: int = MAX_NAME_LENGTH) -> str:
    """
    Sanitize a display name (friendly name, area name, device name).

    Names are persisted as plain text in Home Assistant. HTML escaping belongs
    at the rendering boundary (Jinja autoescape / Alpine ``x-text``), otherwise
    apostrophes and ampersands are stored as visible HTML entities.
    """
    return sanitize_string(value, max_length)


def sanitize_entity_id(value: str) -> str:
    """
    Sanitize and validate an entity ID.
    Entity IDs must be lowercase, alphanumeric with underscores, in format domain.object_id
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return None

    # Strip and lowercase
    value = value.strip().lower()

    # Limit length
    value = value[:MAX_ENTITY_ID_LENGTH]

    # Replace spaces and hyphens with underscores
    value = value.replace(" ", "_").replace("-", "_")

    # Remove any characters that aren't valid
    value = re.sub(r"[^a-z0-9_.]", "", value)

    # Validate format
    if not ENTITY_ID_PATTERN.match(value):
        return None

    return value


def sanitize_registry_id(value: str) -> str:
    """
    Sanitize and validate a registry ID.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return None

    # Strip whitespace
    value = value.strip()

    # Limit length
    value = value[:MAX_REGISTRY_ID_LENGTH]

    # Validate format (alphanumeric, underscore, hyphen)
    if not REGISTRY_ID_PATTERN.match(value):
        return None

    return value


def validate_json_input(data: dict, required_fields: list = None) -> tuple:
    """
    Validate that JSON input is a dict and has required fields.
    Returns (is_valid, error_message)
    """
    if not isinstance(data, dict):
        return False, "Invalid JSON input"

    if required_fields:
        missing = [f for f in required_fields if f not in data]
        if missing:
            return False, f"Missing required fields: {', '.join(missing)}"

    return True, None


async def init_client() -> HomeAssistantClient:
    """Initialize the Home Assistant client and restructurer."""
    if not renamer_state["client"]:
        # In Add-on mode, use Supervisor API
        base_url = os.getenv("HA_URL", "http://supervisor/core")
        token = os.getenv("HA_TOKEN", os.getenv("SUPERVISOR_TOKEN"))
        logger.info(f"Connecting to Home Assistant at {base_url}")
        renamer_state["client"] = HomeAssistantClient(base_url, token)

    if renamer_state["restructurer"] is None:
        renamer_state["restructurer"] = EntityRestructurer(
            renamer_state["client"],
            renamer_state["naming_overrides"],
            type_mappings=renamer_state["type_mappings"],
            naming_templates=renamer_state["naming_templates"],
        )
    return renamer_state["client"]


async def _ensure_mqtt_bridge():
    """Lazy MQTT/Z2M-Bridge-Singleton. Gibt None zurück, wenn nicht verfügbar.

    Vollständig optional: Ohne MQTT-Broker, ohne paho, ohne Z2M oder bei
    deaktivierter Option degradiert alles sauber zu None (kein Crash) - der
    Geräte-Austausch läuft dann wie bisher über Matter/Registry.
    """
    if renamer_state.get("mqtt_bridge") is not None:
        return renamer_state["mqtt_bridge"]
    if os.getenv("ENABLE_Z2M_BRIDGE", "true").lower() != "true":
        return None
    if renamer_state.get("mqtt_bridge_tried"):
        return None  # nur einmal versuchen (Connect ist teuer)
    renamer_state["mqtt_bridge_tried"] = True

    try:
        from mqtt_credentials import get_mqtt_credentials

        creds = await get_mqtt_credentials()
        if not creds:
            return None
        from bridge_mqtt import MqttBridge  # importiert paho - nur hinter dem Guard

        bridge = MqttBridge(
            host=creds["host"],
            port=creds["port"],
            username=creds["username"],
            password=creds["password"],
            ssl=creds["ssl"],
            base_topic=os.getenv("Z2M_BASE_TOPIC", "zigbee2mqtt"),
        )
        loop = asyncio.get_running_loop()
        connected = await loop.run_in_executor(None, bridge.connect, 10.0)
        if not connected:
            logger.warning("MQTT bridge could not connect - Z2M features disabled")
            return None
        renamer_state["mqtt_bridge"] = bridge
        logger.info("MQTT/Z2M bridge ready")
        return bridge
    except ImportError as e:
        logger.info("paho-mqtt not available (%s) - Z2M features disabled (needs add-on rebuild)", e)
        return None
    except Exception as e:  # noqa: BLE001 - MQTT darf das Add-on nie blockieren
        logger.warning("MQTT bridge init failed: %s - Z2M features disabled", e)
        return None


async def _sync_z2m_name(device_registry, device_id: str, new_name: str) -> dict:
    """Gleicht den Z2M-friendly_name an den neuen HA-Namen an (nur Z2M-Geräte).

    ``new_name`` is the HA device name; Z2M receives it rendered through the
    optional integration device-name template (see
    ``EntityRestructurer.generate_integration_device_name``).

    Nicht fatal: Ohne MQTT/Z2M oder bei Fehlern wird nur geloggt; der normale
    Rename läuft unabhängig weiter. Gibt einen Status fürs Reporting zurück.
    """
    try:
        restructurer = renamer_state["restructurer"]
        device_data = restructurer.devices.get(device_id)
        if not device_data:
            return {"synced": False, "supported": False, "error": None}
        native_name = restructurer.generate_integration_device_name(device_id, new_name)
        mqtt_bridge = await _ensure_mqtt_bridge()
        ieee = extract_z2m_ieee(device_data)
        if ieee and mqtt_bridge is not None:
            current = (await mqtt_bridge.get_z2m_names()).get(ieee)
            if current == native_name:
                return {"synced": False, "supported": True, "error": None, "name": native_name, "unchanged": True}
        bridge = build_bridge(device_registry, mqtt_bridge=mqtt_bridge)
        res = await bridge.rename_native(device_data, native_name)
        if not res.native_supported:
            return {"synced": False, "supported": False, "error": None}
        if res.success:
            logger.info("Z2M name synced for %s -> '%s'", device_id, native_name)
            return {"synced": True, "supported": True, "error": None, "name": native_name}
        logger.warning("Z2M name sync failed for %s: %s", device_id, res.error)
        return {"synced": False, "supported": True, "error": res.error, "name": native_name}
    except Exception as e:  # noqa: BLE001 - native sync must never block the rename
        logger.warning("Z2M name sync error for %s: %s", device_id, e)
        return {"synced": False, "supported": True, "error": str(e)}


async def load_areas_and_entities():
    """Lade alle Areas und ihre Entities"""
    try:
        client = await init_client()
        logger.info(f"Client initialized: {client.base_url}")

        # Create WebSocket connection for structure data
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        # Lade States
        logger.info("Loading states from Home Assistant...")
        states = await client.get_states()
        logger.info(f"Loaded {len(states)} states")
        # The hierarchy's suggestions must see the same friendly names as the
        # rename preview and job, or the two disagree on nameless entities.
        renamer_state["states_by_id"] = {state["entity_id"]: state for state in states if "entity_id" in state}

        # Now connect WebSocket for structure data
        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            # Load structure (Areas, Devices, etc) via WebSocket
            logger.info("Loading Home Assistant structure via WebSocket...")
            await renamer_state["restructurer"].load_structure(ws)

            # Ensure that areas were loaded
            areas_count = len(renamer_state["restructurer"].areas)
            devices_count = len(renamer_state["restructurer"].devices)
            logger.info(f"Loaded {areas_count} areas, {devices_count} devices")

            if areas_count == 0:
                logger.warning("No areas loaded, using fallback mode")
        finally:
            await ws.disconnect()

        # Organize entities by area
        areas_dict = {}
        entities_by_area = {}

        # Erstelle Area-Dict
        for area_id, area in renamer_state["restructurer"].areas.items():
            area_name = area.get("name", "Unbekannt")
            areas_dict[area_id] = area_name
            entities_by_area[area_name] = {"domains": {}}
            logger.debug(f"Added area: {area_name} (ID: {area_id})")

        # Add "Not assigned" (using language-independent constant)
        entities_by_area[UNASSIGNED_AREA] = {"domains": {}}

        # Create device-entity mapping from the devices
        device_entities = {}
        for device_id, device in renamer_state["restructurer"].devices.items():
            # Many devices have their entity IDs in the identifiers
            for identifier in device.get("identifiers", []):
                if isinstance(identifier, list) and len(identifier) > 1:
                    device_entities[identifier[1]] = device_id

            # Some have it in the name
            if device.get("name_by_user"):
                device_entities[device["name_by_user"]] = device_id
            if device.get("name"):
                device_entities[device["name"]] = device_id

        # Process all entities
        entities_by_area_count = {}
        for state in states:
            entity_id = state["entity_id"]
            domain = entity_id.split(".")[0]
            area_name = UNASSIGNED_AREA

            # Try to find area from various sources

            # 1. From Entity Registry (if loaded)
            entity_reg = renamer_state["restructurer"].entities.get(entity_id, {})
            if entity_reg:
                device_id = entity_reg.get("device_id")
                # A direct entity assignment overrides its device's area.
                if entity_reg.get("area_id") and entity_reg["area_id"] in areas_dict:
                    area_name = areas_dict[entity_reg["area_id"]]
                elif device_id and device_id in renamer_state["restructurer"].devices:
                    device = renamer_state["restructurer"].devices[device_id]
                    if device.get("area_id") and device["area_id"] in areas_dict:
                        area_name = areas_dict[device["area_id"]]

            # 2. From Entity Attributes (some entities have area_id or device_id)
            if area_name == UNASSIGNED_AREA:
                attributes = state.get("attributes", {})

                # Direct area_id in attributes
                if "area_id" in attributes and attributes["area_id"] in areas_dict:
                    area_name = areas_dict[attributes["area_id"]]

                # Device ID in attributes
                elif "device_id" in attributes:
                    device_id = attributes["device_id"]
                    if device_id in renamer_state["restructurer"].devices:
                        device = renamer_state["restructurer"].devices[device_id]
                        if device.get("area_id") and device["area_id"] in areas_dict:
                            area_name = areas_dict[device["area_id"]]

            # 3. Try to find the device via entity name
            if area_name == UNASSIGNED_AREA:
                # Extract possible device parts from entity ID
                entity_parts = entity_id.split(".")[-1].split("_")

                # Search for device match
                for i in range(len(entity_parts), 0, -1):
                    potential_device_name = "_".join(entity_parts[:i])
                    if potential_device_name in device_entities:
                        device_id = device_entities[potential_device_name]
                        device = renamer_state["restructurer"].devices.get(device_id)
                        if device and device.get("area_id") and device["area_id"] in areas_dict:
                            area_name = areas_dict[device["area_id"]]
                            break

            # 4. Try to recognize the room from entity ID (Fallback)
            if area_name == UNASSIGNED_AREA:
                entity_lower = entity_id.lower()
                for area_id, name in areas_dict.items():
                    # Normalize area names for comparison
                    area_key = area_id.lower().replace("ü", "u").replace("ö", "o").replace("ä", "a")
                    if f".{area_key}_" in entity_lower or entity_lower.startswith(f"{domain}.{area_key}_"):
                        area_name = name
                        break

            # Add entity to the corresponding area and domain
            if domain not in entities_by_area[area_name]["domains"]:
                entities_by_area[area_name]["domains"][domain] = []

            # Check if entity is orphan (restored from storage but no longer provided by integration)
            attributes = state.get("attributes", {})
            is_orphan = attributes.get("restored", False) == True

            entities_by_area[area_name]["domains"][domain].append(
                {
                    "entity_id": entity_id,
                    "friendly_name": attributes.get("friendly_name", entity_id),
                    "state": state.get("state", "unknown"),
                    "is_orphan": is_orphan,
                }
            )

            # Count for debug
            entities_by_area_count[area_name] = entities_by_area_count.get(area_name, 0) + 1

        # Now process disabled AND orphan entities from entity registry
        logger.info("Processing disabled and orphan entities from registry...")
        disabled_count = 0
        orphan_count = 0

        # Build set of entity_ids that have state (for faster lookup)
        entities_with_state = set()
        for area_data in entities_by_area.values():
            for domain_entities in area_data["domains"].values():
                for e in domain_entities:
                    entities_with_state.add(e["entity_id"])

        for entity_id, entity_reg in renamer_state["restructurer"].entities.items():
            # Skip if already processed (entities with state)
            if entity_id in entities_with_state:
                continue

            # Entity is in registry but has no state - either disabled or orphan
            is_disabled = entity_reg.get("disabled_by") is not None
            is_orphan = not is_disabled  # No state AND not disabled = orphan

            if is_disabled:
                disabled_count += 1
            else:
                orphan_count += 1

            domain = entity_id.split(".")[0]
            area_name = UNASSIGNED_AREA

            # Find area from device or entity registry
            device_id = entity_reg.get("device_id")
            if device_id and device_id in renamer_state["restructurer"].devices:
                device = renamer_state["restructurer"].devices[device_id]
                if device.get("area_id") and device["area_id"] in areas_dict:
                    area_name = areas_dict[device["area_id"]]
            elif entity_reg.get("area_id") and entity_reg["area_id"] in areas_dict:
                area_name = areas_dict[entity_reg["area_id"]]

            # Add to entities_by_area
            if domain not in entities_by_area[area_name]["domains"]:
                entities_by_area[area_name]["domains"][domain] = []

            entities_by_area[area_name]["domains"][domain].append(
                {
                    "entity_id": entity_id,
                    "friendly_name": _effective_registry_name(entity_reg, entity_id),
                    "state": "orphan" if is_orphan else "disabled",
                    "disabled_by": entity_reg.get("disabled_by"),
                    "is_orphan": is_orphan,
                }
            )

            # Update count
            entities_by_area_count[area_name] = entities_by_area_count.get(area_name, 0) + 1

        logger.info(f"Added {disabled_count} disabled entities from registry")
        logger.info(f"Added {orphan_count} orphan entities from registry")

        # Debug Output
        logger.info("Entity distribution by area:")
        for area, count in entities_by_area_count.items():
            if count > 0:
                logger.info(f"  {area}: {count} entities")

        renamer_state["areas"] = areas_dict
        renamer_state["entities_by_area"] = entities_by_area

        logger.info(f"Organization complete: {len(entities_by_area)} areas with entities")
        return entities_by_area

    except Exception as e:
        logger.error(f"Error in load_areas_and_entities: {str(e)}", exc_info=True)
        raise


@app.route("/")
def index():
    """Hauptseite"""
    # Use timestamp for cache busting
    version = str(int(time.time()))
    response = make_response(render_template("index.html", version=version))
    # Prevent browser from caching the HTML page
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.route("/test")
def test():
    """Test page for CSS"""
    return send_from_directory("static", "test.html")


@app.route("/static/css/<path:filename>")
def serve_font_workaround(filename):
    """Workaround to serve font files from fonts directory when requested from css directory"""
    if filename.startswith("remixicon.") and filename.endswith((".woff", ".woff2", ".ttf", ".eot", ".svg")):
        # Strip query parameters
        filename = filename.split("?")[0]
        return send_from_directory("static/fonts", filename)
    return send_from_directory("static/css", filename)


@app.route("/static/js/<path:filename>")
def serve_js(filename):
    """Serve JavaScript files"""
    return send_from_directory("static/js", filename)


@app.route("/static/translations/<path:filename>")
def serve_translations(filename):
    """Serve translation files"""
    return send_from_directory("translations/ui", filename)


@app.route("/api/languages")
def get_available_languages():
    """Return available UI languages based on translation files"""
    import glob

    # Language display names
    language_names = {
        "en": "English",
        "de": "Deutsch",
        "es": "Español",
        "fr": "Français",
        "it": "Italiano",
        "nl": "Nederlands",
        "pt": "Português",
        "pl": "Polski",
        "ru": "Русский",
        "zh": "中文",
        "ja": "日本語",
        "ko": "한국어",
    }

    languages = []
    translation_files = glob.glob("translations/ui/*.json")

    for filepath in sorted(translation_files):
        code = os.path.basename(filepath).replace(".json", "")
        name = language_names.get(code, code.upper())
        languages.append({"code": code, "name": name})

    return jsonify({"languages": languages})


@app.route("/test/css-info")
def test_css_info():
    """Test route to check CSS file info"""
    import os

    css_path = os.path.join(app.static_folder, "css", "styles.css")
    if os.path.exists(css_path):
        file_size = os.path.getsize(css_path)
        with open(css_path, "r") as f:
            content = f.read()
        return jsonify(
            {
                "exists": True,
                "size": file_size,
                "lines": len(content.splitlines()),
                "has_bg_red": "bg-red-600" in content,
                "has_utilities": ".bg-gray-50" in content,
                "last_100_chars": content[-100:] if len(content) > 100 else content,
            }
        )
    return jsonify({"exists": False, "path": css_path})


@app.route("/api/areas")
def get_areas():
    """Gibt alle Areas mit ihren Domains zurück"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_areas_async())
    finally:
        loop.close()


async def _get_areas_async():
    """Async implementation of get_areas"""
    try:
        logger.info("Loading areas and entities...")
        await load_areas_and_entities()

        logger.info(f"Found {len(renamer_state['entities_by_area'])} areas")

        # Prepare data for frontend
        areas_data = []

        # Create reverse mapping from name to ID
        area_name_to_id = {}
        for area_id, area in renamer_state.get("restructurer", {}).areas.items():
            area_name_to_id[area.get("name", "")] = area_id

        for area_name, area_data in renamer_state["entities_by_area"].items():
            if area_data["domains"]:  # Nur Areas mit Entities
                area_id = area_name_to_id.get(area_name, None)

                areas_data.append(
                    {
                        "name": area_name,
                        "display_name": area_name,
                        "area_id": area_id,
                        "domains": sorted(list(area_data["domains"].keys())),
                        "entity_count": sum(len(entities) for entities in area_data["domains"].values()),
                    }
                )
                logger.debug(
                    f"Area '{area_name}': {len(area_data['domains'])} domains, {sum(len(entities) for entities in area_data['domains'].values())} entities"
                )

        # Sortiere nach Name
        areas_data.sort(key=lambda x: x["name"])

        logger.info(f"Returning {len(areas_data)} areas with entities")
        return jsonify(areas_data)
    except Exception as e:
        logger.error(f"Error in get_areas: {str(e)}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/normalize", methods=["POST"])
def normalize_names():
    """Normalize display names to entity-ID slugs.

    The backend is the single source of truth for the naming convention, so the
    frontend must call this instead of reimplementing the slug rules (otherwise
    the two drift apart -- e.g. accented characters get stripped client-side).

    Body: ``{"names": ["Foo Bar", ...]}`` -> ``{"normalized": ["foo_bar", ...]}``
    """
    data = request.json
    if not isinstance(data, dict) or not isinstance(data.get("names"), list):
        return jsonify({"error": "'names' must be a list"}), 400

    names = data["names"]
    if len(names) > 5000:
        return jsonify({"error": "Too many names"}), 400

    normalized = [normalize_name(n) if isinstance(n, str) else "" for n in names]
    return jsonify({"normalized": normalized})


def preview_changes():
    """Zeige Vorschau der Änderungen für ausgewählte Area/Domain"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_preview_changes_async())
    finally:
        loop.close()


async def _preview_changes_async():
    """Async implementation of preview_changes"""
    data = request.json
    area_name = data.get("area")
    domain = data.get("domain")
    skip_reviewed = data.get("skip_reviewed", False)
    only_changes = data.get("only_changes", False)
    show_disabled = data.get("show_disabled", False)

    if not area_name or not domain:
        return jsonify({"error": "Area und Domain müssen angegeben werden"}), 400

    # Get the entities for this area/domain
    if domain == "all":
        # Collect all entities from all domains for this area
        entities = []
        domains_data = renamer_state["entities_by_area"].get(area_name, {}).get("domains", {})
        for domain_entities in domains_data.values():
            entities.extend(domain_entities)
    else:
        entities = renamer_state["entities_by_area"].get(area_name, {}).get("domains", {}).get(domain, [])

    if not entities:
        return jsonify({"changes": []})

    # Create states for the restructurer
    client = await init_client()
    all_states = await client.get_states()

    # Filtere die relevanten States
    filtered_states = []
    entity_ids = [e["entity_id"] for e in entities]
    logger.info(f"Looking for {len(entity_ids)} entities from area {area_name}, domain {domain}")
    logger.debug(f"Entity IDs to find: {entity_ids}")

    # First add all enabled entities from states
    for state in all_states:
        if state["entity_id"] in entity_ids:
            filtered_states.append(state)

    # Now add disabled entities if show_disabled is True
    if show_disabled:
        # Find entities that were not found in states (these are disabled)
        found_entity_ids = {s["entity_id"] for s in filtered_states}
        for entity in entities:
            entity_id = entity["entity_id"]
            if entity_id not in found_entity_ids and entity.get("state") == "disabled":
                # Create a dummy state for disabled entity
                filtered_states.append(
                    {
                        "entity_id": entity_id,
                        "state": "unavailable",
                        "attributes": {
                            "friendly_name": entity.get("friendly_name", entity_id),
                            "disabled_by": entity.get("disabled_by", "unknown"),
                        },
                    }
                )

    logger.info(f"Found {len(filtered_states)} states matching the entities (including disabled: {show_disabled})")

    # Stelle sicher, dass der Restructurer die aktuelle Struktur hat
    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()

    try:
        # Lade aktuelle Struktur
        await renamer_state["restructurer"].load_structure(ws)

        # Generiere Mapping
        mapping = await renamer_state["restructurer"].analyze_entities(
            filtered_states, skip_reviewed=skip_reviewed, show_reviewed=False
        )

        logger.info(f"Generated mapping with {len(mapping)} entries")

        # Prepare changes for frontend - grouped by device
        devices_map = {}
        entities_registry = renamer_state["restructurer"].entities
        devices_registry = renamer_state["restructurer"].devices

        logger.info(f"Entities in registry: {len(entities_registry)}, Devices in registry: {len(devices_registry)}")

        for old_id, (new_id, friendly_name) in mapping.items():
            # Finde aktuelle Entity Info
            current_info = next((e for e in entities if e["entity_id"] == old_id), {})

            # Hole Device Info
            entity_reg = entities_registry.get(old_id, {})
            device_id = entity_reg.get("device_id")
            device_info = None

            if old_id == "light.buro_bucherregal_indirekt_licht":
                logger.info(f"Debug {old_id}: entity_reg={bool(entity_reg)}, device_id={device_id}")

            if device_id and device_id in devices_registry:
                device = devices_registry[device_id]
                device_info = {
                    "id": device_id,
                    "name": device.get("name_by_user") or device.get("name", "Unbekanntes Gerät"),
                    "manufacturer": device.get("manufacturer", ""),
                    "model": device.get("model", ""),
                    "area_id": device.get("area_id"),
                }

            # Get registry ID for entity
            registry_id = entity_reg.get("id", "")  # The immutable UUID

            # Hole Entity Override (nur für Entity-Suffixe)
            entity_override = (
                renamer_state["naming_overrides"].get_entity_override(registry_id) if registry_id else None
            )

            current_friendly_name = _effective_registry_name(
                entity_reg, current_info.get("friendly_name", old_id)
            )

            # Extract current basename from friendly_name by removing device name prefix
            current_basename = None
            if device_info and current_friendly_name:
                device_name = device_info["name"]
                # Check if friendly_name starts with device name
                if current_friendly_name.startswith(device_name):
                    current_basename = current_friendly_name[len(device_name) :].strip()
                elif current_friendly_name != device_name:
                    # Friendly name doesn't start with device name, use the whole thing
                    current_basename = current_friendly_name

            entity_change = {
                "old_id": old_id,
                "new_id": new_id,
                "current_name": current_friendly_name,
                "new_name": friendly_name,
                "needs_rename": old_id != new_id or current_friendly_name != friendly_name,
                "selected": False,  # Not selected by default
                "device_id": device_id,
                "registry_id": registry_id,
                "has_override": entity_override is not None,
                "override_name": (entity_override.get("name") if entity_override else None),
                "disabled_by": entity_reg.get("disabled_by"),  # Add disabled status
                "current_basename": current_basename,  # The extracted basename from current friendly_name
            }

            # Gruppiere nach Device
            device_key = device_id or "no_device"
            if device_key not in devices_map:
                device_suggested_name = None
                if device_info:
                    has_real_area = area_name != UNASSIGNED_AREA
                    device_suggested_name = renamer_state["restructurer"].generate_device_name(device_id)

                devices_map[device_key] = {
                    "device_info": device_info,
                    "device": (
                        {
                            "id": device_id,
                            "current_name": (device_info["name"] if device_info else None),
                            "suggested_name": device_suggested_name,
                            "needs_rename": device_info and device_info["name"] != device_suggested_name,
                            "manufacturer": (device_info.get("manufacturer", "") if device_info else None),
                            "model": (device_info.get("model", "") if device_info else None),
                            "has_area": has_real_area,
                        }
                        if device_info
                        else None
                    ),
                    "entities": [],
                }
            devices_map[device_key]["entities"].append(entity_change)

        # Convert to list for frontend
        changes = []
        for device_key, device_data in devices_map.items():
            # Filter entities based on settings
            filtered_entities = device_data["entities"]

            # Apply "only changes" filter
            if only_changes:
                filtered_entities = [e for e in filtered_entities if e["needs_rename"]]

            # Skip device groups with no visible entities
            if filtered_entities:
                changes.append(
                    {
                        "device": device_data["device"],
                        "entities": sorted(
                            filtered_entities,
                            key=lambda x: (not x["needs_rename"], x["old_id"]),
                        ),
                    }
                )

        # Sort devices: first with devices, then without
        changes.sort(
            key=lambda x: (
                x["device"] is None,
                x["device"]["current_name"] if x["device"] else "",
            )
        )

        # Debug logging
        logger.info(f"Preview for {area_name}/{domain}: {len(changes)} device groups")
        for i, change in enumerate(changes):
            device_name = change["device"]["current_name"] if change["device"] else "No device"
            logger.info(f"  Group {i}: {device_name} with {len(change['entities'])} entities")

        # Save for execute
        preview_id = f"{area_name}_{domain}"
        renamer_state["proposed_changes"][preview_id] = {
            "area": area_name,
            "domain": domain,
            "changes": changes,
            "mapping": mapping,
        }

        # Berechne Statistiken
        total_entities = sum(len(device_group["entities"]) for device_group in changes)
        need_rename = sum(
            1 for device_group in changes for entity in device_group["entities"] if entity["needs_rename"]
        )

        return jsonify(
            {
                "preview_id": preview_id,
                "changes": changes,
                "total": total_entities,
                "need_rename": need_rename,
            }
        )

    except Exception as e:
        logger.error(f"Error in _preview_changes_async: {str(e)}", exc_info=True)
        return jsonify({"error": str(e)}), 500

    finally:
        await ws.disconnect()


def execute_changes():
    """Führe ausgewählte Änderungen durch"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_execute_changes_async())
    finally:
        loop.close()


async def _execute_changes_async():
    """Async implementation of execute_changes"""
    data = request.json
    preview_id = data.get("preview_id")
    selected_entities = data.get("selected_entities", [])
    selected_devices = data.get("selected_devices", [])

    if not preview_id or preview_id not in renamer_state["proposed_changes"]:
        return jsonify({"error": "Ungültige Preview ID"}), 400

    proposed = renamer_state["proposed_changes"][preview_id]
    full_mapping = proposed["mapping"]

    # Filter only selected entities
    selected_mapping = {
        old_id: (new_id, name) for old_id, (new_id, name) in full_mapping.items() if old_id in selected_entities
    }

    if not selected_mapping and not selected_devices:
        return jsonify({"error": "Keine Entities oder Geräte ausgewählt"}), 400

    # Execute renaming
    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    results = {
        "success": [],
        "failed": [],
        "skipped": [],
        "dependency_warnings": [],
        "dashboard_manual_updates": [],
        "device_success": [],
        "device_failed": [],
    }

    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()

    try:
        entity_registry = EntityRegistry(ws)
        device_registry = DeviceRegistry(ws)

        # Dependency Updater nutzt REST API
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        dependency_updater = DependencyUpdater(base_url, token)
        reference_updater = ReferenceUpdater(dependency_updater, LovelaceUpdater(ws))

        # Pre-fetch states once for all dependency updates (performance optimization)
        logger.info("Pre-fetching states for dependency updates...")
        cached_states = await dependency_updater.get_states()
        logger.info(f"Cached {len(cached_states)} states")

        # Get states for entity generation
        client = await init_client()
        states = await client.get_states()

        # Process devices first
        for device_data in selected_devices:
            device_id = device_data["device_id"]
            new_device_name = device_data["new_name"]
            device_entities = device_data["entities"]

            try:
                logger.info(f"Renaming device {device_id} to {new_device_name}")
                success = await device_registry.rename_device(device_id, new_device_name)

                if success:
                    # Z2M-friendly_name angleichen (nur Z2M-Geräte, nicht fatal)
                    z2m_sync = await _sync_z2m_name(device_registry, device_id, new_device_name)
                    results["device_success"].append(
                        {
                            "device_id": device_id,
                            "new_name": new_device_name,
                            "message": f"Gerät erfolgreich umbenannt zu: {new_device_name}",
                            "z2m_synced": z2m_sync.get("synced"),
                            "z2m_failed": (
                                z2m_sync.get("error")
                                if z2m_sync.get("supported") and not z2m_sync.get("synced")
                                else None
                            ),
                        }
                    )

                    # Only rename entities that were explicitly selected
                    # Don't automatically rename all device entities when only device is selected
                    await renamer_state["restructurer"].load_structure(ws)

                    for entity_id in device_entities:
                        # Skip entities that weren't explicitly selected
                        if entity_id not in selected_entities:
                            logger.info(f"Skipping entity {entity_id} - not explicitly selected")
                            continue

                        # Hole Entity Info aus states
                        entity_state = next((s for s in states if s["entity_id"] == entity_id), None)
                        if entity_state:
                            # Generiere neuen Namen basierend auf aktuellem Device Namen
                            new_entity_id, new_friendly_name = renamer_state["restructurer"].generate_new_entity_id(
                                entity_id, entity_state
                            )

                        if entity_id != new_entity_id:
                            try:
                                # Check if entity is disabled and if we should enable it
                                entity_reg = renamer_state["restructurer"].entities.get(entity_id, {})
                                is_disabled = entity_reg.get("disabled_by") is not None
                                should_enable = (
                                    is_disabled and os.getenv("ENABLE_DISABLED_ENTITIES", "false").lower() == "true"
                                )

                                # Rename entity and enable if needed
                                await entity_registry.rename_entity(
                                    entity_id, new_entity_id, new_friendly_name, enable=should_enable
                                )

                                if should_enable:
                                    logger.info(f"Enabled and renamed disabled entity: {entity_id} -> {new_entity_id}")

                                # Update dependencies
                                reference_results = await reference_updater.update_all(
                                    entity_id, new_entity_id, cached_states
                                )
                                results["dashboard_manual_updates"].extend(reference_results["dashboards"]["manual"])

                                results["success"].append(
                                    {
                                        "old_id": entity_id,
                                        "new_id": new_entity_id,
                                        "message": "Entity erfolgreich umbenannt (durch Gerät)",
                                    }
                                )

                            except Exception as e:
                                logger.error(f"Fehler beim Umbenennen der Entity {entity_id}: {e}")
                                results["failed"].append({"entity_id": entity_id, "error": str(e)})
                else:
                    results["device_failed"].append(
                        {
                            "device_id": device_id,
                            "error": "Fehler beim Umbenennen des Geräts in Home Assistant",
                        }
                    )

            except Exception as e:
                logger.error(f"Fehler beim Device {device_id}: {e}")
                results["device_failed"].append({"device_id": device_id, "error": str(e)})

        # Verarbeite einzelne Entities
        for old_id, (new_id, friendly_name) in selected_mapping.items():
            try:
                # Recalculate the entity name to ensure overrides are applied
                current_state = next((s for s in states if s["entity_id"] == old_id), {})
                if current_state:
                    # Use restructurer to get the current naming with overrides
                    recalculated_new_id, recalculated_friendly_name = renamer_state[
                        "restructurer"
                    ].generate_new_entity_id(old_id, current_state)
                    # Use the recalculated names instead of the preview mapping
                    new_id = recalculated_new_id
                    friendly_name = recalculated_friendly_name
                    logger.info(f"Recalculated entity: {old_id} -> {new_id}, friendly_name: {friendly_name}")
                else:
                    logger.info(f"Processing entity: {old_id} -> {new_id}, friendly_name: {friendly_name}")

                # Check if entity ID or friendly name needs to be changed
                entity_reg = renamer_state["restructurer"].entities.get(old_id, {})
                current_friendly_name = _effective_registry_name(entity_reg)

                needs_id_change = old_id != new_id
                needs_friendly_name_change = current_friendly_name != friendly_name

                if needs_id_change or needs_friendly_name_change:
                    # Check if entity is disabled and if we should enable it
                    entity_reg = renamer_state["restructurer"].entities.get(old_id, {})
                    disabled_by_value = entity_reg.get("disabled_by")
                    is_disabled = disabled_by_value is not None
                    should_enable = is_disabled and os.getenv("ENABLE_DISABLED_ENTITIES", "false").lower() == "true"

                    # Umbenennen (Entity ID und/oder Friendly Name)
                    logger.info(
                        f"Updating entity: ID change={needs_id_change}, Name change={needs_friendly_name_change}, "
                        f"is_disabled={is_disabled}, disabled_by={disabled_by_value}, should_enable={should_enable}"
                    )

                    if needs_id_change:
                        # Rename entity and enable if needed in a single operation
                        await entity_registry.rename_entity(old_id, new_id, friendly_name, enable=should_enable)
                        if should_enable:
                            logger.info(f"Enabled and renamed disabled entity: {old_id} -> {new_id}")
                    else:
                        # Only change friendly name
                        if should_enable:
                            # Enable and update name in one operation
                            await entity_registry.update_entity(old_id, name=friendly_name, enable=True)
                            logger.info(f"Enabled entity and updated friendly name: {old_id}")
                        else:
                            await entity_registry.update_entity(old_id, name=friendly_name)

                    # Update dependencies only on ID change
                    if needs_id_change:
                        try:
                            logger.info(f"Updating references for: {old_id} -> {new_id}")
                            reference_results = await reference_updater.update_all(old_id, new_id, cached_states)
                            dep_results = reference_results["dependencies"]

                            # Erstelle Success Entry
                            success_entry = {
                                "old_id": old_id,
                                "new_id": new_id,
                                "message": "Erfolgreich umbenannt",
                            }

                            # Add dependency updates if available
                            if dep_results["total_success"] > 0:
                                success_entry["dependency_updates"] = {
                                    "scenes": len(dep_results["scenes"]["success"]),
                                    "scripts": len(dep_results["scripts"]["success"]),
                                    "automations": len(dep_results["automations"]["success"]),
                                    "total": dep_results["total_success"],
                                }

                            success_entry["dashboards_updated"] = reference_results["dashboards"]["updated"]
                            results["dashboard_manual_updates"].extend(reference_results["dashboards"]["manual"])

                            results["success"].append(success_entry)

                            # Warne bei fehlgeschlagenen Dependencies
                            if dep_results["total_failed"] > 0:
                                failed_items = []
                                failed_items.extend(dep_results["scenes"]["failed"])
                                failed_items.extend(dep_results["scripts"]["failed"])
                                failed_items.extend(dep_results["automations"]["failed"])

                                results["dependency_warnings"].append(
                                    {
                                        "entity_id": new_id,
                                        "warning": f"Einige Dependencies konnten nicht aktualisiert werden: {', '.join(failed_items)}",
                                    }
                                )

                        except Exception as e:
                            logger.error(
                                f"Fehler beim Update der Dependencies: {e}",
                                exc_info=True,
                            )
                            results["dependency_warnings"].append(
                                {
                                    "entity_id": new_id,
                                    "warning": f"Dependencies konnten nicht automatisch aktualisiert werden: {str(e)}",
                                }
                            )
                    else:
                        # Only friendly name changed
                        results["success"].append(
                            {
                                "old_id": old_id,
                                "new_id": old_id,  # ID bleibt gleich
                                "message": f"Friendly Name aktualisiert zu: {friendly_name}",
                            }
                        )
                else:
                    # Keine Änderung nötig
                    results["skipped"].append(
                        {
                            "entity_id": old_id,
                            "message": "Bereits korrekt benannt",
                        }
                    )

            except Exception as e:
                results["failed"].append({"entity_id": old_id, "error": str(e)})

    finally:
        await ws.disconnect()

    # Delete preview
    del renamer_state["proposed_changes"][preview_id]

    # Invalidate broken references cache after changes
    invalidate_reference_checker_cache()

    return jsonify(results)


@app.route("/api/execute_direct", methods=["POST"])
def execute_direct():
    """Enqueue a batch entity rename as a background job and return the job.

    Applying many renames can exceed the Ingress timeout, so the whole batch is
    handed to the worker and the frontend polls the returned job. The entities
    payload is read here in the request thread (no request context in the worker).
    """
    data = request.json or {}
    entities, validation_error = _validate_entity_rename_batch(data.get("entities"))
    if validation_error:
        return jsonify({"error": validation_error}), 400

    job = new_job("execute_direct", {"entities": entities}, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


def _validate_entity_rename_batch(raw_entities: Any) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Validate and normalize a direct entity-rename payload."""
    if not isinstance(raw_entities, list) or not raw_entities:
        return [], "No entities selected"
    if len(raw_entities) > MAX_BATCH_ENTITY_RENAMES:
        return [], f"A batch may contain at most {MAX_BATCH_ENTITY_RENAMES} entities"

    normalized = []
    old_ids: set[str] = set()
    target_ids: set[str] = set()
    for index, item in enumerate(raw_entities):
        if not isinstance(item, dict):
            return [], f"Entity rename at index {index} must be an object"
        old_id = sanitize_entity_id(item.get("old_id"))
        new_id = sanitize_entity_id(item.get("new_id"))
        if not old_id or not new_id:
            return [], f"Entity rename at index {index} has an invalid old_id or new_id"
        if "new_name" not in item:
            return [], f"Entity rename at index {index} is missing new_name"
        if old_id in old_ids:
            return [], f"Entity {old_id} appears more than once"
        if new_id in target_ids:
            return [], f"Target entity ID {new_id} appears more than once"

        raw_name = item.get("new_name")
        if raw_name is not None and not isinstance(raw_name, str):
            return [], f"Entity rename at index {index} has an invalid new_name"
        normalized.append(
            {
                "old_id": old_id,
                "new_id": new_id,
                "new_name": None if raw_name is None else sanitize_name(raw_name),
            }
        )
        old_ids.add(old_id)
        target_ids.add(new_id)
    return normalized, None


async def execute_direct_handler(job, ctx):
    """Apply a batch of entity renames, reporting progress per entity.

    Runs inside the worker (serial, off the request path). Renames each entity
    (id + friendly name), enables disabled ones when configured, and rewrites
    references in automations, scenes, scripts, and storage dashboards. YAML
    dashboard references are returned for manual editing.
    """
    entities = job["payload"]["entities"]

    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    results = {
        "success": [],
        "failed": [],
        "skipped": [],
        "dependency_warnings": [],
        "dashboard_manual_updates": [],
        "action_required": [],
    }

    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()

    try:
        entity_registry = EntityRegistry(ws)
        dependency_updater = DependencyUpdater(base_url, token)
        reference_updater = ReferenceUpdater(dependency_updater, LovelaceUpdater(ws))

        # Pre-fetch states once for all dependency updates (performance optimization)
        logger.info("Pre-fetching states for dependency updates...")
        cached_states = await dependency_updater.get_states()
        logger.info(f"Cached {len(cached_states)} states")

        total = len(entities)
        ctx.progress(0, total)
        dashboard_renames = []

        for index, entity_data in enumerate(entities):
            old_id = entity_data.get("old_id")
            new_id = entity_data.get("new_id")
            friendly_name = entity_data.get("new_name")

            if not old_id or not new_id:
                results["failed"].append({"entity_id": old_id, "error": "Missing old_id or new_id"})
                ctx.progress(index + 1, total, current=old_id or "")
                continue

            try:
                # Check if entity is disabled and if we should enable it
                entity_reg = renamer_state["restructurer"].entities.get(old_id, {})
                current_name = entity_reg.get("name")
                if current_name is None:
                    current_name = entity_reg.get("original_name")

                # Skip only if BOTH ID and name are unchanged
                id_unchanged = old_id == new_id
                name_unchanged = _entity_registry_name_matches(entity_reg, friendly_name)
                if id_unchanged and name_unchanged:
                    results["skipped"].append({"entity_id": old_id, "reason": "No change needed"})
                    ctx.progress(index + 1, total, current=old_id)
                    continue

                # Log what's changing
                if id_unchanged:
                    logger.info(f"Name-only change for {old_id}: '{current_name}' -> '{friendly_name}'")
                else:
                    logger.info(f"ID change: {old_id} -> {new_id}, name: '{friendly_name}'")

                is_disabled = entity_reg.get("disabled_by") is not None
                should_enable = is_disabled and os.getenv("ENABLE_DISABLED_ENTITIES", "false").lower() == "true"

                # Rename entity
                await entity_registry.rename_entity(
                    old_id,
                    None if id_unchanged else new_id,
                    friendly_name,
                    enable=should_enable,
                )

                # Once HA accepts the entity ID change, its dashboard rewrite
                # must no longer depend on automation/script update requests.
                if not id_unchanged:
                    dashboard_renames.append((old_id, new_id))

                if should_enable:
                    logger.info(f"Enabled and renamed disabled entity: {old_id} -> {new_id}")

                results["success"].append(
                    {
                        "old_id": old_id,
                        "new_id": new_id,
                        "message": f"Entity renamed successfully: {old_id} -> {new_id}",
                    }
                )
                logger.info(f"Successfully renamed: {old_id} -> {new_id}")
                ctx.log("RENAME", f"{old_id} -> {new_id}")

            except Exception as e:
                logger.error(f"Error renaming entity {old_id}: {e}")
                results["failed"].append({"entity_id": old_id, "error": str(e)})
                ctx.log("ERROR", f"{old_id}: {e}")

            ctx.progress(index + 1, total, current=old_id)

        # Registry IDs changed; script config keys come from the fresh registry.
        if dashboard_renames:
            await renamer_state["restructurer"].load_structure(ws)
        references = await _update_entity_references(
            dependency_updater, reference_updater, dashboard_renames, cached_states, ctx
        )
        if references["dependency_errors"]:
            results["dependency_warnings"].append(
                {"rename_pairs": dashboard_renames, "errors": references["dependency_errors"]}
            )
        results["dashboards_updated"] = references["dashboards_updated"]
        results["dashboard_manual_updates"].extend(references["dashboard_manual_updates"])
        results["action_required"] = references["action_required"]

    finally:
        await ws.disconnect()

    # Invalidate broken references cache after changes
    invalidate_reference_checker_cache()

    results["message"] = f"{len(results['success'])} entities renamed" + _action_summary(results["action_required"])
    return results


renamer_state["worker"].register("execute_direct", execute_direct_handler)


@app.route("/api/stats")
def get_stats():
    """Hole Statistiken über alle Entities"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_stats_async())
    finally:
        loop.close()


async def _get_stats_async():
    """Async implementation of get_stats"""
    client = await init_client()
    states = await client.get_states()

    stats = {
        "total_entities": len(states),
        "domains": {},
        "areas": len(renamer_state.get("areas", {})),
    }

    for state in states:
        domain = state["entity_id"].split(".")[0]
        stats["domains"][domain] = stats["domains"].get(domain, 0) + 1

    return jsonify(stats)


@app.route("/api/dependencies/<entity_id>")
def get_dependencies(entity_id):
    """Hole Dependencies für eine Entity"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_dependencies_async(entity_id))
    finally:
        loop.close()


async def _get_dependencies_async(entity_id):
    """Async implementation of get_dependencies"""
    dependencies = {}
    logger.info(f"Suche Dependencies für: {entity_id}")

    try:
        client = await init_client()
        # Hole alle States um Scenes zu finden
        states = await client.get_states()

        # Suche in Scenes
        scene_refs = []
        for state in states:
            if state["entity_id"].startswith("scene."):
                # Scene Entities sind in den Attributes
                scene_entities = state.get("attributes", {}).get("entity_id", [])
                if isinstance(scene_entities, list) and entity_id in scene_entities:
                    scene_refs.append(state["entity_id"])

        if scene_refs:
            dependencies["Scenes"] = scene_refs

        # Suche in Gruppen
        group_refs = []
        for state in states:
            if state["entity_id"].startswith("group."):
                group_entities = state.get("attributes", {}).get("entity_id", [])
                if isinstance(group_entities, list) and entity_id in group_entities:
                    group_refs.append(state["entity_id"])

        if group_refs:
            dependencies["Groups"] = group_refs

        # Suche in Scripts
        script_refs = []
        for state in states:
            if state["entity_id"].startswith("script."):
                # Check if entity is used in the script
                state_str = json.dumps(state.get("attributes", {}))
                if entity_id in state_str:
                    script_refs.append(state["entity_id"])

        if script_refs:
            dependencies["Scripts"] = script_refs

        # Suche in Automations
        automation_refs = []
        logger.info(f"Suche Automations die {entity_id} verwenden...")

        # Filtere alle Automation States
        automation_states = [s for s in states if s["entity_id"].startswith("automation.")]
        logger.info(f"Gefunden: {len(automation_states)} Automations")

        # Check each automation
        for i, automation_state in enumerate(automation_states):
            automation_entity_id = automation_state["entity_id"]
            automation_name = automation_state.get("attributes", {}).get("friendly_name", automation_entity_id)

            logger.debug(f"Prüfe Automation {i+1}/{len(automation_states)}: {automation_name}")

            # Check the automation attributes
            attributes = automation_state.get("attributes", {})

            # Log die ersten paar Automations komplett
            if i < 3:
                logger.debug(f"Automation {automation_name} attributes keys: {list(attributes.keys())}")

            # Suche in den gesamten Attributes (inkl. last_triggered, etc.)
            attributes_str = json.dumps(attributes)

            # Log wenn "Diele" im Namen ist
            if "diele" in automation_name.lower():
                logger.info(f"Automation mit 'Diele' im Namen: {automation_name}")
                logger.debug(f"Attributes (erste 500 Zeichen): {attributes_str[:500]}")

            # Check if the entity is mentioned in the attributes
            if entity_id in attributes_str:
                logger.info(f"Entity {entity_id} gefunden in Automation: {automation_name}")
                automation_refs.append(automation_entity_id)

            # Special handling for blueprint-based automations
            # Diese haben oft ihre Entity-Referenzen in den "variables" oder "use_blueprint" Feldern
            if "use_blueprint" in attributes:
                blueprint_data = attributes.get("use_blueprint", {})
                blueprint_str = json.dumps(blueprint_data)
                logger.debug(f"Blueprint-Automation gefunden: {automation_name}")
                if entity_id in blueprint_str:
                    logger.info(f"Entity {entity_id} gefunden in Blueprint-Automation: {automation_name}")
                    if automation_entity_id not in automation_refs:
                        automation_refs.append(automation_entity_id)

        # If no automations were found via states, get the configurations via REST API
        if not automation_refs:
            logger.info("Versuche Automation-Konfigurationen über REST API zu laden...")
            try:
                base_url = os.getenv("HA_URL")
                token = os.getenv("HA_TOKEN")
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                }

                # Gehe durch alle gefundenen Automations und hole ihre Configs
                for automation_state in automation_states:
                    automation_id = automation_state.get("attributes", {}).get("id")
                    automation_name = automation_state.get("attributes", {}).get(
                        "friendly_name", automation_state["entity_id"]
                    )

                    if automation_id:
                        # Get the automation config via REST API
                        config_url = f"{base_url}/api/config/automation/config/{automation_id}"

                        async with ha_client_session() as session:
                            async with session.get(config_url, headers=headers) as response:
                                if response.status == 200:
                                    config = await response.json()
                                    config_str = json.dumps(config)

                                    # Debug for Diele automation
                                    if "diele" in automation_name.lower():
                                        logger.debug(f"Config für {automation_name}: {config_str[:500]}...")

                                    if entity_id in config_str:
                                        logger.info(f"Entity {entity_id} gefunden in Automation: {automation_name}")
                                        automation_refs.append(automation_state["entity_id"])
                                else:
                                    logger.warning(
                                        f"Fehler beim Abrufen der Config für {automation_name}: {response.status}"
                                    )

            except Exception as e:
                logger.error(f"Fehler beim Laden der Automation-Configs über REST API: {e}")

        if automation_refs:
            dependencies["Automations"] = automation_refs
        else:
            logger.info(f"Keine Automations gefunden die {entity_id} verwenden")

    except Exception as e:
        logger.error(f"Fehler beim Laden der Dependencies: {e}")
        dependencies = {"error": str(e)}

    return jsonify(dependencies)


# Global reference checker instance (cached)
_reference_checker: Optional[ReferenceChecker] = None


def get_reference_checker() -> ReferenceChecker:
    """Get or create the reference checker instance."""
    global _reference_checker
    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    if _reference_checker is None:
        _reference_checker = ReferenceChecker(base_url, token)
    return _reference_checker


def invalidate_reference_checker_cache():
    """Invalidate the reference checker cache."""
    if _reference_checker is not None:
        _reference_checker.invalidate_cache()


@app.route("/api/broken_references")
def get_broken_references():
    """Hole alle broken references (verwaiste Entity-Referenzen)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_broken_references_async())
    finally:
        loop.close()


async def _get_broken_references_async():
    """Async implementation of get_broken_references."""
    force_refresh = request.args.get("refresh", "false").lower() == "true"

    try:
        checker = get_reference_checker()

        # Get entity registry from restructurer if available (for area_id lookup)
        entity_registry = None
        if renamer_state.get("restructurer") and renamer_state["restructurer"].entities:
            entity_registry = renamer_state["restructurer"].entities

        broken = await checker.scan_all_references(use_cache=not force_refresh, entity_registry=entity_registry)

        return jsonify(
            {
                "broken": [ref.to_dict() for ref in broken],
                "total_broken": len(broken),
                "cached": not force_refresh and checker._broken_refs_cache is not None,
            }
        )
    except Exception as e:
        logger.error(f"Error scanning broken references: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/suggestions/<path:missing_entity_id>")
def get_suggestions(missing_entity_id):
    """Hole Ersatz-Vorschläge für eine fehlende Entity."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_suggestions_async(missing_entity_id))
    finally:
        loop.close()


async def _get_suggestions_async(missing_entity_id):
    """Async implementation of get_suggestions."""
    try:
        checker = get_reference_checker()
        suggestions = await checker.get_suggestions(missing_entity_id)

        return jsonify({"suggestions": [sug.to_dict() for sug in suggestions], "missing_entity_id": missing_entity_id})
    except Exception as e:
        logger.error(f"Error getting suggestions for {missing_entity_id}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/fix_reference", methods=["POST"])
def fix_reference():
    """Ersetze eine Entity-Referenz in einer Config."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_fix_reference_async())
    finally:
        loop.close()


async def _fix_reference_async():
    """Async implementation of fix_reference.

    Fixes ALL broken references with the same missing_entity_id, not just one.
    This way, when user maps entity A -> B, it applies everywhere.
    """
    data = request.json
    is_valid, error = validate_json_input(data, ["old_entity_id", "new_entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    old_entity_id = sanitize_entity_id(data.get("old_entity_id"))
    new_entity_id = sanitize_entity_id(data.get("new_entity_id"))

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")

        logger.info(f"Fixing ALL references: {old_entity_id} -> {new_entity_id}")

        # Get all broken references to find all configs with this missing entity
        checker = get_reference_checker()
        broken_refs = await checker.scan_all_references(use_cache=True)

        # Filter to only those with matching missing_entity_id
        refs_to_fix = [r for r in broken_refs if r.missing_entity_id == old_entity_id]
        logger.info(f"Found {len(refs_to_fix)} references to fix for {old_entity_id}")

        if not refs_to_fix:
            return jsonify({"success": False, "error": f"No broken references found for {old_entity_id}"}), 404

        # Use dependency updater to replace the references
        updater = DependencyUpdater(base_url, token)
        states = await updater.get_states()

        # Build lookup for numeric IDs
        state_lookup = {s["entity_id"]: s for s in states}

        results = {"fixed": [], "failed": []}

        for ref in refs_to_fix:
            success = False
            config_id = ref.config_id

            if ref.config_type == "automation":
                state = state_lookup.get(config_id)
                if state:
                    numeric_id = state.get("attributes", {}).get("id")
                    if numeric_id:
                        success = await updater.update_automation_entities(
                            config_id, numeric_id, old_entity_id, new_entity_id
                        )

            elif ref.config_type == "scene":
                state = state_lookup.get(config_id)
                if state:
                    numeric_id = state.get("attributes", {}).get("id")
                    if numeric_id:
                        success = await updater.update_scene_entities(
                            config_id, numeric_id, old_entity_id, new_entity_id
                        )

            elif ref.config_type == "script":
                success = await updater.update_script_entities(config_id, old_entity_id, new_entity_id)

            if success:
                results["fixed"].append(config_id)
                logger.info(f"Fixed {ref.config_type} {config_id}")
            else:
                results["failed"].append(config_id)
                logger.warning(f"Failed to fix {ref.config_type} {config_id}")

        # Invalidate cache after fixes
        invalidate_reference_checker_cache()

        total_fixed = len(results["fixed"])
        total_failed = len(results["failed"])
        logger.info(f"Fixed {total_fixed} references, {total_failed} failed")

        if total_fixed > 0:
            return jsonify(
                {
                    "success": True,
                    "old_entity_id": old_entity_id,
                    "new_entity_id": new_entity_id,
                    "fixed_count": total_fixed,
                    "failed_count": total_failed,
                    "fixed": results["fixed"],
                    "failed": results["failed"],
                }
            )
        else:
            return (
                jsonify({"success": False, "error": "Failed to update any references", "failed": results["failed"]}),
                500,
            )

    except Exception as e:
        logger.error(f"Error fixing reference: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/all_entities")
def get_all_entities():
    """Hole alle Entities für Autocomplete."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_all_entities_async())
    finally:
        loop.close()


async def _get_all_entities_async():
    """Async implementation of get_all_entities."""
    try:
        checker = get_reference_checker()
        entities = await checker.get_all_entities()

        return jsonify({"entities": entities, "total": len(entities)})
    except Exception as e:
        logger.error(f"Error getting all entities: {e}")
        return jsonify({"error": str(e)}), 500


def update_mapping():
    """Aktualisiert das Mapping für eine einzelne Entity"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_update_mapping_async())
    finally:
        loop.close()


async def _update_mapping_async():
    """Async implementation of update_mapping"""
    data = request.json
    is_valid, error = validate_json_input(data, ["preview_id", "old_id", "new_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    preview_id = sanitize_string(data.get("preview_id"), max_length=64)
    old_id = sanitize_entity_id(data.get("old_id"))
    new_id = sanitize_entity_id(data.get("new_id"))
    new_name = sanitize_name(data.get("new_name"))

    if not preview_id or not old_id or not new_id:
        return jsonify({"error": "Invalid preview_id, old_id or new_id"}), 400

    # Hole das gespeicherte Mapping
    if preview_id not in renamer_state["proposed_changes"]:
        return jsonify({"error": "Preview nicht gefunden"}), 404

    # Aktualisiere das Mapping
    proposed = renamer_state["proposed_changes"][preview_id]
    if old_id in proposed["mapping"]:
        proposed["mapping"][old_id] = (new_id, new_name)

        # Also update in the changes list for the UI
        for device_group in proposed["changes"]:
            for entity in device_group["entities"]:
                if entity["old_id"] == old_id:
                    entity["new_id"] = new_id
                    entity["new_name"] = new_name
                    entity["needs_rename"] = old_id != new_id
                    break

        logger.info(f"Updated mapping for {old_id} -> {new_id}")
        return jsonify({"success": True})
    else:
        return jsonify({"error": "Entity nicht im Mapping gefunden"}), 404


def set_entity_override():
    """Setze Entity Name Override"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_set_entity_override_async())
    finally:
        loop.close()


async def _set_entity_override_async():
    """Async implementation of set_entity_override"""
    data = request.json
    is_valid, error = validate_json_input(data, ["registry_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    registry_id = sanitize_registry_id(data.get("registry_id"))
    override_name = sanitize_name(data.get("override_name"))

    if not registry_id:
        return jsonify({"error": "Invalid registry ID"}), 400

    try:
        # Speichere Override
        if override_name:
            renamer_state["naming_overrides"].set_entity_override(registry_id, override_name)
        else:
            renamer_state["naming_overrides"].remove_entity_override(registry_id)

        # Finde die Entity ID basierend auf der Registry ID
        entity_id = None
        for eid, entity in renamer_state["restructurer"].entities.items():
            if entity.get("id") == registry_id:
                entity_id = eid
                break

        # Calculate the new entity ID and friendly name with the override
        new_id = None
        new_friendly_name = None

        if entity_id:
            # Get current entity state for proper calculation
            client = await init_client()
            states = await client.get_states()
            entity_state = next(
                (s for s in states if s["entity_id"] == entity_id), {"entity_id": entity_id, "attributes": {}}
            )

            # Calculate with current override
            new_id, new_friendly_name = renamer_state["restructurer"].generate_new_entity_id(entity_id, entity_state)

            if override_name:
                # Update the friendly name in Home Assistant
                base_url = os.getenv("HA_URL")
                token = os.getenv("HA_TOKEN")
                ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

                ws = HomeAssistantWebSocket(ws_url, token)
                await ws.connect()

                try:
                    entity_registry = EntityRegistry(ws)
                    # Update nur den Friendly Name, nicht die Entity ID
                    await entity_registry.update_entity(entity_id=entity_id, name=new_friendly_name)
                    logger.info(f"Entity {entity_id} Friendly Name aktualisiert zu: {new_friendly_name}")
                finally:
                    await ws.disconnect()

        return jsonify(
            {
                "success": True,
                "new_id": new_id,
                "new_friendly_name": new_friendly_name,
                "has_override": bool(override_name),
            }
        )
    except Exception as e:
        logger.error(f"Fehler beim Setzen des Entity Override: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/enable_entity", methods=["POST"])
def enable_entity():
    """Enable a disabled entity"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_enable_entity_async())
    finally:
        loop.close()


async def _enable_entity_async():
    """Async implementation of enable_entity"""
    data = request.json
    is_valid, error = validate_json_input(data, ["entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    entity_id = sanitize_entity_id(data.get("entity_id"))

    if not entity_id:
        return jsonify({"error": "Invalid entity ID"}), 400

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            entity_registry = EntityRegistry(ws)
            await entity_registry.update_entity(entity_id=entity_id, enable=True)
            logger.info(f"Enabled entity: {entity_id}")

            return jsonify({"success": True, "entity_id": entity_id})
        finally:
            await ws.disconnect()

    except Exception as e:
        error_msg = str(e)
        logger.error(f"Error enabling entity {entity_id}: {error_msg}")

        # Check if device is disabled
        if "Device is disabled" in error_msg:
            return (
                jsonify(
                    {
                        "error": "device_disabled",
                        "message": "Cannot enable entity because the device is disabled. Enable the device first.",
                    }
                ),
                400,
            )

        return jsonify({"error": error_msg}), 500


@app.route("/api/enable_all", methods=["POST"])
def enable_all():
    """Enqueue enabling a batch of disabled entities as a background job.

    Enabling many entities one WS call at a time can exceed the Ingress timeout,
    so the batch runs in the worker and the frontend polls the returned job.
    """
    data = request.json or {}
    entity_ids = [eid for eid in (sanitize_entity_id(x) for x in data.get("entity_ids", [])) if eid]
    if not entity_ids:
        return jsonify({"error": "No entities selected"}), 400

    job = new_job("enable_all", {"entity_ids": entity_ids}, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


async def enable_all_handler(job, ctx):
    """Enable a batch of disabled entities, reporting progress per entity."""
    entity_ids = job["payload"]["entity_ids"]

    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    enabled = []
    failed = []
    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()
    try:
        entity_registry = EntityRegistry(ws)
        total = len(entity_ids)
        ctx.progress(0, total)
        for index, entity_id in enumerate(entity_ids):
            try:
                await entity_registry.update_entity(entity_id=entity_id, enable=True)
                enabled.append(entity_id)
                logger.info(f"Enabled entity: {entity_id}")
                ctx.log("ENABLE", entity_id)
            except Exception as e:
                logger.error(f"Error enabling entity {entity_id}: {e}")
                failed.append({"entity_id": entity_id, "error": str(e)})
                ctx.log("ERROR", f"{entity_id}: {e}")
            ctx.progress(index + 1, total, current=entity_id)
    finally:
        await ws.disconnect()

    return {"enabled": enabled, "failed": failed, "message": f"{len(enabled)} entities enabled"}


renamer_state["worker"].register("enable_all", enable_all_handler)


@app.route("/api/enable_device", methods=["POST"])
def enable_device():
    """Enable a disabled device"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_enable_device_async())
    finally:
        loop.close()


async def _enable_device_async():
    """Async implementation of enable_device"""
    data = request.json
    is_valid, error = validate_json_input(data, ["device_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    device_id = sanitize_registry_id(data.get("device_id"))

    if not device_id:
        return jsonify({"error": "Invalid device ID"}), 400

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            device_registry = DeviceRegistry(ws)
            await device_registry.enable_device(device_id)
            logger.info(f"Enabled device: {device_id}")

            return jsonify({"success": True, "device_id": device_id})
        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error enabling device {device_id}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/assign_device_area", methods=["POST"])
def assign_device_area():
    """Assign a device to an area"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_assign_device_area_async())
    finally:
        loop.close()


async def _assign_device_area_async():
    """Async implementation of assign_device_area"""
    data = request.json
    is_valid, error = validate_json_input(data, ["device_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    device_id = sanitize_registry_id(data.get("device_id"))
    area_id = data.get("area_id")  # Can be None to remove area assignment

    if not device_id:
        return jsonify({"error": "Invalid device ID"}), 400

    # Sanitize area_id if provided
    if area_id:
        area_id = sanitize_registry_id(area_id)

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            device_registry = DeviceRegistry(ws)
            await device_registry.assign_area(device_id, area_id)
            logger.info(f"Assigned device {device_id} to area {area_id}")

            return jsonify({"success": True, "device_id": device_id, "area_id": area_id})
        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error assigning device {device_id} to area: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/rename_log", methods=["GET"])
def rename_log_lookup():
    """Resolve an entity_id against the rename audit log.

    Query parameter ``entity_id`` (the old / vanished id). Follows the rename
    chain forward and returns the current id plus the hop history, e.g.::

        GET /api/rename_log?entity_id=light.kitchen_old

        {
          "query": "light.kitchen_old",
          "found": true,
          "renamed": true,
          "current_entity_id": "light.kitchen_ceiling",
          "history": [ {"timestamp": ..., "old_entity_id": ...,
                        "new_entity_id": ..., "friendly_name": ...} ]
        }

    ``found`` is ``false`` when the id was never renamed (or is unknown).
    """
    entity_id = request.args.get("entity_id", "").strip()
    if not entity_id:
        return jsonify({"error": "Missing required query parameter: entity_id"}), 400

    rename_log = renamer_state["rename_log"]
    return jsonify(rename_log.search(entity_id))


@app.route("/api/api_token", methods=["GET"])
def api_token_status():
    """Return whether an external API token exists (never the token itself).

    Ingress-only: the access gate refuses direct (non-Ingress) requests here.
    """
    return jsonify(renamer_state["api_token_store"].status())


@app.route("/api/api_token", methods=["POST"])
def api_token_generate():
    """Generate (or replace) the external API token and return it once.

    The plaintext is shown only in this response; only its hash is stored, so it
    cannot be retrieved again. Ingress-only.
    """
    store = renamer_state["api_token_store"]
    token = store.generate()
    result = {"token": token}
    result.update(store.status())
    return jsonify(result)


@app.route("/api/api_token", methods=["DELETE"])
def api_token_revoke():
    """Revoke the external API token, disabling external access. Ingress-only."""
    renamer_state["api_token_store"].revoke()
    return jsonify(renamer_state["api_token_store"].status())


def _unfinished_job_for_entity(entity_id: str) -> Optional[dict[str, Any]]:
    """Return an unfinished job that will rename ``entity_id``, if any."""
    jobs = renamer_state["job_store"].list_unfinished()
    if not jobs:
        return None
    restructurer = renamer_state.get("restructurer")
    entity_info = restructurer.entities.get(entity_id, {}) if restructurer else {}
    own_device_id = entity_info.get("device_id")
    for job in jobs:
        if job.get("type") == "execute_direct":
            if any(item.get("old_id") == entity_id for item in job.get("payload", {}).get("entities", [])):
                return job
            continue
        for device_id in _job_device_ids(job):
            if device_id == own_device_id:
                return job
            # Device-less helpers are renamed with the device they wrap.
            if not own_device_id and restructurer and entity_id in _device_entity_scope(restructurer, device_id):
                return job
    return None


@app.route("/api/rename_entity", methods=["POST"])
def rename_entity():
    """Directly rename a single entity (entity_id and/or friendly_name)"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_rename_entity_async())
    finally:
        loop.close()


async def _rename_entity_async():
    """Async implementation of rename_entity"""
    data = request.json
    is_valid, error = validate_json_input(data, ["old_entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    old_entity_id = sanitize_entity_id(data.get("old_entity_id"))
    new_entity_id = sanitize_entity_id(data.get("new_entity_id")) if data.get("new_entity_id") else None
    has_friendly_name = "new_friendly_name" in data
    raw_friendly_name = data.get("new_friendly_name")
    new_friendly_name = None if raw_friendly_name is None else sanitize_name(raw_friendly_name)

    if not old_entity_id:
        return jsonify({"error": "Invalid old_entity_id"}), 400

    if not new_entity_id and not has_friendly_name:
        return jsonify({"error": "new_entity_id or new_friendly_name required"}), 400

    # This endpoint writes immediately, outside the serial job worker. Refuse
    # while a queued or running job is about to rename the same entity.
    busy_job = _unfinished_job_for_entity(old_entity_id)
    if busy_job:
        return (
            jsonify({"error": "A rename involving this entity is already in progress", "job_id": busy_job["job_id"]}),
            409,
        )

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            entity_registry = EntityRegistry(ws)

            # Check if anything actually needs to change
            id_changed = new_entity_id and old_entity_id != new_entity_id
            name_needs_update = has_friendly_name

            if not id_changed and not name_needs_update:
                return jsonify({"success": True, "skipped": True, "message": "No changes needed"})

            # Perform the rename
            result = await entity_registry.rename_entity(
                old_entity_id=old_entity_id,
                new_entity_id=new_entity_id if id_changed else None,
                friendly_name=new_friendly_name,
            )

            if result:
                logger.info(
                    f"Renamed entity: {old_entity_id} -> {new_entity_id or old_entity_id} ({new_friendly_name})"
                )

                response_data = {
                    "success": True,
                    "old_entity_id": old_entity_id,
                    "new_entity_id": new_entity_id or old_entity_id,
                    "new_friendly_name": new_friendly_name,
                }

                # Update all editable references if the entity ID changed.
                if id_changed:
                    try:
                        reference_updater = ReferenceUpdater(
                            DependencyUpdater(base_url, token),
                            LovelaceUpdater(ws),
                        )
                        dependency_updater = reference_updater.dependencies
                        await renamer_state["restructurer"].load_structure(ws)
                        references = await _update_entity_references(
                            dependency_updater,
                            reference_updater,
                            [(old_entity_id, new_entity_id)],
                            await dependency_updater.get_states(),
                            _NullJobContext(),
                        )
                        response_data["dependencies_checked"] = True
                        response_data["dependencies_updated"] = references["dependencies_updated"]
                        response_data["dependency_errors"] = references["dependency_errors"]
                        response_data["dashboards_updated"] = references["dashboards_updated"]
                        response_data["dashboard_manual_updates"] = references["dashboard_manual_updates"]
                        response_data["action_required"] = references["action_required"]
                    except Exception as dep_error:
                        logger.error(f"Error updating dependencies for {old_entity_id}: {dep_error}")
                        response_data["dependencies_checked"] = False
                        response_data["dependencies_error"] = str(dep_error)
                        response_data["action_required"] = [
                            {"kind": "error", "detail": f"References to {old_entity_id} were not updated: {dep_error}"}
                        ]
                else:
                    response_data["dependencies_checked"] = False
                    response_data["dependencies_reason"] = "entity_id_unchanged"

                # Invalidate broken references cache after rename
                invalidate_reference_checker_cache()

                return jsonify(response_data)
            else:
                return jsonify({"error": "Rename failed"}), 500

        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error renaming entity {old_entity_id}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/delete_entity", methods=["POST"])
def delete_entity():
    """Delete an orphaned entity from the registry."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_delete_entity_async())
    finally:
        loop.close()


async def _delete_entity_async():
    """Async implementation of delete_entity."""
    data = request.json
    is_valid, error = validate_json_input(data, ["entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    entity_id = sanitize_entity_id(data.get("entity_id"))

    if not entity_id:
        return jsonify({"error": "Invalid entity_id"}), 400

    logger.info(f"Deleting entity: {entity_id}")

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            entity_registry = EntityRegistry(ws)
            await entity_registry.remove_entity(entity_id)

            return jsonify({"success": True, "entity_id": entity_id, "message": f"Entity {entity_id} deleted"})

        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error deleting entity {entity_id}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/rename_device", methods=["POST"])
def rename_device():
    """Enqueue a device rename as a background job and return the job.

    Renaming a device cascades to all its entities, which can take long enough to
    exceed the Ingress/proxy timeout. Input is validated and sanitized here in the
    request thread (the worker thread has no request context); the work itself
    runs in the background worker and the frontend polls the returned job.
    """
    data = request.json
    is_valid, error = validate_json_input(data, ["device_id", "new_name"])
    if not is_valid:
        return jsonify({"error": error}), 400

    device_id = sanitize_registry_id(data.get("device_id"))
    new_name = sanitize_name(data.get("new_name"))

    if not device_id:
        return jsonify({"error": "Invalid device ID"}), 400

    if not new_name:
        return jsonify({"error": "Invalid device name"}), 400

    entity_suffixes, error = _validated_entity_suffixes(data.get("entity_suffixes"))
    if error:
        return jsonify({"error": error}), 400

    # Do not rename the same device twice concurrently.
    for existing in renamer_state["job_store"].list_unfinished():
        if device_id in _job_device_ids(existing):
            return (
                jsonify({"error": "A rename for this device is already in progress", "job_id": existing["job_id"]}),
                409,
            )

    payload: dict[str, Any] = {"device_id": device_id, "new_name": new_name, **_device_rename_flags(data)}
    if entity_suffixes:
        payload["entity_suffixes"] = entity_suffixes
    job = new_job("rename_device", payload, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


# Opt-in device-rename options. Only an explicit ``True`` enables one, so a
# stored payload never carries a falsy flag.
_DEVICE_RENAME_FLAGS = ("reset_entity_ids", "reset_device_name", "reset_entity_names")


def _device_rename_flags(item: dict[str, Any]) -> dict[str, bool]:
    """Return the enabled opt-in options of one device-rename request."""
    return {flag: True for flag in _DEVICE_RENAME_FLAGS if item.get(flag) is True}


def _validated_entity_suffixes(raw: Any) -> tuple[dict[str, str], Optional[str]]:
    """Validate explicit per-entity suffix edits sent with a device rename.

    The UI sends suffixes the user typed but did not apply yet, so the device
    job uses them instead of silently discarding them. ``""`` is a valid,
    intentionally empty suffix.
    """
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return {}, "entity_suffixes must be an object"
    if len(raw) > MAX_BATCH_ENTITY_RENAMES:
        return {}, f"At most {MAX_BATCH_ENTITY_RENAMES} entity suffixes are allowed"
    suffixes = {}
    for raw_entity_id, raw_suffix in raw.items():
        entity_id = sanitize_entity_id(raw_entity_id)
        if not entity_id or not isinstance(raw_suffix, str):
            return {}, f"Invalid entity suffix for {raw_entity_id}"
        suffixes[entity_id] = sanitize_name(raw_suffix)
    return suffixes, None


def _job_device_ids(job: dict[str, Any]) -> set[str]:
    """Return every device ID targeted by a device-rename job."""
    payload = job.get("payload", {})
    if job.get("type") == "rename_device":
        device_id = payload.get("device_id")
        return {device_id} if device_id else set()
    if job.get("type") == "rename_devices":
        return {item.get("device_id") for item in payload.get("devices", []) if item.get("device_id")}
    return set()


def _validated_device_renames(data: Any) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
    """Validate and sanitize a multi-device rename request."""
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        return None, "devices must be a list"
    if not data["devices"]:
        return None, "Select at least one device"

    devices = []
    seen = set()
    for item in data["devices"]:
        if not isinstance(item, dict):
            return None, "Each device rename must be an object"
        device_id = sanitize_registry_id(item.get("device_id"))
        flags = _device_rename_flags(item)
        # A name reset takes the integration's name, so the client's name is
        # only a display label there and may be omitted.
        new_name = sanitize_name(item.get("new_name"))
        if not device_id:
            return None, "Invalid device ID"
        if not new_name and not flags.get("reset_device_name"):
            return None, f"Invalid device name for {device_id}"
        if device_id in seen:
            return None, f"Device {device_id} appears more than once"
        entity_suffixes, error = _validated_entity_suffixes(item.get("entity_suffixes"))
        if error:
            return None, error
        seen.add(device_id)
        device = {"device_id": device_id, "new_name": new_name or "", **flags}
        if entity_suffixes:
            device["entity_suffixes"] = entity_suffixes
        devices.append(device)
    return devices, None


@app.route("/api/rename_devices", methods=["POST"])
def rename_devices() -> Any:
    """Enqueue several independent device renames as one background job."""
    devices, error = _validated_device_renames(request.json)
    if error:
        return jsonify({"error": error}), 400

    requested_ids = {item["device_id"] for item in devices}
    for existing in renamer_state["job_store"].list_unfinished():
        overlap = requested_ids & _job_device_ids(existing)
        if overlap:
            return (
                jsonify(
                    {
                        "error": "A rename for one or more selected devices is already in progress",
                        "device_ids": sorted(overlap),
                        "job_id": existing["job_id"],
                    }
                ),
                409,
            )

    job = new_job("rename_devices", {"devices": devices}, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


@app.route("/api/rename_devices/preview", methods=["POST"])
def preview_device_renames() -> Any:
    """Preview device renames with the same planner the rename worker runs.

    Each item carries ``device_id``, the edited ``base_name`` (the device name
    without hierarchy) and the optional reset flags and ``entity_suffixes``.
    The returned ``new_name`` is what the client submits to
    ``/api/rename_devices``.
    """
    data = request.json
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list) or not data["devices"]:
        return jsonify({"error": "devices must be a non-empty list"}), 400

    items = []
    for item in data["devices"]:
        if not isinstance(item, dict):
            return jsonify({"error": "Each device must be an object"}), 400
        device_id = sanitize_registry_id(item.get("device_id"))
        if not device_id:
            return jsonify({"error": "Invalid device ID"}), 400
        entity_suffixes, error = _validated_entity_suffixes(item.get("entity_suffixes"))
        if error:
            return jsonify({"error": error}), 400
        items.append(
            {
                "device_id": device_id,
                "base_name": sanitize_name(item.get("base_name")) or "",
                "entity_suffixes": entity_suffixes,
                **_device_rename_flags(item),
            }
        )

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_preview_device_renames_async(items))
    finally:
        loop.close()


async def _preview_device_renames_async(items: list[dict[str, Any]]) -> Any:
    """Fetch current states once and plan every requested device rename."""
    try:
        await init_client()
        restructurer = renamer_state["restructurer"]
        if not restructurer.devices:
            await load_areas_and_entities()
            restructurer = renamer_state["restructurer"]
        states = await DependencyUpdater(os.getenv("HA_URL"), os.getenv("HA_TOKEN")).get_states()
        mappings = _suffix_mappings()
        z2m_names = await _z2m_names()
        return jsonify(
            {"devices": [_preview_device_rename(restructurer, item, states, mappings, z2m_names) for item in items]}
        )
    except Exception as error:  # noqa: BLE001 - report the failure to the review dialog
        logger.exception("Device rename preview failed")
        return jsonify({"error": str(error)}), 500


def _preview_device_rename(
    restructurer: EntityRestructurer,
    item: dict[str, Any],
    states: list[dict[str, Any]],
    suffix_mappings: dict[str, str],
    z2m_names: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Plan one device rename without writing anything to Home Assistant.

    ``z2m_names`` maps Zigbee2MQTT IEEE addresses to their current names; Z2M
    devices then report the name the rename job will give them.
    """
    device_id = item["device_id"]
    device = restructurer.devices.get(device_id)
    if device is None:
        return {"device_id": device_id, "error": "Unknown device", "entities": []}

    current_name = device.get("name_by_user") or device.get("name") or device.get("model") or ""
    if item.get("reset_device_name"):
        new_name = device.get("name") or device.get("model") or ""
        device_changed = _device_has_visible_override(device)
        simulated = restructurer.with_device_name(device_id, None)
    else:
        new_name = restructurer.generate_device_name(device_id, item.get("base_name") or "")
        device_changed = current_name != new_name
        # The worker writes the new name and reloads before planning entities.
        simulated = restructurer.with_device_name(device_id, new_name) if device_changed else restructurer

    changes = _plan_device_entity_changes(
        simulated,
        device_id,
        states,
        _capture_device_entity_names(restructurer, device_id, states),
        _capture_device_user_names(restructurer, device_id),
        item.get("reset_entity_ids") is True,
        item.get("reset_entity_names") is True,
        item.get("entity_suffixes") or {},
        suffix_mappings,
        native_entity_names=_capture_native_entity_names(restructurer, device_id, states),
        derived_suffixes=_capture_derived_suffixes(restructurer, device_id, states),
    )
    entities = []
    for old_id, new_id, new_friendly_name in changes:
        entity_info = restructurer.entities[old_id]
        entities.append(
            {
                "old_id": old_id,
                "new_id": new_id,
                "old_name": _effective_registry_name(entity_info),
                "new_name": _effective_registry_name({**entity_info, "name": new_friendly_name}),
                "registry_id": entity_info.get("id"),
                # The worker's own skip test, so the preview lists exactly
                # the entities it will touch.
                "changed": new_id != old_id or not _entity_registry_name_matches(entity_info, new_friendly_name),
                "clears_override": new_friendly_name is None
                and not _entity_registry_name_matches(entity_info, None),
            }
        )
    result = {
        "device_id": device_id,
        "current_name": current_name,
        "new_name": new_name,
        "device_changed": device_changed,
        "entities": entities,
    }
    ieee = extract_z2m_ieee(device)
    if ieee and z2m_names and ieee in z2m_names:
        current_z2m = z2m_names[ieee]
        # Mirrors the job: no Z2M rename after a reset that falls back to the model.
        if item.get("reset_device_name") and not device.get("name"):
            new_z2m = current_z2m
        else:
            new_z2m = simulated.generate_integration_device_name(device_id, new_name)
        result["z2m"] = {"current_name": current_z2m, "new_name": new_z2m, "changed": new_z2m != current_z2m}
    return result


async def _z2m_names() -> dict[str, str]:
    """Return the cached Zigbee2MQTT names; empty without MQTT."""
    try:
        mqtt_bridge = await _ensure_mqtt_bridge()
        return await mqtt_bridge.get_z2m_names() if mqtt_bridge is not None else {}
    except Exception as error:  # noqa: BLE001 - Z2M must never block a preview
        logger.warning("Z2M name fetch failed: %s", error)
        return {}


def _user_suffix_mapping(mappings: dict[str, str], base_name: str, domain: str) -> Optional[str]:
    """Return the user's learned translation for an entity suffix, if any.

    Mirrors the UI's lookup so a device rename applies the same translations
    the entity list suggests: the base name (in space, underscore and hyphen
    spellings) first, an already translated name as itself, and the domain
    mapping only for an empty suffix or one that merely repeats the domain.
    """
    if not mappings:
        return None
    if base_name:
        lower = base_name.lower().strip()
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

        if any(normalize(value) == normalize(base_name) for value in mappings.values()):
            return base_name.strip()
        if lower != domain.lower():
            return None
    return mappings.get(domain.lower())


def _plan_device_entity_changes(
    restructurer: EntityRestructurer,
    device_id: str,
    states: list[dict[str, Any]],
    preserved_entity_names: Optional[dict[str, str]] = None,
    preserved_user_names: Optional[dict[str, str]] = None,
    reset_entity_ids: bool = False,
    reset_entity_names: bool = False,
    entity_suffixes: Optional[dict[str, str]] = None,
    suffix_mappings: Optional[dict[str, str]] = None,
    native_entity_names: Optional[dict[str, str]] = None,
    derived_suffixes: Optional[tuple[set[str], set[str]]] = None,
) -> list[tuple[str, str, Optional[str]]]:
    """Generate template-based entity changes for a renamed device.

    The entity suffix is chosen in this order: an explicit edit from the UI
    (``entity_suffixes``); on a reset, the integration's native name (translated
    through the user's learned ``suffix_mappings`` unless entity names are
    reset too); otherwise the suffix captured before the device changed, also
    translated through ``suffix_mappings``.

    With ``reset_entity_names`` every entity's registry name override is
    removed (``None``), so HA shows the integration-provided name again.

    ``native_entity_names`` must be captured before the device changes (see
    ``_capture_native_entity_names``): afterwards, current friendly names no
    longer start with the device name and cannot be stripped reliably. The
    same holds for ``derived_suffixes`` (``_capture_derived_suffixes``).
    """
    states_by_id = {state["entity_id"]: state for state in states}
    preserved_entity_names = preserved_entity_names or {}
    preserved_user_names = preserved_user_names or {}
    entity_suffixes = entity_suffixes or {}
    native_entity_names = native_entity_names or {}
    use_native_names = reset_entity_ids or reset_entity_names
    current_derived, native_derived = derived_suffixes or (set(), set())
    changes = []
    for entity_id in _device_entity_scope(restructurer, device_id):
        entity_info = restructurer.entities[entity_id]
        state = states_by_id.get(entity_id, {})
        # Helpers such as switch_as_x intentionally have no device of their
        # own. Generate their names with the source device context.
        device_kwargs = {} if entity_info.get("device_id") == device_id else {"device_id": device_id}

        explicit_edit = entity_id in entity_suffixes
        mapped = None
        if explicit_edit:
            suffix: Optional[str] = entity_suffixes[entity_id]
        elif use_native_names:
            suffix = native_entity_names.get(entity_id)
            if not reset_entity_names and suffix is not None:
                # Recreating IDs follows the user's naming setup, learned
                # translations included; a name reset goes back to the
                # integration's names on purpose.
                mapped = _user_suffix_mapping(suffix_mappings or {}, suffix, entity_id.partition(".")[0])
                if mapped is not None:
                    suffix = mapped
        else:
            suffix = preserved_entity_names.get(entity_id)
            if suffix is None:
                suffix = restructurer.build_naming_context(entity_id, state, **device_kwargs)["entity"]
            mapped = _user_suffix_mapping(suffix_mappings or {}, suffix, entity_id.partition(".")[0])
            if mapped is not None:
                suffix = mapped

        new_entity_id, new_friendly_name = restructurer.generate_new_entity_id(
            entity_id, state, suffix, **device_kwargs
        )
        derived = native_derived if use_native_names else current_derived
        if suffix and not explicit_edit and mapped is None and entity_id in derived:
            # A suffix without any name behind it comes from the old object ID
            # (or the entity type) and only keeps the ID distinct. It must not
            # become a registry name the entity never had.
            new_friendly_name = restructurer.generate_new_entity_id(entity_id, state, "", **device_kwargs)[1]
        if explicit_edit:
            pass  # The user's edit replaces any stored override.
        elif reset_entity_names:
            new_friendly_name = None
        elif not reset_entity_ids and entity_id in preserved_user_names:
            new_friendly_name = preserved_user_names[entity_id]
        changes.append((entity_id, new_entity_id, new_friendly_name))
    return changes


def _device_has_visible_override(device: dict[str, Any]) -> bool:
    """Return whether clearing ``name_by_user`` would change the device's name."""
    name_by_user = device.get("name_by_user")
    return name_by_user is not None and name_by_user != (device.get("name") or device.get("model") or "")


def _effective_registry_name(entity_info: dict[str, Any], fallback: str = "") -> str:
    """Return HA's effective entity name without treating ``""`` as missing."""
    user_name = entity_info.get("name")
    if user_name is not None:
        return user_name
    original_name = entity_info.get("original_name")
    return original_name if original_name is not None else fallback


def _entity_registry_name_matches(entity_info: dict[str, Any], desired_name: Optional[str]) -> bool:
    """Return whether HA already stores the requested entity-name state.

    ``None`` removes the user override and falls back to the integration name.
    An override identical to that name changes nothing visible, so it counts as
    already matching instead of listing a rename that leaves everything as is.
    ``""`` is an explicit blank override, used for a main entity with no
    entity-specific suffix. Those states are deliberately not equivalent.
    """
    user_name = entity_info.get("name")
    if desired_name is None:
        return user_name is None or user_name == entity_info.get("original_name")
    if user_name is not None:
        return desired_name == user_name
    if desired_name == "":
        # No override plus no integration name is already effectively blank;
        # do not create a pointless change that reappears after every reset.
        return not entity_info.get("original_name")
    return desired_name == _effective_registry_name(entity_info)


def _object_references_any(value: Any, references: set[str]) -> bool:
    """Return whether nested helper options point at a source entity."""
    if isinstance(value, str):
        return value in references
    if isinstance(value, dict):
        return any(_object_references_any(item, references) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_object_references_any(item, references) for item in value)
    return False


def _device_entity_scope(restructurer: EntityRestructurer, device_id: str) -> list[str]:
    """Return native and helper entities associated with one device."""
    entity_ids = {
        entity_id
        for entity_id, entity_info in restructurer.entities.items()
        if entity_info.get("device_id") == device_id
    }
    references = entity_ids | {
        entity_info.get("id")
        for entity_id, entity_info in restructurer.entities.items()
        if entity_id in entity_ids and entity_info.get("id")
    }

    # Helper chains are possible (a helper can wrap another helper), so keep
    # expanding until no entity options reference the current scope.
    changed = True
    while changed:
        changed = False
        for entity_id, entity_info in restructurer.entities.items():
            if entity_id in entity_ids or not _object_references_any(entity_info.get("options", {}), references):
                continue
            entity_ids.add(entity_id)
            references.add(entity_id)
            if entity_info.get("id"):
                references.add(entity_info["id"])
            changed = True

    # Preserve registry order so previews and rename jobs stay deterministic.
    return [entity_id for entity_id in restructurer.entities if entity_id in entity_ids]


def _capture_device_entity_names(
    restructurer: EntityRestructurer,
    device_id: str,
    states: list[dict[str, Any]],
) -> dict[str, str]:
    """Capture entity-specific names before changing their device name.

    A registry override is reduced to its entity-specific part, exactly as the
    hierarchy view shows it: older integrations and Entity Manager versions
    stored the complete "Area Device Entity" name there, which would otherwise
    end up inside the regenerated entity ID.
    """
    states_by_id = {state["entity_id"]: state for state in states}
    device = getattr(restructurer, "devices", {}).get(device_id, {})
    raw_device_name = device.get("name_by_user") or device.get("name") or device.get("model") or ""
    names = {}
    for entity_id in _device_entity_scope(restructurer, device_id):
        entity_info = restructurer.entities[entity_id]
        context_args = (entity_id, states_by_id.get(entity_id, {}))
        if entity_info.get("device_id") == device_id:
            context = restructurer.build_naming_context(*context_args)
        else:
            context = restructurer.build_naming_context(*context_args, device_id=device_id)
        user_name = entity_info.get("name")
        names[entity_id] = context["entity"]
        if user_name is not None:
            stripped = EntityRestructurer.strip_entity_hierarchy(
                user_name,
                (
                    raw_device_name,
                    context.get("floor", ""),
                    context.get("area", ""),
                    context.get("device", ""),
                    device.get("name") or "",
                    context.get("area_id", ""),
                    context.get("floor_id", ""),
                ),
            )
            # An override that is all hierarchy ("Area Device") on an entity
            # without a native name leaves it nameless: keep its derived suffix.
            if stripped or entity_info.get("original_name"):
                names[entity_id] = stripped
    return names


def _capture_native_entity_names(
    restructurer: EntityRestructurer,
    device_id: str,
    states: list[dict[str, Any]],
) -> dict[str, str]:
    """Capture the integration-provided entity suffixes for a reset.

    Must run while the registry still shows the current device name: HA's
    friendly names start with it, so that is the only name that strips them.
    User overrides are ignored, because a reset falls back to the native name.
    """
    scope = _device_entity_scope(restructurer, device_id)
    native = _native_restructurer(restructurer, scope)
    states_by_id = {state["entity_id"]: state for state in states}
    names = {}
    for entity_id in scope:
        state, device_kwargs = _native_context_args(restructurer, entity_id, device_id, states_by_id)
        names[entity_id] = native.build_naming_context(entity_id, state, **device_kwargs)["entity"]
    return names


def _native_context_args(
    restructurer: EntityRestructurer, entity_id: str, device_id: str, states_by_id: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the state and device kwargs for a context that ignores overrides.

    HA's friendly name shows the override, so it is dropped for an entity
    that has one: its native suffix then comes from the registry alone.
    """
    entity_info = restructurer.entities[entity_id]
    state = states_by_id.get(entity_id, {})
    if entity_info.get("name") is not None and not entity_info.get("original_name"):
        attributes = {key: value for key, value in state.get("attributes", {}).items() if key != "friendly_name"}
        state = {**state, "attributes": attributes}
    return state, {} if entity_info.get("device_id") == device_id else {"device_id": device_id}


def _native_restructurer(restructurer: EntityRestructurer, scope: list[str]) -> EntityRestructurer:
    """Return a shallow restructurer copy without user names in ``scope``."""
    native = copy.copy(restructurer)
    native.entities = {
        **restructurer.entities,
        **{entity_id: {**restructurer.entities[entity_id], "name": None} for entity_id in scope},
    }
    return native


def _capture_derived_suffixes(
    restructurer: EntityRestructurer,
    device_id: str,
    states: list[dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """Return the entities whose suffix is derived, not a name: (current, native).

    Such a suffix (the rest of the old object ID, or the entity type) only
    keeps the ID distinct. Captured before the device changes, like names.
    """
    scope = _device_entity_scope(restructurer, device_id)
    native = _native_restructurer(restructurer, scope)
    states_by_id = {state["entity_id"]: state for state in states}
    current, native_derived = set(), set()
    for entity_id in scope:
        entity_info = restructurer.entities[entity_id]
        device_kwargs = {} if entity_info.get("device_id") == device_id else {"device_id": device_id}
        state = states_by_id.get(entity_id, {})
        if restructurer.entity_name_is_fallback(entity_id, state, **device_kwargs):
            current.add(entity_id)
        native_state, native_kwargs = _native_context_args(restructurer, entity_id, device_id, states_by_id)
        if native.entity_name_is_fallback(entity_id, native_state, **native_kwargs):
            native_derived.add(entity_id)
    return current, native_derived


def _capture_device_user_names(restructurer: EntityRestructurer, device_id: str) -> dict[str, str]:
    """Capture explicit HA entity-name overrides so device renames preserve them."""
    return {
        entity_id: entity_info["name"]
        for entity_id in _device_entity_scope(restructurer, device_id)
        if (entity_info := restructurer.entities[entity_id]).get("name") is not None
    }


def _script_config_ids(restructurer: EntityRestructurer) -> dict[str, str]:
    """Map script entity IDs to their config keys (the registry unique_id)."""
    return {
        entity_id: entity_info["unique_id"]
        for entity_id, entity_info in getattr(restructurer, "entities", {}).items()
        if entity_id.startswith("script.") and entity_info.get("platform") == "script" and entity_info.get("unique_id")
    }


def _suffix_mappings() -> dict[str, str]:
    """Return the user's learned entity-suffix translations."""
    type_mappings = renamer_state.get("type_mappings")
    return type_mappings.get_all_user_mappings() if type_mappings else {}


async def _update_entity_references(
    dependency_updater: DependencyUpdater,
    reference_updater: ReferenceUpdater,
    rename_pairs: list[tuple[str, str]],
    states: list[dict[str, Any]],
    ctx: Any,
) -> dict[str, Any]:
    """Rewrite configs, groups and dashboards once for a set of ID renames.

    Whatever could not be rewritten automatically and still uses an old ID is
    returned in ``action_required``, so the UI can show a manual to-do list.
    """
    result: dict[str, Any] = {
        "dependencies_updated": 0,
        "dependency_errors": [],
        "dashboards_updated": [],
        "dashboard_manual_updates": [],
        "action_required": [],
    }
    if not rename_pairs:
        return result
    # Entity IDs of configs that were not rewritten; None means "unknown",
    # because the whole update failed, so every remaining reference counts.
    stale_candidates: Optional[set[str]] = set()
    try:
        dep_results = await dependency_updater.update_all_dependencies_batch(
            rename_pairs,
            states,
            script_config_ids=_script_config_ids(renamer_state["restructurer"]),
        )
        result["dependencies_updated"] = dep_results.get("total_success", 0)
        result["dependency_errors"] = dep_results.get("errors", [])
        stale_candidates = {item["id"] for item in dep_results.get("not_editable", [])}
        for kind in ("scenes", "scripts", "automations"):
            stale_candidates.update(dep_results.get(kind, {}).get("failed", []))
        # Groups are not covered by HA's config search; report them directly.
        result["action_required"].extend(
            {"kind": "group", "target": group, "detail": "update failed"}
            for group in dep_results.get("groups", {}).get("failed", [])
        )
        if dep_results.get("total_failed", 0):
            ctx.log("WARNING", f"{dep_results['total_failed']} reference updates failed")
    except Exception as error:  # noqa: BLE001 - entity renames already succeeded
        result["dependency_errors"] = [{"error": str(error)}]
        stale_candidates = None
        ctx.log("WARNING", f"Reference batch: {error}")

    try:
        result["action_required"].extend(await reference_updater.scan_config_renames(rename_pairs, stale_candidates))
    except Exception as error:  # noqa: BLE001 - an unknown state must still be visible
        logger.warning("Could not search for remaining config references: %s", error)
        result["action_required"].append(
            {"kind": "error", "detail": f"Could not check automations, scripts and scenes for old IDs: {error}"}
        )

    # Dashboards are rewritten even when the config update failed: HA has
    # already accepted the entity ID changes.
    dashboard_results = await reference_updater.update_dashboards(rename_pairs)
    result["dashboards_updated"] = sorted(dashboard_results["updated"])
    result["dashboard_manual_updates"] = dashboard_results["manual"]
    result["action_required"].extend(
        {"kind": "dashboard", "target": item["dashboard"], "old": item["old"], "new": item["new"]}
        for item in dashboard_results["manual"]
    )
    for item in result["action_required"]:
        ctx.log("ACTION", _describe_action(item))
    return result


class _NullJobContext:
    """Discard progress and log events outside a background job."""

    def progress(self, *args: Any, **kwargs: Any) -> None:
        """Ignore a progress update."""

    def log(self, step: str, message: str) -> None:
        """Ignore a log entry."""


def _describe_action(item: dict[str, Any]) -> str:
    """Return a one-line description of a manual follow-up."""
    target = f"{item['kind']} {item['target']}" if item.get("target") else item["kind"]
    if item.get("old"):
        return f"{target}: replace {item['old']} with {item['new']}"
    return f"{target}: {item.get('detail', '')}"


def _action_summary(action_required: list[dict[str, Any]]) -> str:
    """Return a message suffix that makes pending manual work obvious."""
    if not action_required:
        return ""
    return f"; action required: {len(action_required)} manual update{'s' if len(action_required) != 1 else ''}"


async def rename_device_handler(job, ctx):
    """Rename a device and cascade the rename to all of its entities.

    Renames the device, aligns the Z2M friendly name, then for every entity of
    the device rebuilds its friendly name and entity ID and rewrites references
    in groups, automations, scenes, scripts, and storage dashboards. Progress is
    reported per entity so the UI can show a live bar. YAML dashboards are
    reported for manual editing.
    """
    return await _rename_device(job["payload"], ctx)


async def _rename_device(payload: dict[str, Any], ctx: Any, update_references: bool = True) -> dict[str, Any]:
    """Run one device rename; see ``rename_device_handler``.

    With ``update_references=False`` the entity ID changes are returned as
    ``rename_pairs`` instead, so a batch can rewrite every config only once.
    """
    device_id = payload["device_id"]
    new_name = payload.get("new_name") or ""
    reset_entity_ids = payload.get("reset_entity_ids") is True
    reset_device_name = payload.get("reset_device_name") is True
    reset_entity_names = payload.get("reset_entity_names") is True
    entity_suffixes = payload.get("entity_suffixes") or {}

    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()

    try:
        # Ensure restructurer is loaded
        await init_client()
        await renamer_state["restructurer"].load_structure(ws)

        # Capture entity-specific names while the old device name can still be
        # removed from friendly names and entity IDs unambiguously.
        dependency_updater = DependencyUpdater(base_url, token)
        reference_updater = ReferenceUpdater(dependency_updater, LovelaceUpdater(ws))
        cached_states = await dependency_updater.get_states()
        preserved_entity_names = _capture_device_entity_names(
            renamer_state["restructurer"],
            device_id,
            cached_states,
        )
        preserved_user_names = _capture_device_user_names(renamer_state["restructurer"], device_id)
        native_entity_names = _capture_native_entity_names(renamer_state["restructurer"], device_id, cached_states)
        derived_suffixes = _capture_derived_suffixes(renamer_state["restructurer"], device_id, cached_states)

        device_registry = DeviceRegistry(ws)
        device_info = getattr(renamer_state["restructurer"], "devices", {}).get(device_id, {})
        if reset_device_name:
            # Remove the user's override instead of writing a new one; HA then
            # shows the integration's name, which is also used for the entities.
            new_name = device_info.get("name") or device_info.get("model") or new_name
            device_name_changed = not device_info or _device_has_visible_override(device_info)
            requested_device_name = None
        else:
            current_device_name = (
                device_info.get("name_by_user") or device_info.get("name") or device_info.get("model") or ""
            )
            device_name_changed = not device_info or current_device_name != new_name
            requested_device_name = new_name
        success = (
            await device_registry.rename_device(device_id, requested_device_name) if device_name_changed else True
        )

        if not success:
            raise RuntimeError("Failed to rename device in Home Assistant")

        # Align the Z2M friendly name with the (new) HA name through the
        # integration template (Z2M devices only, non-fatal, skipped when Z2M
        # already has it). Also without an HA rename, so a batch fixes drift.
        # After a reset without an integration name HA falls back to the
        # model, which must never be pushed to Z2M as a device name.
        if not (reset_device_name and not device_info.get("name")):
            z2m_sync = await _sync_z2m_name(device_registry, device_id, new_name)
        else:
            z2m_sync = {"synced": False, "supported": False, "error": None}

        # Reload after a device update so the shared naming generator sees the
        # new name. A reset-only run deliberately avoids writing an unnecessary
        # name_by_user override when the device name itself is unchanged.
        if device_name_changed:
            await renamer_state["restructurer"].load_structure(ws)

        # Update entities: rename ID + friendly name + update dependencies
        entities_updated = 0
        entities_failed = 0
        entity_errors = []
        entities_skipped = 0
        rename_pairs = []

        logger.info("=== Starting entity rename after device rename ===")
        logger.info(f"Device ID: {device_id}")
        logger.info(f"New device name: {new_name}")

        entity_registry = EntityRegistry(ws)

        entity_changes = _plan_device_entity_changes(
            renamer_state["restructurer"],
            device_id,
            cached_states,
            preserved_entity_names,
            preserved_user_names,
            reset_entity_ids,
            reset_entity_names,
            entity_suffixes,
            _suffix_mappings(),
            native_entity_names=native_entity_names,
            derived_suffixes=derived_suffixes,
        )

        total = len(entity_changes)
        logger.info(f"Found {total} entities for device {device_id}")
        ctx.progress(0, total)
        processed = 0

        for old_entity_id, new_entity_id, new_friendly_name in entity_changes:
            logger.info(f"  {old_entity_id} -> {new_entity_id} ('{new_friendly_name}')")

            # Skip if nothing would change
            entity_info = renamer_state["restructurer"].entities[old_entity_id]
            name_unchanged = _entity_registry_name_matches(entity_info, new_friendly_name)
            if new_entity_id == old_entity_id and name_unchanged:
                logger.info("  Skipping - no changes needed")
                entities_skipped += 1
                processed += 1
                ctx.progress(processed, total, current=old_entity_id)
                continue

            try:
                # Rename entity (ID + friendly name)
                id_changed = new_entity_id != old_entity_id
                await entity_registry.rename_entity(
                    old_entity_id, new_entity_id if id_changed else None, new_friendly_name
                )
                entities_updated += 1
                logger.info("  SUCCESS: Renamed entity")
                ctx.log("RENAME", f"{old_entity_id} -> {new_entity_id}")

                # Queue the reference rewrite as soon as HA accepts the ID
                # change. Dependency failures must not discard this pair.
                if id_changed:
                    rename_pairs.append((old_entity_id, new_entity_id))

            except Exception as error:
                entities_failed += 1
                entity_errors.append(
                    {
                        "old_entity_id": old_entity_id,
                        "new_entity_id": new_entity_id,
                        "error": str(error),
                    }
                )
                logger.error(f"  FAILED: {error}")
                ctx.log("ERROR", f"{old_entity_id} -> {new_entity_id}: {error}")

            processed += 1
            ctx.progress(processed, total, current=old_entity_id)

        # Reload structure to reflect changes
        await renamer_state["restructurer"].load_structure(ws)

        # A batch collects the pairs and rewrites references once at the end.
        references = await _update_entity_references(
            dependency_updater,
            reference_updater,
            rename_pairs if update_references else [],
            cached_states,
            ctx,
        )

        logger.info("=== Entity rename complete ===")
        logger.info(
            f"Updated: {entities_updated}, Failed: {entities_failed}, "
            f"Skipped: {entities_skipped}, Dependencies: {references['dependencies_updated']}"
        )

        if reset_device_name:
            message = f"Device name reset to: {new_name}"
        else:
            message = f"Device renamed to: {new_name}"
        if entities_updated > 0:
            message += f" ({entities_updated} entities"
            if references["dependencies_updated"] > 0:
                message += f", {references['dependencies_updated']} dependencies"
            message += " updated)"
        if entities_failed > 0:
            message += f" ({entities_failed} failed)"
        message += _action_summary(references["action_required"])

        result = {
            "success": True,
            "message": message,
            "new_name": new_name,
            "entities_updated": entities_updated,
            "entities_failed": entities_failed,
            "entity_errors": entity_errors,
            **references,
            "z2m_synced": z2m_sync.get("synced"),
            "z2m_failed": (z2m_sync.get("error") if z2m_sync.get("supported") and not z2m_sync.get("synced") else None),
        }
        if not update_references:
            result["rename_pairs"] = rename_pairs
        return result

    finally:
        await ws.disconnect()
        # Entity IDs may have changed even when a later step failed.
        invalidate_reference_checker_cache()


class _BatchDeviceRenameContext:
    """Translate one device's entity progress into batch-device progress."""

    def __init__(self, parent: Any, index: int, total: int, device_name: str) -> None:
        """Bind an individual device run to its parent batch context."""
        self.parent = parent
        self.index = index
        self.total = total
        self.device_name = device_name

    def progress(self, done: int, total: int, current: str = "") -> None:
        """Report the current device and its nested entity progress."""
        detail = f"Device {self.index}/{self.total}: {self.device_name}"
        if total > 0:
            detail += f" ({done}/{total} entities)"
        self.parent.progress(self.index - 1, self.total, current=detail)

    def log(self, step: str, message: str) -> None:
        """Prefix a child log entry with its device name."""
        self.parent.log(step, f"{self.device_name}: {message}")


async def _update_batch_references(rename_pairs: list[tuple[str, str]], ctx: Any) -> dict[str, Any]:
    """Rewrite references once for every entity ID a device batch changed."""
    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws = HomeAssistantWebSocket(_ws_url(), token)
    await ws.connect()
    try:
        dependency_updater = DependencyUpdater(base_url, token)
        reference_updater = ReferenceUpdater(dependency_updater, LovelaceUpdater(ws))
        states = await dependency_updater.get_states()
        return await _update_entity_references(dependency_updater, reference_updater, rename_pairs, states, ctx)
    finally:
        await ws.disconnect()


async def rename_devices_handler(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Rename multiple devices independently and collect per-device outcomes.

    Configs, groups and dashboards are rewritten once for the whole batch
    after all devices ran, instead of being scanned again for every device.
    """
    devices = job["payload"]["devices"]
    total = len(devices)
    results = []
    completed = 0
    warnings = 0
    failed = 0
    rename_pairs: list[tuple[str, str]] = []
    ctx.progress(0, total + 1, current="Preparing device renames")

    for index, item in enumerate(devices, start=1):
        device_id = item["device_id"]
        new_name = item.get("new_name") or device_id
        child_ctx = _BatchDeviceRenameContext(ctx, index, total + 1, new_name)
        ctx.log("DEVICE", f"Starting {device_id} -> {new_name}")
        try:
            result = await _rename_device(item, child_ctx, update_references=False)
            rename_pairs.extend(result.pop("rename_pairs", []))
            has_warnings = bool(result.get("entities_failed") or result.get("z2m_failed"))
            status = "warning" if has_warnings else "completed"
            if has_warnings:
                warnings += 1
            else:
                completed += 1
            results.append(
                {
                    "device_id": device_id,
                    "new_name": result.get("new_name") or new_name,
                    **_device_rename_flags(item),
                    **({"entity_suffixes": item["entity_suffixes"]} if item.get("entity_suffixes") else {}),
                    "status": status,
                    "result": result,
                }
            )
            ctx.log("DEVICE", f"Finished {new_name} ({status})")
        except Exception as error:  # noqa: BLE001 - the remaining devices must continue
            failed += 1
            logger.exception("Batch rename failed for device %s", device_id)
            results.append(
                {
                    "device_id": device_id,
                    "new_name": new_name,
                    **_device_rename_flags(item),
                    **({"entity_suffixes": item["entity_suffixes"]} if item.get("entity_suffixes") else {}),
                    "status": "failed",
                    "error": str(error),
                }
            )
            ctx.log("ERROR", f"{new_name}: {error}")
        ctx.progress(index, total + 1, current=f"Finished {new_name}")

    ctx.progress(total, total + 1, current="Updating references")
    try:
        references = await _update_batch_references(rename_pairs, ctx)
    except Exception as error:  # noqa: BLE001 - the device renames already happened
        logger.exception("Reference update failed for device batch")
        detail = f"References to the renamed entities were not updated: {error}"
        references = {
            "dependencies_updated": 0,
            "dependency_errors": [{"error": str(error)}],
            "dashboards_updated": [],
            "dashboard_manual_updates": [],
            "action_required": [{"kind": "error", "detail": detail}],
        }
        ctx.log("ACTION", detail)
    ctx.progress(total + 1, total + 1, current="Done")

    message = f"{completed} devices renamed"
    if warnings:
        message += f", {warnings} with warnings"
    if failed:
        message += f", {failed} failed"
    message += _action_summary(references["action_required"])
    reference_warnings = len(references["action_required"])
    return {
        "success": failed == 0,
        "message": message,
        "completed": completed,
        "warnings": warnings,
        "failed": failed,
        "reference_warnings": reference_warnings,
        "devices": results,
        **references,
    }


renamer_state["worker"].register("rename_device", rename_device_handler)
renamer_state["worker"].register("rename_devices", rename_devices_handler)


@app.route("/api/sync_z2m_name", methods=["POST"])
def sync_z2m_name():
    """Gleicht den Z2M-friendly_name eines Geräts an seinen HA-Namen an (kein HA-Rename)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_sync_z2m_name_request_async())
    finally:
        loop.close()


async def _sync_z2m_name_request_async():
    data = request.json or {}
    device_id = data.get("device_id")
    if not device_id:
        return jsonify({"error": "device_id required"}), 400
    token = os.getenv("HA_TOKEN")
    ws = HomeAssistantWebSocket(_ws_url(), token)
    await ws.connect()
    try:
        await renamer_state["restructurer"].load_structure(ws)
        device = renamer_state["restructurer"].devices.get(device_id)
        if not device:
            return jsonify({"error": "Unknown device"}), 404
        ha_name = device.get("name_by_user") or device.get("name", "")
        device_registry = DeviceRegistry(ws)
        result = await _sync_z2m_name(device_registry, device_id, ha_name)
        if not result.get("supported"):
            return jsonify({"success": False, "supported": False, "message": "Not a Z2M device"}), 400
        if result.get("error"):
            return jsonify({"success": False, "error": result["error"]}), 500
        return jsonify({"success": True, "synced": result.get("synced"), "name": result.get("name", ha_name)})
    finally:
        await ws.disconnect()


# === New API Endpoints for Hierarchy and Type Mappings ===


@app.route("/api/hierarchy")
def get_hierarchy():
    """Get complete hierarchy data for the 3-panel UI."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_get_hierarchy_async())
    finally:
        loop.close()


def _strip_prefix(full_name: str, prefix: str) -> str:
    """Strip a prefix from a name (case-insensitive)."""
    if not full_name or not prefix:
        return full_name or ""
    full_lower = full_name.lower().strip()
    prefix_lower = prefix.lower().strip()

    if full_lower.startswith(prefix_lower + " "):
        return full_name[len(prefix) + 1 :].strip()
    if full_lower == prefix_lower:
        return ""
    return full_name


def _device_type_from_domains(domains: list[str]) -> Optional[str]:
    """Choose a useful device category from the domains it exposes."""
    preferred_domains = (
        "light",
        "climate",
        "camera",
        "media_player",
        "vacuum",
        "lock",
        "cover",
        "fan",
        "switch",
        "alarm_control_panel",
        "water_heater",
        "lawn_mower",
        "humidifier",
    )
    return next((domain for domain in preferred_domains if domain in domains), domains[0] if domains else None)


async def _get_hierarchy_async():
    """Async implementation of get_hierarchy."""
    try:
        await load_areas_and_entities()
        restructurer = renamer_state["restructurer"]
        states_by_id = renamer_state.get("states_by_id", {})

        # Build orphan lookup from entities_by_area (where is_orphan is detected)
        orphan_entities = set()
        for area_data in renamer_state.get("entities_by_area", {}).values():
            for domain_entities in area_data.get("domains", {}).values():
                for e in domain_entities:
                    if e.get("is_orphan"):
                        orphan_entities.add(e["entity_id"])

        # Build area lookup for prefix stripping
        area_names = {}
        for area_id, area_data in restructurer.areas.items():
            area_names[area_id] = area_data.get("name", "")

        # Build hierarchy response
        floors = [
            {"id": floor_id, "name": floor_data.get("name", "")} for floor_id, floor_data in restructurer.floors.items()
        ]
        areas = []
        for area_id, area_data in restructurer.areas.items():
            areas.append(
                {
                    "id": area_id,
                    "name": area_data.get("name", ""),
                    "floor_id": area_data.get("floor_id"),
                }
            )

        # Z2M-friendly_names einmal lesen (für Drift-Erkennung); leer ohne MQTT/Z2M.
        z2m_names = {}
        try:
            mqtt_bridge = await _ensure_mqtt_bridge()
            if mqtt_bridge is not None:
                z2m_names = await mqtt_bridge.get_z2m_names()
        except Exception as e:  # noqa: BLE001 - Drift-Check darf die Hierarchie nie blockieren
            logger.warning("Z2M name fetch failed: %s", e)

        # Build device lookup with base names (strip area prefix)
        first_entity_by_device = {}
        for candidate_id, candidate in restructurer.entities.items():
            candidate_device_id = candidate.get("device_id")
            if candidate_device_id and candidate_device_id not in first_entity_by_device:
                first_entity_by_device[candidate_device_id] = candidate_id

        devices = []
        for device_id, device_data in restructurer.devices.items():
            raw_name = device_data.get("name_by_user") or device_data.get("name", "")
            area_id = device_data.get("area_id")

            # Strip area prefix from device name
            # e.g., "Büro Homepod" with area "Büro" -> "Homepod"
            # Name HA shows once the user's override (name_by_user) is removed.
            integration_name = device_data.get("name") or device_data.get("model") or ""
            representative_entity_id = first_entity_by_device.get(device_id)
            if representative_entity_id:
                naming_context = restructurer.build_naming_context(
                    representative_entity_id,
                    restructurer.entities[representative_entity_id],
                )
                base_name = naming_context["device"]
                suggested_name = restructurer.naming_templates.render("device_name", naming_context)
                integration_base_name = restructurer._base_device_name(integration_name, naming_context)
            else:
                base_name = raw_name
                integration_base_name = integration_name
                if area_id and area_id in area_names:
                    base_name = _strip_prefix(raw_name, area_names[area_id])
                    integration_base_name = _strip_prefix(integration_name, area_names[area_id])
                suggested_name = raw_name

            # Extract integration(s) from identifiers
            # identifiers is like [["homekit_controller", "xxx"], ["zha", "yyy"]]
            # Some have format like "homekit_controller:accessory-id" - we only want the domain part
            integrations = []
            for identifier in device_data.get("identifiers", []):
                if isinstance(identifier, (list, tuple)) and len(identifier) >= 1:
                    domain = identifier[0]
                    # Strip anything after colon (e.g., "homekit_controller:accessory-id" -> "homekit_controller")
                    if ":" in domain:
                        domain = domain.split(":")[0]
                    if domain and domain not in integrations:
                        integrations.append(domain)

            # Classify the device by the domain of its representative entity.
            # Prefer user-facing control/media domains over diagnostic sensors.
            device_domains = [
                entity_id.partition(".")[0]
                for entity_id, entity in restructurer.entities.items()
                if entity.get("device_id") == device_id
            ]
            device_type = _device_type_from_domains(device_domains)

            # Z2M-Namens-Drift: Z2M-friendly_name vs. HA-Name (raw_name)
            z2m_ieee = extract_z2m_ieee(device_data)
            z2m_current = z2m_names.get(z2m_ieee) if z2m_ieee else None
            z2m_expected = restructurer.generate_integration_device_name(device_id, raw_name) if z2m_ieee else None
            z2m_drift = bool(z2m_ieee and z2m_current is not None and z2m_current != z2m_expected)

            devices.append(
                {
                    "id": device_id,
                    "name": raw_name,  # Original HA name
                    "base_name": base_name,  # Stripped base name for display
                    "suggested_name": suggested_name,
                    "has_name_override": device_data.get("name_by_user") is not None,
                    "integration_name": integration_name,  # Name after removing the override
                    "integration_base_name": integration_base_name,
                    "area_id": area_id,
                    "manufacturer": device_data.get("manufacturer"),
                    "model": device_data.get("model"),
                    "integrations": integrations,  # e.g., ["homekit", "zha"]
                    "device_type": device_type,
                    "disabled_by": device_data.get("disabled_by"),
                    "is_z2m": bool(z2m_ieee),
                    "z2m_current_name": z2m_current,  # aktueller Z2M-friendly_name (oder None)
                    "z2m_expected_name": z2m_expected,  # HA name through the integration template
                    "z2m_drift": z2m_drift,  # True, wenn Z2M-Name != erwarteter Name
                }
            )

        entities = []
        for entity_id, entity_data in restructurer.entities.items():
            registry_id = entity_data.get("id", "")
            override = renamer_state["naming_overrides"].get_entity_override(registry_id)
            device_class = entity_data.get("device_class") or entity_data.get("original_device_class")
            device_id = entity_data.get("device_id")
            device_data = restructurer.devices.get(device_id, {}) if device_id else {}
            area_id = entity_data.get("area_id") or device_data.get("area_id")

            # Effective entity name. An explicit empty registry name suppresses
            # the integration-provided name, so use a None check rather than a
            # truthiness fallback here.
            user_name = entity_data.get("name")
            original_name = _effective_registry_name(entity_data)

            entity_state = states_by_id.get(entity_id, entity_data)
            entity_context = restructurer.build_naming_context(entity_id, entity_state)
            native_base_name = entity_context["entity"]
            if user_name is not None:
                raw_device_name = (
                    device_data.get("name_by_user")
                    or device_data.get("name")
                    or device_data.get("model", "")
                )
                area_name = restructurer.areas.get(area_id, {}).get("name", "") if area_id else ""
                user_base_name = restructurer.strip_entity_hierarchy(
                    user_name,
                    (
                        raw_device_name,
                        entity_context["floor"],
                        area_name,
                        entity_context["device"],
                        device_data.get("name") or "",
                        entity_context["area_id"],
                        entity_context["floor_id"],
                    ),
                )
            else:
                user_base_name = None
            base_name = user_base_name if user_base_name is not None else native_base_name

            suggested_entity_id, suggested_entity_name = restructurer.generate_new_entity_id(entity_id, entity_state)

            entities.append(
                {
                    "id": entity_id,
                    "registry_id": registry_id,
                    "device_id": device_id,
                    "area_id": area_id,
                    "device_class": device_class,
                    "original_name": original_name,  # Original HA friendly name
                    "user_name": user_name,  # Explicit HA entity-name override, or None
                    "integration_name": entity_data.get("original_name"),  # Name without the override
                    "user_base_name": user_base_name,  # Override stripped to its entity-only suffix
                    "base_name": base_name,  # Stripped base name for editing
                    "native_base_name": native_base_name,  # Used by the explicit reset/revert action
                    "suggested_name": suggested_entity_name,
                    "suggested_entity_id": suggested_entity_id,
                    "override_name": override.get("name") if override else None,
                    "has_override": override is not None,
                    "disabled_by": entity_data.get("disabled_by"),
                    "labels": entity_data.get("labels", []),
                    "platform": entity_data.get("platform"),  # Integration that provides this entity
                    "has_entity_name": entity_data.get("has_entity_name", False),
                    "is_orphan": entity_id in orphan_entities,  # Entity restored but not provided by integration
                }
            )

        return jsonify(
            {
                "floors": floors,
                "areas": areas,
                "devices": devices,
                "entities": entities,
                "stats": {
                    "area_count": len(areas),
                    "device_count": len(devices),
                    "entity_count": len(entities),
                },
            }
        )

    except Exception as e:
        logger.error(f"Error getting hierarchy: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/naming_templates", methods=["GET", "PUT"])
def naming_templates_config() -> Any:
    """Read or update the active naming templates."""
    manager = renamer_state["naming_templates"]
    if request.method == "GET":
        return jsonify(manager.get_config())

    data = request.json
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON input"}), 400
    try:
        preset = data.get("preset")
        if preset and preset != "custom" and "templates" not in data:
            config = manager.apply_preset(preset)
        else:
            config = manager.set_templates(data.get("templates", {}))
        return jsonify(config)
    except NamingTemplateError as error:
        return jsonify({"error": str(error)}), 400
    except OSError as error:
        logger.error("Failed to save naming templates: %s", error)
        return jsonify({"error": "Failed to save naming templates"}), 500


def _render_naming_contexts(
    manager: NamingTemplates,
    templates: dict[str, str],
    contexts: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Render validated naming templates for a list of contexts."""
    manager.validate_templates(templates)
    allowed_fields = manager.get_config()["allowed_fields"]
    results = []
    for context in contexts:
        if not isinstance(context, dict):
            raise ValueError("Each naming context must be an object")
        values = {field: str(context.get(field) or "") for field in allowed_fields}
        rendered = {}
        for key, template in templates.items():
            if not template:  # an unset optional template, validated above
                rendered[key] = ""
                continue
            rendered[key] = manager.render_template(template, values, normalize=key == "entity_id")
        domain = values.get("domain") or "sensor"
        object_id = rendered["entity_id"] or normalize_name(values.get("entity_id", ""))
        if not object_id:
            raise NamingTemplateError("The entity-ID template produced an empty entity ID")
        rendered["entity_id"] = f"{domain}.{object_id}"
        results.append(rendered)
    return results


@app.route("/api/naming_templates/preview", methods=["POST"])
def preview_naming_templates() -> Any:
    """Render a sample context without persisting template changes."""
    data = request.json
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON input"}), 400
    templates = data.get("templates", {})
    context = data.get("context", {})
    manager = renamer_state["naming_templates"]
    try:
        rendered = _render_naming_contexts(manager, templates, [context])[0]
        return jsonify({"rendered": rendered})
    except (NamingTemplateError, KeyError, ValueError) as error:
        return jsonify({"error": str(error)}), 400


@app.route("/api/naming_templates/preview_batch", methods=["POST"])
def preview_naming_templates_batch() -> Any:
    """Render multiple naming contexts in one request for batch review screens."""
    data = request.json
    if not isinstance(data, dict) or not isinstance(data.get("contexts"), list):
        return jsonify({"error": "contexts must be a list"}), 400
    if len(data["contexts"]) > 5000:
        return jsonify({"error": "Too many naming contexts"}), 400

    templates = data.get("templates", {})
    manager = renamer_state["naming_templates"]
    try:
        results = _render_naming_contexts(manager, templates, data["contexts"])
        return jsonify({"rendered": results})
    except (NamingTemplateError, KeyError, ValueError) as error:
        return jsonify({"error": str(error)}), 400


@app.route("/api/type_mappings")
def get_type_mappings():
    """Get all type mappings (system defaults and user overrides)."""
    try:
        language = request.args.get("lang", "en")
        type_mappings = renamer_state["type_mappings"]

        raw_mappings = type_mappings.get_all_known_types(language)

        # Transform to frontend-expected format
        all_mappings = []
        for m in raw_mappings:
            has_user = m.get("user_mapping") is not None
            all_mappings.append(
                {
                    "key": m["key"],
                    "system_default": m.get("system_default"),
                    "effective_value": m.get("user_mapping") or m.get("system_default") or m["key"].title(),
                    "has_user_override": has_user,
                    "source": m.get("source", "unknown"),
                }
            )

        return jsonify(
            {
                "mappings": all_mappings,
                "language": language,
                "user_mapping_count": len(type_mappings.get_all_user_mappings()),
            }
        )

    except Exception as e:
        logger.error(f"Error getting type mappings: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/type_mappings/user", methods=["POST"])
def set_user_type_mapping():
    """Set a user type mapping."""
    try:
        data = request.json
        is_valid, error = validate_json_input(data, ["type_key", "translation"])
        if not is_valid:
            return jsonify({"error": error}), 400

        type_key = sanitize_string(data.get("type_key"), max_length=64)
        # Use sanitize_string instead of sanitize_name to avoid HTML escaping
        # (apostrophes become &#x27; with sanitize_name)
        translation = sanitize_string(data.get("translation"))

        if not type_key or not translation:
            return jsonify({"error": "Invalid type_key or translation"}), 400

        type_mappings = renamer_state["type_mappings"]
        type_mappings.set_user_mapping(type_key, translation)

        return jsonify(
            {
                "success": True,
                "type_key": type_key,
                "translation": translation,
            }
        )

    except Exception as e:
        logger.error(f"Error setting user type mapping: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/type_mappings/user/<type_key>", methods=["DELETE"])
def delete_user_type_mapping(type_key):
    """Delete a user type mapping."""
    try:
        # Sanitize URL parameter
        type_key = sanitize_string(type_key, max_length=64)
        if not type_key:
            return jsonify({"error": "Invalid type_key"}), 400

        type_mappings = renamer_state["type_mappings"]
        removed = type_mappings.remove_user_mapping(type_key)

        if removed:
            return jsonify({"success": True, "type_key": type_key})
        else:
            return jsonify({"error": f"No user mapping found for {type_key}"}), 404

    except Exception as e:
        logger.error(f"Error deleting user type mapping: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/learn_mapping", methods=["POST"])
def learn_type_mapping():
    """Learn a type mapping from entity rename."""
    try:
        data = request.json
        is_valid, error = validate_json_input(data, ["type_key", "translation"])
        if not is_valid:
            return jsonify({"error": error}), 400

        type_key = sanitize_string(data.get("type_key"), max_length=64)
        # Use sanitize_string instead of sanitize_name to avoid HTML escaping
        translation = sanitize_string(data.get("translation"))

        if not type_key or not translation:
            return jsonify({"error": "Invalid type_key or translation"}), 400

        # Direkt über type_mappings (immer initialisiert; restructurer kann None sein,
        # wenn die Hierarchie noch nicht geladen wurde).
        renamer_state["type_mappings"].set_user_mapping(type_key, translation)

        return jsonify(
            {
                "success": True,
                "type_key": type_key,
                "translation": translation,
                "message": f"Learned mapping: {type_key} -> {translation}",
            }
        )

    except Exception as e:
        logger.error(f"Error learning type mapping: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/settings")
def settings_page():
    """Render the settings page for type mappings management."""
    version = str(int(time.time()))
    response = make_response(render_template("settings.html", version=version))
    # Prevent browser from caching the HTML page
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# =============================================================================
# Device Swap (Geräte-Austausch)
# =============================================================================


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ws_url() -> str:
    base_url = os.getenv("HA_URL")
    return base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"


def _device_snapshot(restructurer, device_id: str) -> dict:
    """Erzeugt einen kompakten, persistierbaren Snapshot eines Geräts."""
    from integration_bridge import extract_integrations

    d = restructurer.devices.get(device_id, {}) or {}
    return {
        "device_id": device_id,
        "name": d.get("name_by_user") or d.get("name") or "",
        "integrations": extract_integrations(d),
        "config_entries": d.get("config_entries", []),
        "identifiers": d.get("identifiers", []),
    }


def _device_entities(restructurer, device_id: str) -> list:
    """Alle Entity-Registry-Einträge eines Geräts."""
    return [e for e in restructurer.entities.values() if e.get("device_id") == device_id]


@app.route("/api/bridge/status", methods=["GET"])
def bridge_status():
    """Status der Integrations-Bridge (welche nativen Operationen möglich sind)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        bridge = loop.run_until_complete(_ensure_mqtt_bridge())
    except Exception as e:  # noqa: BLE001 - Status darf nie crashen
        logger.warning("bridge_status MQTT check failed: %s", e)
        bridge = None
    finally:
        loop.close()

    z2m_ok = bridge is not None and getattr(bridge, "connected", False)
    return jsonify(
        {
            "mqtt_available": z2m_ok,
            "z2m_supported": z2m_ok,
            "matter_remove_supported": True,
            "z2m_enabled": os.getenv("ENABLE_Z2M_BRIDGE", "true").lower() == "true",
        }
    )


@app.route("/api/swap/devices", methods=["GET"])
def swap_devices():
    """Liste aller Geräte (für die Auswahl im Swap-Wizard)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_swap_devices_async())
    finally:
        loop.close()


async def _swap_devices_async():
    from integration_bridge import extract_integrations

    await init_client()
    ws = HomeAssistantWebSocket(_ws_url(), os.getenv("HA_TOKEN"))
    await ws.connect()
    try:
        await renamer_state["restructurer"].load_structure(ws)
    finally:
        await ws.disconnect()

    restructurer = renamer_state["restructurer"]
    areas = {aid: a.get("name", "") for aid, a in restructurer.areas.items()}
    devices = []
    for device_id, d in restructurer.devices.items():
        entity_count = len(_device_entities(restructurer, device_id))
        devices.append(
            {
                "device_id": device_id,
                "name": d.get("name_by_user") or d.get("name") or "",
                "area": areas.get(d.get("area_id"), ""),
                "area_id": d.get("area_id"),
                "integrations": extract_integrations(d),
                "entity_count": entity_count,
            }
        )
    devices.sort(key=lambda x: (x["area"] or "~", x["name"]))
    return jsonify({"devices": devices})


@app.route("/api/jobs", methods=["GET"])
def jobs_unfinished():
    """List unfinished background jobs (for reconnect after a reload).

    Read-only and cheap, so it stays responsive while a long-running job is in
    flight. Atomic writes guarantee readers see a complete old-or-new job file.
    """
    return jsonify({"jobs": renamer_state["job_store"].list_unfinished()})


@app.route("/api/jobs/<job_id>", methods=["GET"])
def job_get(job_id):
    """Return the current state of a background job (for polling)."""
    job = renamer_state["job_store"].load(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/api/swap/jobs", methods=["GET"])
def swap_jobs():
    """Nicht abgeschlossene Swap-Jobs (für Resume)."""
    jobs = renamer_state["swap_store"].list_unfinished()
    return jsonify({"jobs": jobs})


@app.route("/api/swap/<job_id>", methods=["GET"])
def swap_job_get(job_id):
    """Aktueller Stand eines Swap-Jobs."""
    job = renamer_state["swap_store"].load(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/api/swap/propose", methods=["POST"])
def swap_propose():
    """Legt einen Swap-Job an und schlägt ein Entity-Mapping vor."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_swap_propose_async())
    finally:
        loop.close()


async def _swap_propose_async():
    data = request.json or {}
    old_id = (data.get("old_device_id") or "").strip()
    new_id = (data.get("new_device_id") or "").strip()
    if not old_id or not new_id:
        return jsonify({"error": "old_device_id and new_device_id required"}), 400
    if old_id == new_id:
        return jsonify({"error": "old and new device must differ"}), 400

    client = await init_client()
    states = await client.get_states()
    dashboard_refs = set()
    ws = HomeAssistantWebSocket(_ws_url(), os.getenv("HA_TOKEN"))
    await ws.connect()
    try:
        await renamer_state["restructurer"].load_structure(ws)
        dashboard_refs = await LovelaceUpdater(ws).get_referenced_entity_ids()
    finally:
        await ws.disconnect()

    restructurer = renamer_state["restructurer"]
    if old_id not in restructurer.devices or new_id not in restructurer.devices:
        return jsonify({"error": "Unknown device id"}), 404

    states_by_id = {s["entity_id"]: s for s in states}
    old_ents = _device_entities(restructurer, old_id)
    new_ents = _device_entities(restructurer, new_id)

    # Nur referenzierte (in use) alte Entities mappen - ungenutzte werden ohnehin
    # über die Device-Rename-Logik mitbenannt und brauchen kein Mapping.
    # in use = Automations/Scenes/Scripts (REST) + Dashboards (WS).
    ref_checker = ReferenceChecker(os.getenv("HA_URL"), os.getenv("HA_TOKEN"))
    referenced = await ref_checker.get_all_referenced_entity_ids()
    referenced |= dashboard_refs

    # Präfixe über ALLE Entities bestimmen, gemappt werden nur die in-use.
    proposal = propose_mapping(old_ents, new_ents, states_by_id, in_use_ids=referenced)
    proposal["old_total"] = len(old_ents)
    proposal["old_in_use"] = len([e for e in old_ents if e.get("entity_id") in referenced])

    old_snap = _device_snapshot(restructurer, old_id)
    new_snap = _device_snapshot(restructurer, new_id)

    now = _iso_now()
    job = {
        "version": device_swap.SCHEMA_VERSION,
        "job_id": uuid.uuid4().hex,
        "created": now,
        "updated": now,
        "state": device_swap.STATE_PROPOSED,
        "old_device": old_snap,
        "new_device": new_snap,
        "target_device_name": old_snap["name"],
        "old_device_disposition": device_swap.DISPOSITION_KEEP,
        # ALLE alten Entities (müssen freigemacht werden) und ALLE neuen (werden umbenannt)
        "old_device_entities": sorted(e["entity_id"] for e in old_ents),
        "new_device_entities": sorted(e["entity_id"] for e in new_ents),
        "old_entity_registry_ids": {e["entity_id"]: e.get("id") for e in old_ents},
        "new_entity_registry_ids": {e["entity_id"]: e.get("id") for e in new_ents},
        "proposal": proposal,
        "entity_mapping": [],
        "steps": {},
        "log": [],
    }
    renamer_state["swap_store"].save(job)
    return jsonify(job)


@app.route("/api/swap/<job_id>/confirm", methods=["POST"])
def swap_confirm(job_id):
    """Bestätigt Mapping + Disposition und friert den Job ein (CONFIRMED)."""
    data = request.json or {}
    store = renamer_state["swap_store"]
    job = store.load(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["state"] not in (device_swap.STATE_PROPOSED, device_swap.STATE_CONFIRMED):
        return jsonify({"error": f"Job cannot be confirmed in state {job['state']}"}), 409

    mapping = data.get("entity_mapping") or []
    disposition = data.get("old_device_disposition", device_swap.DISPOSITION_KEEP)
    valid_dispositions = {
        device_swap.DISPOSITION_KEEP,
        device_swap.DISPOSITION_DISABLE,
        device_swap.DISPOSITION_DELETE,
    }
    if disposition not in valid_dispositions:
        return jsonify({"error": "Invalid old_device_disposition"}), 400

    entity_mapping = []
    for pair in mapping:
        old_e = sanitize_entity_id(pair.get("old_entity_id"))
        new_e = sanitize_entity_id(pair.get("new_entity_id"))
        if not old_e or not new_e:
            continue
        entity_mapping.append({"old_entity_id": old_e, "new_entity_id_current": new_e, "status": "pending"})

    # Leeres Mapping ist zulässig (keine verwendeten Entities) - dann werden nur
    # Geräte umbenannt/behandelt, ohne Referenzen umzubiegen.
    job["entity_mapping"] = entity_mapping
    job["old_device_disposition"] = disposition
    job["state"] = device_swap.STATE_CONFIRMED
    job["updated"] = _iso_now()
    store.save(job)
    return jsonify(job)


@app.route("/api/swap/<job_id>/execute", methods=["POST"])
def swap_execute(job_id):
    """Enqueue swap execution/continuation as a background job (idempotent).

    The swap keeps its own persisted state machine and resume flow in swap_store;
    the worker just runs it serially, off the request path. The frontend polls
    api/swap/<job_id> for progress. Returns the swap job so the UI can start
    polling immediately.
    """
    store = renamer_state["swap_store"]
    job = store.load(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["state"] in (device_swap.STATE_PROPOSED, device_swap.STATE_ABORTED, device_swap.STATE_COMPLETED):
        return jsonify({"error": f"Job not runnable in state {job['state']}"}), 409

    generic = new_job("swap", {"swap_job_id": job_id}, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(generic)
    renamer_state["worker"].enqueue(generic)
    return jsonify(job), 202


async def swap_execute_handler(job, ctx):
    """Run/continue a device swap inside the worker.

    Loads the swap job from swap_store and drives its SwapExecutor state machine.
    The executor persists progress per step/entity in swap_store (which the UI
    polls); this generic wrapper job only records that the run happened.
    """
    swap_job_id = job["payload"]["swap_job_id"]
    store = renamer_state["swap_store"]
    swap_job = store.load(swap_job_id)
    if not swap_job:
        raise RuntimeError(f"Swap job {swap_job_id} not found")

    client = await init_client()
    states = await client.get_states()
    token = os.getenv("HA_TOKEN")
    ws = HomeAssistantWebSocket(_ws_url(), token)
    await ws.connect()
    try:
        await renamer_state["restructurer"].load_structure(ws)
        device_registry = DeviceRegistry(ws)
        entity_registry = EntityRegistry(ws)
        dependency_updater = DependencyUpdater(os.getenv("HA_URL"), token)
        bridge = build_bridge(device_registry, mqtt_bridge=await _ensure_mqtt_bridge())
        executor = SwapExecutor(
            store=store,
            device_registry=device_registry,
            entity_registry=entity_registry,
            dependency_updater=dependency_updater,
            bridge=bridge,
            restructurer=renamer_state["restructurer"],
            states_by_id={s["entity_id"]: s for s in states},
            timestamp=_iso_now(),
            lovelace_updater=LovelaceUpdater(ws),
        )
        swap_job = await executor.run(swap_job)
    finally:
        await ws.disconnect()

    return {"swap_job_id": swap_job_id, "final_state": swap_job.get("state")}


renamer_state["worker"].register("swap", swap_execute_handler)


@app.route("/api/swap/<job_id>/abort", methods=["POST"])
def swap_abort(job_id):
    """Bricht einen noch nicht ausgeführten Job ab."""
    store = renamer_state["swap_store"]
    job = store.load(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["state"] not in (device_swap.STATE_PROPOSED, device_swap.STATE_CONFIRMED):
        return jsonify({"error": "Job already started; cannot abort, use resume instead"}), 409
    # Vor der Ausführung wurde nichts am System geändert -> Job ganz entfernen (keine Leiche).
    store.delete(job_id)
    return jsonify({"success": True, "deleted": job_id})


if __name__ == "__main__":
    # Erstelle Template-Verzeichnis
    os.makedirs("templates", exist_ok=True)

    # In Add-on mode, use port 5000 for Ingress
    port = int(os.getenv("WEB_UI_PORT", 5000))

    # Fail any generic jobs left running by a previous process, then start the
    # background worker before serving requests.
    try:
        retention_days = float(os.getenv("JOB_RETENTION_DAYS", "7"))
    except ValueError:
        logger.warning("Invalid JOB_RETENTION_DAYS; using 7")
        retention_days = 7
    removed_jobs = renamer_state["job_store"].prune_terminal(max_age_days=retention_days)
    removed_swaps = renamer_state["swap_store"].prune_terminal(max_age_days=retention_days)
    if removed_jobs or removed_swaps:
        logger.info("Pruned %s completed jobs and %s completed swaps", removed_jobs, removed_swaps)

    renamer_state["worker"].reconcile_on_start()
    renamer_state["worker"].start()

    # Serve via Waitress (production-grade WSGI server) instead of the Werkzeug
    # development server, which prints a production warning on every launch.
    #
    # Default to a SINGLE worker thread: the previous Werkzeug dev server ran
    # with threaded=False, i.e. requests were handled serially. A lot of shared
    # global state (renamer_state, the singleton client/MQTT init, and the
    # read-modify-write JSON stores like NamingOverrides/SwapJobStore/RenameLog/
    # ApiTokenStore) has no locking and is only safe under that serial model.
    # threads=1 preserves that behaviour exactly while getting us off the dev
    # server. Raising WEB_UI_THREADS is only safe once those write paths are made
    # thread-safe.
    #
    # Note: the background JobWorker runs on its own thread regardless of this
    # setting, so long-running jobs already execute off the request path; the
    # generic JobStore uses atomic writes so poll requests read a consistent file.
    #
    # Set WEB_UI_DEV_SERVER=1 to fall back to the Werkzeug dev server (e.g. for
    # local debugging with the reloader).
    if os.getenv("WEB_UI_DEV_SERVER") == "1":
        print(f"\nStarting Web UI (Werkzeug dev server) on port {port}\n")
        app.run(debug=False, host="0.0.0.0", port=port)
    else:
        from waitress import serve

        threads = int(os.getenv("WEB_UI_THREADS", 1))
        print(f"\nStarting Web UI (Waitress, {threads} thread(s)) on port {port}\n")
        serve(app, host="0.0.0.0", port=port, threads=threads)
