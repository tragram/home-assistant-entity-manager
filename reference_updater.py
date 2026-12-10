"""Coordinate entity reference updates across Home Assistant configuration."""

from typing import Any, Collection, Dict, List, Optional, Tuple

from dependency_updater import DependencyUpdater
from lovelace_updater import LovelaceUpdater


class ReferenceUpdater:
    """Update entity references in configuration and Lovelace dashboards."""

    # search/related item types that can hold entity references we rewrite.
    CONFIG_KINDS = ("automation", "script", "scene")

    def __init__(self, dependencies: DependencyUpdater, lovelace: LovelaceUpdater) -> None:
        """Initialize the updater with REST and WebSocket clients."""
        self.dependencies = dependencies
        self.lovelace = lovelace

    async def update_all(
        self,
        old_entity_id: str,
        new_entity_id: str,
        cached_states: Optional[List[Dict[str, Any]]] = None,
        script_config_ids: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Replace one entity ID in editable HA configuration and dashboards."""
        extra = {"script_config_ids": script_config_ids} if script_config_ids else {}
        dependencies = await self.dependencies.update_all_dependencies(
            old_entity_id,
            new_entity_id,
            cached_states,
            **extra,
        )
        dashboard_results = await self.update_dashboards([(old_entity_id, new_entity_id)])

        return {
            "dependencies": dependencies,
            "dashboards": dashboard_results,
        }

    async def update_dashboards(self, rename_pairs: List[Tuple[str, str]]) -> Dict[str, Any]:
        """Apply a complete rename batch to each dashboard atomically."""
        dashboards = await self.lovelace.update_dashboard_renames(rename_pairs)
        manual_dashboards = await self.lovelace.scan_renames(rename_pairs)
        return {"updated": dashboards, "manual": manual_dashboards}

    async def scan_config_renames(
        self,
        rename_pairs: List[Tuple[str, str]],
        candidates: Optional[Collection[str]] = None,
    ) -> List[Dict[str, str]]:
        """Find automations, scripts and scenes that still use an old entity ID.

        HA's search sees every loaded config, including YAML and package ones
        its config API cannot edit. Call it after the automatic update: only
        configs that could not be rewritten (``candidates``, by entity ID; all
        of them when ``None``) are reported, as a manual to-do list.
        """
        if candidates is not None and not candidates:
            return []
        results: List[Dict[str, str]] = []
        for old, new in rename_pairs:
            related = await self.lovelace.ws.search_related("entity", old)
            for kind in self.CONFIG_KINDS:
                for config_entity_id in related.get(kind, []):
                    if candidates is None or config_entity_id in candidates:
                        results.append({"kind": kind, "target": config_entity_id, "old": old, "new": new})
        return results
