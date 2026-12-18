#!/usr/bin/env python3
"""
Web UI für Home Assistant Entity Renamer - Add-on Version
"""

import asyncio
from datetime import datetime, timezone
import ipaddress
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
from deviations import DeviationStore
from device_registry import DeviceRegistry
import device_swap
from device_swap import SwapExecutor, SwapJobStore, propose_mapping
from entity_registry import EntityRegistry
from entity_restructurer import EntityRestructurer
from ha_client import HomeAssistantClient
from ha_websocket import HomeAssistantWebSocket
from integration_bridge import extract_z2m_ieee
from jobs import PENDING_REFERENCES, TERMINAL_STATES, JobStore, JobWorker, new_job
from logging_config import configure_logging
from lovelace_updater import LovelaceUpdater
from name_slug import normalize_name
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplateError, NamingTemplates
from reference_checker import ReferenceChecker
from reference_updater import ReferenceUpdater
from rename_log import RenameLog
from rename_planner import (
    DeviceRequest,
    EntityPlan,
    RenameOptions,
    capture_suffixes,
    current_device_name,
    device_entity_scope,
    effective_registry_name,
    plan_device,
    plan_entities,
    plan_name_reset,
    suffix_mapping,
)
from type_mappings import TypeMappings

# Don't load .env in Add-on mode - use environment variables from Supervisor
# load_dotenv()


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
    "states_by_id": {},
    "naming_overrides": NamingOverrides(os.path.join(DATA_DIR, "naming_overrides.json")),
    "naming_templates": NamingTemplates(os.path.join(DATA_DIR, "naming_templates.json")),
    "deviations": DeviationStore(os.path.join(DATA_DIR, "deviations.json")),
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
            deviations=renamer_state["deviations"],
        )
    return renamer_state["client"]


def _run_async(coroutine: Any) -> Any:
    """Run a coroutine to completion from a synchronous Flask view."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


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


async def load_areas_and_entities() -> None:
    """Load the current states and registries from Home Assistant.

    The hierarchy view and the previews plan from this snapshot, so both see
    the same friendly names.
    """
    client = await init_client()
    states = await client.get_states()
    renamer_state["states_by_id"] = _states_by_id(states)
    ws = HomeAssistantWebSocket(_ws_url(), os.getenv("HA_TOKEN"))
    await ws.connect()
    try:
        await renamer_state["restructurer"].load_structure(ws)
    finally:
        await ws.disconnect()
    restructurer = renamer_state["restructurer"]
    logger.info(
        "Loaded %d states, %d areas, %d devices, %d entities",
        len(states),
        len(restructurer.areas),
        len(restructurer.devices),
        len(restructurer.entities),
    )


def _states_by_id(states: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index HA states by entity ID."""
    return {state["entity_id"]: state for state in states if "entity_id" in state}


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


@app.route("/api/execute_direct", methods=["POST"])
def execute_direct():
    """Enqueue renames of individual entities as a background job.

    Body: ``{"entities": [{"entity_id": ..., "suffix": optional edit}]}``. The
    job plans every entity with the registry it finds, like the hierarchy view
    does, so the client never sends IDs or names it computed itself. Applying
    many renames can exceed the Ingress timeout, hence the job.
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
    """Validate a list of ``{"entity_id", "suffix"?}`` items."""
    if not isinstance(raw_entities, list) or not raw_entities:
        return [], "No entities selected"
    if len(raw_entities) > MAX_BATCH_ENTITY_RENAMES:
        return [], f"A batch may contain at most {MAX_BATCH_ENTITY_RENAMES} entities"

    normalized = []
    seen: set[str] = set()
    for index, item in enumerate(raw_entities):
        if not isinstance(item, dict):
            return [], f"Entity rename at index {index} must be an object"
        entity_id = sanitize_entity_id(item.get("entity_id"))
        if not entity_id:
            return [], f"Entity rename at index {index} has an invalid entity_id"
        if entity_id in seen:
            return [], f"Entity {entity_id} appears more than once"
        suffix = item.get("suffix")
        if suffix is not None and not isinstance(suffix, str):
            return [], f"Entity rename at index {index} has an invalid suffix"
        entry = {"entity_id": entity_id}
        if suffix is not None:
            entry["suffix"] = sanitize_name(suffix)
        normalized.append(entry)
        seen.add(entity_id)
    return normalized, None


def _plan_entity_items(
    restructurer: EntityRestructurer,
    items: list[dict[str, Any]],
    states_by_id: dict[str, dict[str, Any]],
    flags: Optional[dict[str, bool]] = None,
) -> list[EntityPlan]:
    """Plan validated ``{"entity_id", "suffix"?}`` items; unknown entities are left out.

    ``flags`` holds the reset options of a batch review (``reset_entity_ids``,
    ``reset_entity_names``), applied to every item.
    """
    flags = flags or {}
    entity_ids = [item["entity_id"] for item in items if item["entity_id"] in restructurer.entities]
    options = RenameOptions(
        reset_entity_ids=flags.get("reset_entity_ids") is True,
        reset_entity_names=flags.get("reset_entity_names") is True,
        suffixes={item["entity_id"]: item["suffix"] for item in items if "suffix" in item},
    )
    captured = capture_suffixes(restructurer, entity_ids, states_by_id)
    return plan_entities(restructurer, entity_ids, states_by_id, captured, options, _suffix_mappings())


def _record_rename(ctx: Any, old_entity_id: str, new_entity_id: str) -> None:
    """Persist an ID change in the job until its references are rewritten.

    Contexts outside a stored job (previews, tests) have nothing to persist.
    """
    record = getattr(ctx, "record_rename", None)
    if record is not None:
        record(old_entity_id, new_entity_id)


def _pending_renames(ctx: Any, known: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return every ID change of the job: the recorded ones and ``known``.

    The recorded ones also hold changes of a device that failed afterwards,
    whose own result never returned them.
    """
    recorded = getattr(ctx, "pending_renames", None)
    pairs = [tuple(pair) for pair in recorded()] if recorded is not None else []
    seen = set(pairs)
    return pairs + [pair for pair in known if tuple(pair) not in seen]


async def _apply_entity_plans(
    entity_registry: EntityRegistry,
    restructurer: EntityRestructurer,
    plans: list[EntityPlan],
    ctx: Any,
    enable_disabled: bool = False,
) -> dict[str, Any]:
    """Write planned entity changes to HA, one entity at a time.

    Every rename path ends here. Returns the ``renamed`` and ``skipped``
    plans, ``failed`` entries with their error, and ``rename_pairs`` for each
    accepted ID change; the caller rewrites references once per job.
    """
    outcome: dict[str, Any] = {"renamed": [], "skipped": [], "failed": [], "rename_pairs": []}
    total = len(plans)
    ctx.progress(0, total)
    for index, plan in enumerate(plans, start=1):
        if not plan.changed:
            outcome["skipped"].append(plan)
        elif plan.conflict:
            error = f"{plan.new_id} is already used by another entity"
            outcome["failed"].append({"old_id": plan.old_id, "new_id": plan.new_id, "error": error})
            ctx.log("ERROR", f"{plan.old_id}: {error}")
        else:
            id_changed = plan.new_id != plan.old_id
            enable = enable_disabled and restructurer.entities.get(plan.old_id, {}).get("disabled_by") is not None
            try:
                await entity_registry.rename_entity(
                    plan.old_id, plan.new_id if id_changed else None, plan.name, **({"enable": True} if enable else {})
                )
            except Exception as error:  # noqa: BLE001 - the remaining entities must continue
                logger.error("Renaming %s failed: %s", plan.old_id, error)
                outcome["failed"].append({"old_id": plan.old_id, "new_id": plan.new_id, "error": str(error)})
                ctx.log("ERROR", f"{plan.old_id} -> {plan.new_id}: {error}")
            else:
                outcome["renamed"].append(plan)
                # Queue the reference rewrite as soon as HA accepts the ID;
                # later failures must not discard this pair.
                if id_changed:
                    outcome["rename_pairs"].append((plan.old_id, plan.new_id))
                    _record_rename(ctx, plan.old_id, plan.new_id)
                ctx.log("RENAME", f"{plan.old_id} -> {plan.new_id}")
        ctx.progress(index, total, current=plan.old_id)
    return outcome


async def execute_direct_handler(job, ctx):
    """Rename individual entities, then rewrite references to changed IDs.

    Disabled entities are enabled when ENABLE_DISABLED_ENTITIES is set. YAML
    dashboard references are returned for manual editing.
    """
    items = job["payload"]["entities"]
    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    results: dict[str, Any] = {
        "success": [],
        "failed": [],
        "skipped": [],
        "dependency_warnings": [],
        "dashboard_manual_updates": [],
        "action_required": [],
    }

    ws = HomeAssistantWebSocket(_ws_url(), token)
    await ws.connect()
    try:
        await init_client()
        restructurer = renamer_state["restructurer"]
        await restructurer.load_structure(ws)
        dependency_updater = DependencyUpdater(base_url, token)
        reference_updater = ReferenceUpdater(dependency_updater, LovelaceUpdater(ws))
        cached_states = await dependency_updater.get_states()

        results["failed"] = [
            {"entity_id": item["entity_id"], "error": "Unknown entity"}
            for item in items
            if item["entity_id"] not in restructurer.entities
        ]
        plans = _plan_entity_items(restructurer, items, _states_by_id(cached_states))
        enable = os.getenv("ENABLE_DISABLED_ENTITIES", "false").lower() == "true"
        applied = await _apply_entity_plans(EntityRegistry(ws), restructurer, plans, ctx, enable_disabled=enable)
        results["success"] = [
            {"old_id": plan.old_id, "new_id": plan.new_id, "message": f"Renamed {plan.old_id} -> {plan.new_id}"}
            for plan in applied["renamed"]
        ]
        results["failed"] += [{"entity_id": item["old_id"], "error": item["error"]} for item in applied["failed"]]
        results["skipped"] = [{"entity_id": plan.old_id, "reason": "No change needed"} for plan in applied["skipped"]]

        rename_pairs = applied["rename_pairs"]
        # Registry IDs changed; script config keys come from the fresh registry.
        if rename_pairs:
            await restructurer.load_structure(ws)
        references = await _update_entity_references(
            dependency_updater, reference_updater, rename_pairs, cached_states, ctx
        )
        if references["dependency_errors"]:
            results["dependency_warnings"].append(
                {"rename_pairs": rename_pairs, "errors": references["dependency_errors"]}
            )
        results["dashboards_updated"] = references["dashboards_updated"]
        results["dashboard_manual_updates"].extend(references["dashboard_manual_updates"])
        results["action_required"] = references["action_required"]
    finally:
        await ws.disconnect()
        invalidate_reference_checker_cache()

    results["message"] = f"{len(results['success'])} entities renamed" + _action_summary(results["action_required"])
    return results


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
    return _run_async(_get_broken_references_async())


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
    return _run_async(_get_suggestions_async(missing_entity_id))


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
    return _run_async(_fix_reference_async())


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
    return _run_async(_get_all_entities_async())


async def _get_all_entities_async():
    """Async implementation of get_all_entities."""
    try:
        checker = get_reference_checker()
        entities = await checker.get_all_entities()

        return jsonify({"entities": entities, "total": len(entities)})
    except Exception as e:
        logger.error(f"Error getting all entities: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/enable_entity", methods=["POST"])
def enable_entity():
    """Enable a disabled entity"""
    return _run_async(_enable_entity_async())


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
    return _run_async(_enable_device_async())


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
    return _run_async(_assign_device_area_async())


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


# === Deliberate deviations ===
# Names the user keeps although the templates suggest others. Entities are
# stored by registry ID, so a mark survives renames; devices and their
# Zigbee2MQTT names by device ID.

_DEVIATION_KINDS = {"entity": "entities", "device": "devices", "z2m": "z2m"}
MAX_DEVIATION_BATCH = 500


async def _registry_snapshot() -> EntityRestructurer:
    """Return the registry snapshot, loading it if nothing was loaded yet."""
    restructurer = renamer_state["restructurer"]
    if restructurer is None or not (restructurer.entities or restructurer.devices):
        await load_areas_and_entities()
    return renamer_state["restructurer"]


def _entity_deviation_rows(
    restructurer: Optional[EntityRestructurer], stored: dict[str, Any]
) -> list[dict[str, Any]]:
    """Describe marked entities; ``stale`` when gone or the templates now agree."""
    registry = restructurer.entities if restructurer else {}
    entity_ids = {info.get("id"): entity_id for entity_id, info in registry.items()}
    present = [entity_ids[key] for key in stored if key in entity_ids]
    plans = {}
    if present:
        states_by_id = renamer_state["states_by_id"]
        captured = capture_suffixes(restructurer, present, states_by_id)
        plans = {
            plan.old_id: plan
            for plan in plan_entities(restructurer, present, states_by_id, captured, mappings=_suffix_mappings())
        }
    rows = []
    for registry_id, entry in stored.items():
        entity_id = entity_ids.get(registry_id)
        info = restructurer.entities.get(entity_id, {}) if entity_id else {}
        plan = plans.get(entity_id)
        rows.append(
            {
                "id": registry_id,
                "entity_id": entity_id or entry.get("entity_id"),
                "name": effective_registry_name(info) if info else entry.get("name"),
                "template_name": plan.template_name if plan else None,
                "template_id": plan.template_id if plan else None,
                "missing": restructurer is not None and entity_id is None,
                "stale": restructurer is not None and (entity_id is None or not (plan and plan.deviation)),
            }
        )
    return rows


def _device_deviation_rows(
    restructurer: Optional[EntityRestructurer], stored: dict[str, Any]
) -> list[dict[str, Any]]:
    rows = []
    for device_id, entry in stored.items():
        device = restructurer.devices.get(device_id) if restructurer else None
        name = current_device_name(device) if device else entry.get("name")
        template = (
            restructurer.generate_device_name(device_id, restructurer.device_base_name(device_id)) if device else None
        )
        rows.append(
            {
                "id": device_id,
                "name": name,
                "template_name": template,
                "missing": restructurer is not None and device is None,
                "stale": restructurer is not None and (device is None or template == name),
            }
        )
    return rows


def _z2m_deviation_rows(
    restructurer: Optional[EntityRestructurer], stored: dict[str, Any], z2m_names: dict[str, str]
) -> list[dict[str, Any]]:
    rows = []
    for device_id, entry in stored.items():
        device = restructurer.devices.get(device_id) if restructurer else None
        ieee = extract_z2m_ieee(device) if device else None
        current = z2m_names.get(ieee) if ieee else None
        expected = (
            restructurer.generate_integration_device_name(device_id, current_device_name(device)) if device else None
        )
        rows.append(
            {
                "id": device_id,
                "name": current or entry.get("name"),
                "device_name": current_device_name(device) if device else None,
                "template_name": expected,
                "missing": restructurer is not None and not ieee,
                # Without Zigbee2MQTT names nothing can be compared.
                "stale": restructurer is not None and (not ieee or (current is not None and current == expected)),
            }
        )
    return rows


@app.route("/api/deviations", methods=["GET"])
def list_deviations() -> Any:
    """List every deviation with the current name of what it marks.

    ``stale`` marks entries that no longer matter: what they mark is gone,
    or the templates now give the name it has anyway.
    """
    return _run_async(_list_deviations_async())


async def _deviation_rows() -> dict[str, list[dict[str, Any]]]:
    try:
        restructurer = await _registry_snapshot()
    except Exception as error:  # noqa: BLE001 - list the stored data anyway
        logger.warning("Could not load registry for deviations: %s", error)
        restructurer = None
    stored = renamer_state["deviations"].all()
    z2m_names = await _z2m_names() if stored["z2m"] else {}
    rows = {
        "entities": _entity_deviation_rows(restructurer, stored["entities"]),
        "devices": _device_deviation_rows(restructurer, stored["devices"]),
        "z2m": _z2m_deviation_rows(restructurer, stored["z2m"], z2m_names),
    }
    for kind, items in rows.items():
        for item in items:
            entry = stored[kind].get(item["id"], {})
            item["note"] = entry.get("note", "")
            item["marked_at"] = entry.get("marked_at")
        items.sort(key=lambda item: (item.get("entity_id") or item.get("name") or "").lower())
    return rows


async def _list_deviations_async() -> Any:
    return jsonify(await _deviation_rows())


@app.route("/api/deviations", methods=["POST"])
def mark_deviation() -> Any:
    """Mark deliberate deviations.

    Body: ``entity_id`` or ``entity_ids`` (a list), ``device_id`` for a
    device name, or ``z2m_device_id`` for a device's Zigbee2MQTT name.
    """
    return _run_async(_mark_deviation_async())


async def _mark_deviation_async() -> Any:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    store = renamer_state["deviations"]
    try:
        restructurer = await _registry_snapshot()
    except Exception as error:  # noqa: BLE001 - report the failure to the UI
        logger.exception("Could not load registry to mark a deviation")
        return jsonify({"error": str(error)}), 502

    if data.get("entity_id") is not None or data.get("entity_ids") is not None:
        raw = data.get("entity_ids") if data.get("entity_ids") is not None else [data.get("entity_id")]
        if not isinstance(raw, list) or not raw or len(raw) > MAX_DEVIATION_BATCH:
            return jsonify({"error": f"entity_ids must be a list of 1-{MAX_DEVIATION_BATCH} entity IDs"}), 400
        entries = {}
        for value in raw:
            entity_id = sanitize_entity_id(value)
            info = restructurer.entities.get(entity_id) if entity_id else None
            if not info or not info.get("id"):
                return jsonify({"error": f"Unknown entity: {value}"}), 404
            entries[info["id"]] = {"entity_id": entity_id, "name": effective_registry_name(info)}
        store.mark_many("entities", entries)
        return jsonify({"success": True, "kind": "entity", "ids": list(entries)})

    for field, kind in (("device_id", "devices"), ("z2m_device_id", "z2m")):
        if data.get(field) is None:
            continue
        device_id = sanitize_registry_id(data.get(field))
        device = restructurer.devices.get(device_id) if device_id else None
        if device is None:
            return jsonify({"error": "Unknown device"}), 404
        if kind == "z2m":
            ieee = extract_z2m_ieee(device)
            if not ieee:
                return jsonify({"error": "Not a Zigbee2MQTT device"}), 400
            details = {"name": (await _z2m_names()).get(ieee) or current_device_name(device)}
        else:
            details = {"name": current_device_name(device)}
        store.mark(kind, device_id, details)
        return jsonify({"success": True, "kind": "z2m" if kind == "z2m" else "device", "id": device_id})
    return jsonify({"error": "Missing entity_id, entity_ids, device_id or z2m_device_id"}), 400


@app.route("/api/deviations", methods=["DELETE"])
def clear_deviations() -> Any:
    """Forget every deviation, so the templates apply to everything again."""
    return jsonify({"success": True, "removed": renamer_state["deviations"].clear()})


@app.route("/api/deviations/prune", methods=["POST"])
def prune_deviations() -> Any:
    """Forget the deviations listed as stale."""
    return _run_async(_prune_deviations_async())


async def _prune_deviations_async() -> Any:
    rows = await _deviation_rows()
    store = renamer_state["deviations"]
    removed = sum(
        store.unmark_many(kind, [item["id"] for item in items if item["stale"]]) for kind, items in rows.items()
    )
    return jsonify({"success": True, "removed": removed})


def _deviation_target(kind: str, key: str) -> tuple[Optional[str], Optional[str]]:
    """Return the store kind and sanitized key of a deviation URL."""
    store_kind = _DEVIATION_KINDS.get(kind)
    registry_id = sanitize_registry_id(key)
    return store_kind, registry_id


@app.route("/api/deviations/<kind>/<key>", methods=["DELETE"])
def unmark_deviation(kind: str, key: str) -> Any:
    """Forget one deviation; ``key`` is the entity's registry ID or the device ID."""
    store_kind, registry_id = _deviation_target(kind, key)
    if store_kind is None:
        return jsonify({"error": "Unknown kind"}), 400
    if not registry_id or not renamer_state["deviations"].unmark(store_kind, registry_id):
        return jsonify({"error": "Not marked"}), 404
    return jsonify({"success": True})


@app.route("/api/deviations/<kind>/<key>", methods=["PATCH"])
def annotate_deviation(kind: str, key: str) -> Any:
    """Store a note saying why a name is kept (body: ``note``)."""
    store_kind, registry_id = _deviation_target(kind, key)
    if store_kind is None:
        return jsonify({"error": "Unknown kind"}), 400
    data = request.get_json(silent=True)
    note = data.get("note") if isinstance(data, dict) else None
    if not isinstance(note, str):
        return jsonify({"error": "note must be a string"}), 400
    if not registry_id or not renamer_state["deviations"].set_note(store_kind, registry_id, sanitize_string(note, 500)):
        return jsonify({"error": "Not marked"}), 404
    return jsonify({"success": True})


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
        # Entities renamed on their own, alone or next to devices in a batch.
        if any(item.get("entity_id") == entity_id for item in job.get("payload", {}).get("entities", [])):
            return job
        if job.get("type") == "execute_direct":
            continue
        for device_id in _job_device_ids(job):
            if device_id == own_device_id:
                return job
            # Device-less helpers are renamed with the device they wrap.
            if not own_device_id and restructurer and entity_id in device_entity_scope(restructurer, device_id):
                return job
    return None


@app.route("/api/rename_entity", methods=["POST"])
def rename_entity():
    """Rename one entity right away; see ``_rename_entity_async``."""
    return _run_async(_rename_entity_async())


async def _rename_entity_async():
    """Rename one entity right away, planned like in the hierarchy view.

    Body: ``{"entity_id": ..., "suffix": optional edit}``; with
    ``"reset_name": true`` instead, only the user's name is removed, so HA
    shows the integration's name again, and the ID stays.
    """
    data = request.json
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON input"}), 400
    entity_id = sanitize_entity_id(data.get("entity_id"))
    if not entity_id:
        return jsonify({"error": "Invalid entity_id"}), 400
    suffix = data.get("suffix")
    if suffix is not None and not isinstance(suffix, str):
        return jsonify({"error": "Invalid suffix"}), 400

    # This endpoint writes immediately, outside the serial job worker. Refuse
    # while a queued or running job is about to rename the same entity.
    busy_job = _unfinished_job_for_entity(entity_id)
    if busy_job:
        return (
            jsonify({"error": "A rename involving this entity is already in progress", "job_id": busy_job["job_id"]}),
            409,
        )

    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    try:
        ws = HomeAssistantWebSocket(_ws_url(), token)
        await ws.connect()
        try:
            await init_client()
            restructurer = renamer_state["restructurer"]
            await restructurer.load_structure(ws)
            if entity_id not in restructurer.entities:
                return jsonify({"error": f"Unknown entity {entity_id}"}), 404
            dependency_updater = DependencyUpdater(base_url, token)
            if data.get("reset_name") is True:
                plan = plan_name_reset(restructurer, entity_id)
            else:
                item = {"entity_id": entity_id, **({"suffix": sanitize_name(suffix)} if suffix is not None else {})}
                states = await dependency_updater.get_states()
                [plan] = _plan_entity_items(restructurer, [item], _states_by_id(states))
            if not plan.changed:
                return jsonify({"success": True, "skipped": True, "message": "No changes needed"})
            if plan.conflict:
                return jsonify({"error": f"{plan.new_id} is already used by another entity"}), 409

            applied = await _apply_entity_plans(EntityRegistry(ws), restructurer, [plan], _NullJobContext())
            if applied["failed"]:
                return jsonify({"error": applied["failed"][0]["error"]}), 500
            logger.info("Renamed entity: %s -> %s (%s)", plan.old_id, plan.new_id, plan.name)
            response_data: dict[str, Any] = {
                "success": True,
                "old_entity_id": plan.old_id,
                "new_entity_id": plan.new_id,
                "new_friendly_name": plan.name,
                "new_name": plan.new_name,
            }
            if applied["rename_pairs"]:
                try:
                    await restructurer.load_structure(ws)
                    references = await _update_entity_references(
                        dependency_updater,
                        ReferenceUpdater(dependency_updater, LovelaceUpdater(ws)),
                        applied["rename_pairs"],
                        await dependency_updater.get_states(),
                        _NullJobContext(),
                    )
                    response_data.update(references)
                except Exception as dep_error:  # noqa: BLE001 - the rename itself succeeded
                    logger.error("Error updating references for %s: %s", entity_id, dep_error)
                    response_data["action_required"] = [
                        {"kind": "error", "detail": f"References to {entity_id} were not updated: {dep_error}"}
                    ]
            invalidate_reference_checker_cache()
            return jsonify(response_data)
        finally:
            await ws.disconnect()
    except Exception as error:  # noqa: BLE001 - report the failure to the UI
        logger.error("Error renaming entity %s: %s", entity_id, error)
        return jsonify({"error": str(error)}), 500


@app.route("/api/rename_entities/preview", methods=["POST"])
def preview_entity_renames() -> Any:
    """Plan individual entities without writing; body like ``/api/execute_direct``."""
    items, error = _validate_entity_rename_batch((request.json or {}).get("entities"))
    if error:
        return jsonify({"error": error}), 400
    restructurer = renamer_state["restructurer"]
    if restructurer is None or not restructurer.entities:
        _run_async(load_areas_and_entities())
        restructurer = renamer_state["restructurer"]
    plans = _plan_entity_items(restructurer, items, renamer_state["states_by_id"])
    return jsonify({"entities": [plan.as_dict() for plan in plans]})


@app.route("/api/delete_entity", methods=["POST"])
def delete_entity():
    """Delete an orphaned entity from the registry."""
    return _run_async(_delete_entity_async())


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
    """Enqueue one device rename as a background job and return the job.

    Body like one item of ``/api/rename_devices``. Renaming a device cascades
    to all its entities, which can exceed the Ingress timeout.
    """
    item, error = _parse_device_item(request.json)
    if error:
        return jsonify({"error": error}), 400
    busy = _busy_device_job({item["device_id"]})
    if busy:
        return jsonify({"error": "A rename for this device is already in progress", "job_id": busy["job_id"]}), 409
    job = new_job("rename_device", item, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


def _busy_device_job(device_ids: set[str]) -> Optional[dict[str, Any]]:
    """Return an unfinished job that renames one of ``device_ids``."""
    return next(
        (job for job in renamer_state["job_store"].list_unfinished() if device_ids & _job_device_ids(job)), None
    )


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


def _parse_device_item(item: Any, require_name: bool = True) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Validate one device-rename request item.

    ``base_name`` is the device name without hierarchy; the server renders the
    full name. Without it the current base name is kept; with
    ``reset_device_name`` the integration's name is used instead.
    """
    if not isinstance(item, dict):
        return None, "Each device rename must be an object"
    device_id = sanitize_registry_id(item.get("device_id"))
    if not device_id:
        return None, "Invalid device ID"
    parsed: dict[str, Any] = {"device_id": device_id, **_device_rename_flags(item)}
    if "base_name" in item:
        if not isinstance(item["base_name"], str):
            return None, f"Invalid device name for {device_id}"
        parsed["base_name"] = sanitize_name(item["base_name"])
    if require_name and not parsed.get("reset_device_name") and not parsed.get("base_name"):
        return None, f"Invalid device name for {device_id}"
    entity_suffixes, error = _validated_entity_suffixes(item.get("entity_suffixes"))
    if error:
        return None, error
    if entity_suffixes:
        parsed["entity_suffixes"] = entity_suffixes
    expected, error = _validated_expected_plan(item.get("expected"))
    if error:
        return None, error
    if expected is not None:
        parsed["expected"] = expected
    return parsed, None


def _validated_expected_plan(raw: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Validate the preview a device rename was approved with.

    ``new_name`` is the device name and ``entity_ids`` maps each entity whose
    ID changes to its new ID. The job refuses to run a plan that differs.
    """
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "expected must be an object"
    expected: dict[str, Any] = {}
    if "new_name" in raw:
        if not isinstance(raw["new_name"], str) or len(raw["new_name"]) > 255:
            return None, "Invalid expected device name"
        expected["new_name"] = raw["new_name"]
    if "entity_ids" in raw:
        entity_ids = raw["entity_ids"]
        if not isinstance(entity_ids, dict) or len(entity_ids) > MAX_BATCH_ENTITY_RENAMES:
            return None, "Invalid expected entity IDs"
        for old_id, new_id in entity_ids.items():
            valid_new = isinstance(new_id, str) and sanitize_entity_id(new_id) == new_id
            if sanitize_entity_id(old_id) != old_id or not valid_new:
                return None, f"Invalid expected entity ID for {old_id}"
        expected["entity_ids"] = dict(entity_ids)
    return expected, None


# Reset options a batch applies to its entities without a device.
_ENTITY_BATCH_FLAGS = ("reset_entity_ids", "reset_entity_names")


def _validated_rename_batch(data: Any, require_name: bool = True) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Validate a batch of device renames and renames of entities without a device.

    Body: ``{"devices": [...], "entities": [{"entity_id", "suffix"?}],
    "entity_options": {"reset_entity_ids"?, "reset_entity_names"?}}``; either
    list may be empty, not both. Returns the payload a job stores.
    """
    if not isinstance(data, dict):
        return None, "Invalid JSON input"
    raw_devices = data.get("devices", [])
    raw_entities = data.get("entities") or []
    if not isinstance(raw_devices, list):
        return None, "devices must be a list"
    if not isinstance(raw_entities, list):
        return None, "entities must be a list"
    if not raw_devices and not raw_entities:
        return None, "Select at least one device or entity"
    devices: list[dict[str, Any]] = []
    if raw_devices:
        devices, error = _validated_device_renames({"devices": raw_devices}, require_name)
        if error:
            return None, error
    payload: dict[str, Any] = {"devices": devices}
    if raw_entities:
        entities, error = _validate_entity_rename_batch(raw_entities)
        if error:
            return None, error
        options = data.get("entity_options")
        options = {} if options is None else options
        if not isinstance(options, dict):
            return None, "entity_options must be an object"
        payload["entities"] = entities
        payload["entity_options"] = {flag: True for flag in _ENTITY_BATCH_FLAGS if options.get(flag) is True}
    return payload, None


def _validated_device_renames(
    data: Any, require_name: bool = True
) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
    """Validate a multi-device rename request."""
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        return None, "devices must be a list"
    if not data["devices"]:
        return None, "Select at least one device"
    devices = []
    seen = set()
    for raw in data["devices"]:
        item, error = _parse_device_item(raw, require_name)
        if error:
            return None, error
        if item["device_id"] in seen:
            return None, f"Device {item['device_id']} appears more than once"
        seen.add(item["device_id"])
        devices.append(item)
    return devices, None


def _request_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Return what a job result keeps of its request, so it can be retried."""
    return {key: item[key] for key in ("base_name", "entity_suffixes") if key in item} | _device_rename_flags(item)


def _device_request(item: dict[str, Any]) -> DeviceRequest:
    """Turn a validated device item into a planner request."""
    return DeviceRequest(
        device_id=item["device_id"],
        base_name=item.get("base_name"),
        reset_device_name=item.get("reset_device_name") is True,
        options=RenameOptions(
            reset_entity_ids=item.get("reset_entity_ids") is True,
            reset_entity_names=item.get("reset_entity_names") is True,
            suffixes=item.get("entity_suffixes") or {},
        ),
    )


@app.route("/api/rename_devices", methods=["POST"])
def rename_devices() -> Any:
    """Enqueue device renames and renames of entities without a device as one job."""
    payload, error = _validated_rename_batch(request.json)
    if error:
        return jsonify({"error": error}), 400

    requested_ids = {item["device_id"] for item in payload["devices"]}
    busy = _busy_device_job(requested_ids)
    if busy:
        return (
            jsonify(
                {
                    "error": "A rename for one or more selected devices is already in progress",
                    "device_ids": sorted(requested_ids & _job_device_ids(busy)),
                    "job_id": busy["job_id"],
                }
            ),
            409,
        )

    entity_ids = [item["entity_id"] for item in payload.get("entities", [])]
    busy_entities = [entity_id for entity_id in entity_ids if _unfinished_job_for_entity(entity_id)]
    if busy_entities:
        error = "A rename involving selected entities is already in progress"
        return jsonify({"error": error, "entity_ids": busy_entities}), 409

    job = new_job("rename_devices", payload, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


@app.route("/api/rename_devices/preview", methods=["POST"])
def preview_device_renames() -> Any:
    """Preview device renames with the planner the rename jobs run.

    Items as for ``/api/rename_devices``; an empty or missing ``base_name``
    is allowed here so the UI can preview while the user types.
    """
    payload, error = _validated_rename_batch(request.json, require_name=False)
    if error:
        return jsonify({"error": error}), 400
    return _run_async(_preview_device_renames_async(payload))


async def _preview_device_renames_async(payload: dict[str, Any]) -> Any:
    """Plan every requested device and entity rename from the loaded snapshot."""
    try:
        await init_client()
        if not renamer_state["restructurer"].devices:
            await load_areas_and_entities()
        restructurer = renamer_state["restructurer"]
        mappings = _suffix_mappings()
        z2m_names = await _z2m_names()
        states_by_id = renamer_state["states_by_id"]
        devices = [
            _preview_device_rename(restructurer, item, states_by_id, mappings, z2m_names)
            for item in payload["devices"]
        ]
        entities = _plan_entity_items(
            restructurer, payload.get("entities", []), states_by_id, payload.get("entity_options")
        )
        return jsonify({"devices": devices, "entities": [plan.as_dict() for plan in entities]})
    except Exception as error:  # noqa: BLE001 - report the failure to the review dialog
        logger.exception("Device rename preview failed")
        return jsonify({"error": str(error)}), 500


def _preview_device_rename(
    restructurer: EntityRestructurer,
    item: dict[str, Any],
    states_by_id: dict[str, dict[str, Any]],
    suffix_mappings: dict[str, str],
    z2m_names: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Plan one device rename without writing anything to Home Assistant.

    ``z2m_names`` maps Zigbee2MQTT IEEE addresses to their current names; Z2M
    devices then report the name the rename job will give them.
    """
    device_id = item["device_id"]
    try:
        plan = plan_device(restructurer, _device_request(item), states_by_id, suffix_mappings)
    except KeyError:
        return {"device_id": device_id, "error": "Unknown device", "entities": []}
    result = plan.as_dict()
    z2m = _z2m_rename(restructurer, plan, item, z2m_names or {})
    if z2m is not None:
        result["z2m"] = z2m
    return result


def _z2m_rename(
    restructurer: EntityRestructurer, plan: Any, item: dict[str, Any], z2m_names: dict[str, str]
) -> Optional[dict[str, Any]]:
    """Return the Zigbee2MQTT name change a device rename brings, if a Z2M device."""
    device = restructurer.devices.get(plan.device_id, {})
    ieee = extract_z2m_ieee(device)
    if not ieee or ieee not in z2m_names:
        return None
    current = z2m_names[ieee]
    # After a reset without an integration name HA falls back to the model,
    # which is never pushed to Z2M. A name kept on purpose is not synced.
    if restructurer.deviations.has_z2m(plan.device_id):
        return {"current_name": current, "new_name": current, "changed": False, "kept": True}
    if item.get("reset_device_name") and not device.get("name"):
        new = current
    else:
        new = plan.renamed.generate_integration_device_name(plan.device_id, plan.new_name)
    return {"current_name": current, "new_name": new, "changed": new != current}


async def _z2m_names() -> dict[str, str]:
    """Return the cached Zigbee2MQTT names; empty without MQTT."""
    try:
        mqtt_bridge = await _ensure_mqtt_bridge()
        return await mqtt_bridge.get_z2m_names() if mqtt_bridge is not None else {}
    except Exception as error:  # noqa: BLE001 - Z2M must never block a preview
        logger.warning("Z2M name fetch failed: %s", error)
        return {}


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
    # Every reference was rewritten or is listed as a manual follow-up.
    clear = getattr(ctx, "clear_pending_renames", None)
    if clear is not None:
        clear()
    return result


class _WithoutProgress:
    """A job context whose progress belongs to the caller: logs and records still go through."""

    def __init__(self, ctx: Any) -> None:
        """Wrap ``ctx``."""
        self._ctx = ctx

    def progress(self, *args: Any, **kwargs: Any) -> None:
        """Ignore a progress update."""

    def __getattr__(self, name: str) -> Any:
        """Forward everything else, such as ``log`` and ``record_rename``."""
        return getattr(self._ctx, name)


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


class _RenameSession:
    """One Home Assistant connection, state list and registry snapshot.

    A batch renames all its devices through one session instead of
    connecting and loading everything again for every device. The registry
    is reloaded after each device changed it, which is also the snapshot the
    next device plans from.
    """

    def __init__(self) -> None:
        """Create a closed session; ``open`` connects it."""
        self.ws: Optional[HomeAssistantWebSocket] = None
        self.dependency_updater: Optional[DependencyUpdater] = None
        self.reference_updater: Optional[ReferenceUpdater] = None
        self.states: list[dict[str, Any]] = []
        self.structure_fresh = False  # the restructurer holds the current registry

    async def open(self) -> "_RenameSession":
        """Connect and load the registry and states."""
        token = os.getenv("HA_TOKEN")
        self.ws = HomeAssistantWebSocket(_ws_url(), token)
        await self.ws.connect()
        await init_client()
        await self.load_structure()
        self.dependency_updater = DependencyUpdater(os.getenv("HA_URL"), token)
        self.reference_updater = ReferenceUpdater(self.dependency_updater, LovelaceUpdater(self.ws))
        self.states = await self.dependency_updater.get_states()
        return self

    async def load_structure(self) -> None:
        """Reload the registry snapshot from Home Assistant."""
        await renamer_state["restructurer"].load_structure(self.ws)
        self.structure_fresh = True

    async def close(self) -> None:
        """Disconnect; never raises, so it cannot hide the error that led here."""
        if self.ws is None:
            return
        try:
            await self.ws.disconnect()
        except Exception as error:  # noqa: BLE001 - closing is best effort
            logger.warning("Closing the Home Assistant connection failed: %s", error)
        self.ws = None


async def _open_rename_session() -> _RenameSession:
    """Open a rename session, closing it again if loading fails."""
    session = _RenameSession()
    try:
        return await session.open()
    except Exception:
        await session.close()
        raise


def _plan_drift(plan: Any, expected: Optional[dict[str, Any]]) -> Optional[str]:
    """Describe how a plan differs from the preview the user approved, if it does.

    The preview plans from the page's snapshot; Home Assistant may have
    changed since. Only what the user saw is compared: the device name and
    the entity ID changes.
    """
    if not expected:
        return None
    differences = []
    if "new_name" in expected and expected["new_name"] != plan.new_name:
        differences.append(f"device name {expected['new_name']!r} is now {plan.new_name!r}")
    if "entity_ids" in expected:
        actual = {entity.old_id: entity.new_id for entity in plan.entities if entity.new_id != entity.old_id}
        approved = expected["entity_ids"]
        for old_id in sorted(set(actual) | set(approved)):
            if actual.get(old_id) != approved.get(old_id):
                was = approved.get(old_id, "unchanged")
                differences.append(f"{old_id} -> {was} is now {actual.get(old_id, 'unchanged')}")
    if not differences:
        return None
    shown = "; ".join(differences[:3])
    if len(differences) > 3:
        shown += f"; {len(differences) - 3} more"
    return f"Home Assistant changed since the preview ({shown}). Nothing was renamed; review it again."


async def _rename_device(
    payload: dict[str, Any],
    ctx: Any,
    update_references: bool = True,
    session: Optional[_RenameSession] = None,
) -> dict[str, Any]:
    """Run one device rename; see ``rename_device_handler``.

    The whole rename is planned before anything is written, from the same
    planner the preview uses. With ``update_references=False`` the entity ID
    changes are returned as ``rename_pairs`` instead, so a batch rewrites
    every config only once. A batch passes its ``session``; without one the
    rename opens and closes its own.
    """
    device_id = payload["device_id"]
    request_ = _device_request(payload)
    own_session = session is None
    if session is None:
        session = await _open_rename_session()
    try:
        restructurer = renamer_state["restructurer"]
        if not session.structure_fresh:
            await session.load_structure()
        ws = session.ws
        dependency_updater = session.dependency_updater
        reference_updater = session.reference_updater
        cached_states = session.states
        plan = plan_device(restructurer, request_, _states_by_id(cached_states), _suffix_mappings())
        drift = _plan_drift(plan, payload.get("expected"))
        if drift:
            raise RuntimeError(drift)
        device_info = restructurer.devices.get(device_id, {})

        # From here on the registry changes: the next device must reload it.
        session.structure_fresh = False
        device_registry = DeviceRegistry(ws)
        if plan.device_changed and not await device_registry.rename_device(device_id, plan.name_by_user):
            raise RuntimeError("Failed to rename device in Home Assistant")

        # Align the Z2M friendly name with the (new) HA name through the
        # integration template (Z2M devices only, non-fatal, skipped when Z2M
        # already has it). Also without an HA rename, so a batch fixes drift.
        # After a reset without an integration name HA falls back to the
        # model, which must never be pushed to Z2M as a device name.
        z2m_kept = restructurer.deviations.has_z2m(device_id)
        if not z2m_kept and not (request_.reset_device_name and not device_info.get("name")):
            z2m_sync = await _sync_z2m_name(device_registry, device_id, plan.new_name)
        else:
            z2m_sync = {"synced": False, "supported": False, "error": None}

        logger.info("Renaming %d entities of device %s (%s)", len(plan.entities), device_id, plan.new_name)
        applied = await _apply_entity_plans(EntityRegistry(ws), restructurer, plan.entities, ctx)
        await session.load_structure()

        rename_pairs = applied["rename_pairs"]
        references = await _update_entity_references(
            dependency_updater,
            reference_updater,
            rename_pairs if update_references else [],
            cached_states,
            ctx,
        )

        entities_updated = len(applied["renamed"])
        entities_failed = len(applied["failed"])
        verb = "reset to" if request_.reset_device_name else "renamed to"
        message = f"Device {verb}: {plan.new_name}"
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
            "new_name": plan.new_name,
            "entities_updated": entities_updated,
            "entities_failed": entities_failed,
            "entity_errors": [
                {"old_entity_id": item["old_id"], "new_entity_id": item["new_id"], "error": item["error"]}
                for item in applied["failed"]
            ],
            **references,
            "z2m_synced": z2m_sync.get("synced"),
            "z2m_failed": (z2m_sync.get("error") if z2m_sync.get("supported") and not z2m_sync.get("synced") else None),
        }
        if not update_references:
            result["rename_pairs"] = rename_pairs
        return result

    finally:
        if own_session:
            await session.close()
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

    def record_rename(self, old_entity_id: str, new_entity_id: str) -> None:
        """Record an ID change in the batch job."""
        _record_rename(self.parent, old_entity_id, new_entity_id)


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


async def _rename_batch_device(
    item: dict[str, Any],
    index: int,
    total: int,
    ctx: Any,
    session: Optional[_RenameSession],
    results: list[dict[str, Any]],
    rename_pairs: list[tuple[str, str]],
) -> Optional[_RenameSession]:
    """Rename one device of a batch, appending its outcome to ``results``.

    Returns the session for the next device: the same one, or ``None`` after
    a failure, so a dropped connection is not reused for every later device.
    """
    device_id = item["device_id"]
    restructurer = renamer_state["restructurer"]
    device = restructurer.devices.get(device_id, {}) if restructurer is not None else {}
    # The current name, so a reset without a typed name is still readable.
    label = item.get("base_name") or device.get("name_by_user") or device.get("name") or device_id
    child_ctx = _BatchDeviceRenameContext(ctx, index, total + 1, label)
    ctx.log("DEVICE", f"Starting {label}")
    try:
        if session is None:
            session = await _open_rename_session()
        result = await _rename_device(item, child_ctx, update_references=False, session=session)
    except Exception as error:  # noqa: BLE001 - the remaining devices must continue
        logger.exception("Batch rename failed for device %s", device_id)
        results.append(
            {
                "device_id": device_id,
                "new_name": label,
                **_request_fields(item),
                "status": "failed",
                "error": str(error),
            }
        )
        ctx.log("ERROR", f"{label}: {error}")
        ctx.progress(index, total + 1, current=f"Finished {label}")
        if session is not None:
            await session.close()
        return None
    rename_pairs.extend(result.pop("rename_pairs", []))
    status = "warning" if result.get("entities_failed") or result.get("z2m_failed") else "completed"
    results.append(
        {
            "device_id": device_id,
            "new_name": result.get("new_name") or label,
            **_request_fields(item),
            "status": status,
            "result": result,
        }
    )
    ctx.log("DEVICE", f"Finished {label} ({status})")
    ctx.progress(index, total + 1, current=f"Finished {label}")
    return session


async def rename_devices_handler(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Rename multiple devices independently and collect per-device outcomes.

    Configs, groups and dashboards are rewritten once for the whole batch
    after all devices ran, instead of being scanned again for every device.
    """
    devices = job["payload"]["devices"]
    entities = job["payload"].get("entities", [])
    # One step per device, one for all entities without a device.
    total = len(devices) + (1 if entities else 0)
    results = []
    completed = 0
    warnings = 0
    failed = 0
    rename_pairs: list[tuple[str, str]] = []
    ctx.progress(0, total + 1, current="Preparing device renames")
    session: Optional[_RenameSession] = None

    try:
        for index, item in enumerate(devices, start=1):
            session = await _rename_batch_device(item, index, total, ctx, session, results, rename_pairs)
            if results[-1]["status"] == "failed":
                failed += 1
            elif results[-1]["status"] == "warning":
                warnings += 1
            else:
                completed += 1
        if entities:
            ctx.progress(len(devices), total + 1, current=f"Renaming {len(entities)} entities without a device")
            if session is None:
                session = await _open_rename_session()
            elif not session.structure_fresh:
                await session.load_structure()
            entity_outcome = await _rename_batch_entities(entities, job["payload"].get("entity_options"), ctx, session)
            rename_pairs += entity_outcome.pop("rename_pairs")
    finally:
        if session is not None:
            await session.close()

    ctx.progress(total, total + 1, current="Updating references")
    rename_pairs = _pending_renames(ctx, rename_pairs)
    try:
        references = await _update_batch_references(rename_pairs, ctx)
    except Exception as error:  # noqa: BLE001 - the device renames already happened
        logger.exception("Reference update failed for device batch")
        detail = f"References to the renamed entities were not updated: {error}. They are retried at the next start."
        references = {
            "dependencies_updated": 0,
            "dependency_errors": [{"error": str(error)}],
            "dashboards_updated": [],
            "dashboard_manual_updates": [],
            "action_required": [{"kind": "error", "detail": detail}],
        }
        ctx.log("ACTION", detail)
    ctx.progress(total + 1, total + 1, current="Done")

    message = f"{completed} devices renamed" if devices else ""
    if warnings:
        message += f", {warnings} with warnings"
    if failed:
        message += f", {failed} failed"
    if entities:
        entity_message = f"{len(entity_outcome['renamed'])} entities without a device renamed"
        if entity_outcome["failed"]:
            entity_message += f", {len(entity_outcome['failed'])} failed"
        message = f"{message}; {entity_message}" if message else entity_message
    message += _action_summary(references["action_required"])
    reference_warnings = len(references["action_required"])
    entities_failed = len(entity_outcome["failed"]) if entities else 0
    return {
        "success": failed == 0 and entities_failed == 0,
        "message": message,
        "completed": completed,
        "warnings": warnings,
        "failed": failed,
        "reference_warnings": reference_warnings,
        "devices": results,
        **({"entities": entity_outcome} if entities else {}),
        **references,
    }


async def _rename_batch_entities(
    items: list[dict[str, Any]], flags: Optional[dict[str, bool]], ctx: Any, session: _RenameSession
) -> dict[str, Any]:
    """Rename the entities without a device of a batch; return the outcome.

    They are planned like in the review, with the batch's reset options.
    ``rename_pairs`` holds the ID changes for the batch's reference update.
    """
    restructurer = renamer_state["restructurer"]
    unknown = [
        {"entity_id": item["entity_id"], "error": "Unknown entity"}
        for item in items
        if item["entity_id"] not in restructurer.entities
    ]
    plans = _plan_entity_items(restructurer, items, _states_by_id(session.states), flags)
    applied = await _apply_entity_plans(EntityRegistry(session.ws), restructurer, plans, _WithoutProgress(ctx))
    session.structure_fresh = False
    for item in unknown:
        ctx.log("ERROR", f"{item['entity_id']}: {item['error']}")
    renamed = applied["renamed"]
    return {
        "renamed": [{"old_id": plan.old_id, "new_id": plan.new_id, "name": plan.new_name} for plan in renamed],
        "skipped": [plan.old_id for plan in applied["skipped"]],
        "failed": unknown + [{"entity_id": item["old_id"], "error": item["error"]} for item in applied["failed"]],
        "rename_pairs": applied["rename_pairs"],
    }


def _finishing_references(handler: Any) -> Any:
    """Wrap a rename handler: on an error, still rewrite references of changed IDs.

    Entities HA already renamed keep their new IDs whatever fails later, so
    their references are updated before the error is reported. If that fails
    too, the job keeps its record and the next start retries it.
    """

    async def wrapped(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
        try:
            return await handler(job, ctx)
        except Exception as error:
            rename_pairs = _pending_renames(ctx, [])
            if not rename_pairs:
                raise
            ctx.log("ERROR", f"{error}; updating references of {len(rename_pairs)} renamed entities")
            try:
                await _update_batch_references(rename_pairs, ctx)
            except Exception as reference_error:  # noqa: BLE001 - report the original error
                logger.exception("Reference update after a failed job failed")
                raise RuntimeError(
                    f"{error}. References to {len(rename_pairs)} renamed entities were not updated "
                    f"({reference_error}); they are retried at the next start."
                ) from error
            raise RuntimeError(f"{error}. References to {len(rename_pairs)} renamed entities were updated.") from error

    return wrapped


async def update_references_handler(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Rewrite references for ID changes a job could not finish before a restart.

    The changes are the job's own pending record, so a second interruption
    leaves them for the next start again.
    """
    rename_pairs = _pending_renames(ctx, [])
    ctx.progress(0, 1, current=f"Updating references of {len(rename_pairs)} renamed entities")
    references = await _update_batch_references(rename_pairs, ctx)
    ctx.progress(1, 1, current="Done")
    message = f"Updated references of {len(rename_pairs)} entities renamed before a restart"
    message += _action_summary(references["action_required"])
    return {"success": True, "message": message, "rename_pairs": rename_pairs, **references}


def _recover_pending_references() -> None:
    """Queue a reference update for every finished job that left ID changes behind.

    Run at start, after interrupted jobs were marked failed: a restart, or a
    job whose own last-chance reference update failed, leaves its record.
    """
    for job in renamer_state["job_store"].list_jobs():
        pending = job.get(PENDING_REFERENCES) or []
        if not pending or job.get("state") not in TERMINAL_STATES:
            continue
        recovery = new_job("update_references", {"interrupted_job_id": job["job_id"]}, job_id=uuid.uuid4().hex)
        recovery[PENDING_REFERENCES] = pending
        renamer_state["job_store"].save(recovery)
        renamer_state["worker"].enqueue(recovery)
        # The interrupted job hands its record over to the follow-up job.
        job[PENDING_REFERENCES] = []
        job["error"] = (
            f"{job.get('error') or 'Interrupted'}. References to its {len(pending)} renamed entities "
            f"are updated by job {recovery['job_id']}."
        )
        renamer_state["job_store"].save(job)
        logger.info("Queued reference update %s for interrupted job %s", recovery["job_id"], job["job_id"])


renamer_state["worker"].register("update_references", update_references_handler)
renamer_state["worker"].register("execute_direct", _finishing_references(execute_direct_handler))
renamer_state["worker"].register("rename_device", _finishing_references(rename_device_handler))
renamer_state["worker"].register("rename_devices", _finishing_references(rename_devices_handler))


@app.route("/api/sync_z2m_name", methods=["POST"])
def sync_z2m_name():
    """Gleicht den Z2M-friendly_name eines Geräts an seinen HA-Namen an (kein HA-Rename)."""
    return _run_async(_sync_z2m_name_request_async())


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
    return _run_async(_get_hierarchy_async())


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
    """Return areas, devices and entities, each entity with its planned rename.

    The plans come from the same planner as previews and jobs, so the list
    marks exactly the entities a rename would change.
    """
    try:
        await load_areas_and_entities()
        restructurer = renamer_state["restructurer"]
        states_by_id = renamer_state["states_by_id"]
        floors = [{"id": floor_id, "name": floor.get("name", "")} for floor_id, floor in restructurer.floors.items()]
        areas = [
            {"id": area_id, "name": area.get("name", ""), "floor_id": area.get("floor_id")}
            for area_id, area in restructurer.areas.items()
        ]
        z2m_names = await _z2m_names()
        devices = [
            _hierarchy_device(restructurer, device_id, device, z2m_names)
            for device_id, device in restructurer.devices.items()
        ]

        mappings = _suffix_mappings()
        entity_ids = list(restructurer.entities)
        captured = capture_suffixes(restructurer, entity_ids, states_by_id)
        plans = plan_entities(restructurer, entity_ids, states_by_id, captured, mappings=mappings)
        entities = [
            _hierarchy_entity(restructurer, plan, captured[plan.old_id], states_by_id, mappings) for plan in plans
        ]
        return jsonify(
            {
                "floors": floors,
                "areas": areas,
                "devices": devices,
                "entities": entities,
                "stats": {"area_count": len(areas), "device_count": len(devices), "entity_count": len(entities)},
            }
        )
    except Exception as e:  # noqa: BLE001 - report the failure to the UI
        logger.exception("Error getting hierarchy")
        return jsonify({"error": str(e)}), 500


def _hierarchy_device(
    restructurer: EntityRestructurer, device_id: str, device: dict[str, Any], z2m_names: dict[str, str]
) -> dict[str, Any]:
    """Describe one device for the hierarchy view."""
    name = device.get("name_by_user") or device.get("name") or device.get("model") or ""
    base_name = restructurer.device_base_name(device_id)
    # Integration domains from identifiers like ["homekit_controller:accessory-id", "x"].
    integrations: list[str] = []
    for identifier in device.get("identifiers", []):
        if isinstance(identifier, (list, tuple)) and identifier:
            domain = str(identifier[0]).split(":")[0]
            if domain and domain not in integrations:
                integrations.append(domain)
    domains = [
        entity_id.partition(".")[0]
        for entity_id, entity in restructurer.entities.items()
        if entity.get("device_id") == device_id
    ]
    z2m_ieee = extract_z2m_ieee(device)
    z2m_current = z2m_names.get(z2m_ieee) if z2m_ieee else None
    z2m_expected = restructurer.generate_integration_device_name(device_id, name) if z2m_ieee else None
    z2m_kept = bool(z2m_ieee) and restructurer.deviations.has_z2m(device_id)
    template_name = restructurer.generate_device_name(device_id, base_name)
    deviation = template_name != name and restructurer.deviations.has_device(device_id)
    return {
        "id": device_id,
        "name": name,
        "base_name": base_name,
        "suggested_name": name if deviation else template_name,
        "deviation": deviation,  # kept on purpose although the template differs
        "deviation_marked": restructurer.deviations.has_device(device_id),
        "template_name": template_name,
        "area_id": device.get("area_id"),
        "manufacturer": device.get("manufacturer"),
        "model": device.get("model"),
        "integrations": integrations,
        "device_type": _device_type_from_domains(domains),
        "disabled_by": device.get("disabled_by"),
        "is_z2m": bool(z2m_ieee),
        "z2m_current_name": z2m_current,
        "z2m_expected_name": z2m_expected,
        # A Zigbee2MQTT name kept on purpose is not drift.
        "z2m_drift": bool(z2m_ieee and z2m_current is not None and z2m_current != z2m_expected and not z2m_kept),
        "z2m_kept": z2m_kept,
    }


def _hierarchy_entity(
    restructurer: EntityRestructurer,
    plan: EntityPlan,
    suffixes: Any,
    states_by_id: dict[str, dict[str, Any]],
    mappings: dict[str, str],
) -> dict[str, Any]:
    """Describe one entity and its planned rename for the hierarchy view."""
    entity_id = plan.old_id
    info = restructurer.entities[entity_id]
    device_id = info.get("device_id")
    device = restructurer.devices.get(device_id, {}) if device_id else {}
    state = states_by_id.get(entity_id)
    # Restored by HA but no longer provided, or neither state nor disabled.
    is_orphan = bool(state.get("attributes", {}).get("restored")) if state else info.get("disabled_by") is None
    return {
        "id": entity_id,
        "registry_id": info.get("id", ""),
        "device_id": device_id,
        "area_id": info.get("area_id") or device.get("area_id"),
        "device_class": info.get("device_class") or info.get("original_device_class"),
        "original_name": effective_registry_name(info),  # name HA shows now
        "user_name": info.get("name"),  # the user's name stored in HA, or None
        "base_name": suffixes.current,  # suffix as stored; key for learned translations
        "native_base_name": suffixes.native,  # the integration's suffix, for "revert"
        "suffix": plan.suffix,  # suffix the plan uses, translations applied
        "mapped_suffix": suffix_mapping(mappings, suffixes.current, entity_id.partition(".")[0]),
        "suggested_name": plan.new_name,  # name HA shows after applying
        "suggested_entity_id": plan.new_id,
        "needs_rename": plan.changed,
        "id_conflict": plan.conflict,
        "deviation": plan.deviation,  # kept on purpose although the template differs
        "deviation_marked": restructurer.deviations.has_entity(info.get("id")),
        "template_entity_id": plan.template_id,
        "template_name": plan.template_name,
        "disabled_by": info.get("disabled_by"),
        "labels": info.get("labels", []),
        "platform": info.get("platform"),
        "is_orphan": is_orphan,
    }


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
    return _run_async(_swap_devices_async())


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
    return _run_async(_swap_propose_async())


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
    _recover_pending_references()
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
