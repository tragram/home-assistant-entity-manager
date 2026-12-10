"""Renames must make every reference they could not update obvious."""

import asyncio

import pytest

from reference_updater import ReferenceUpdater
import web_ui


class FakeWebSocket:
    """Answer HA's search/related with fixed results, or fail."""

    def __init__(self, related=None, error=None) -> None:
        self.related = related or {}
        self.error = error

    async def search_related(self, item_type: str, item_id: str) -> dict:
        if self.error:
            raise self.error
        return self.related.get(item_id, {})


class FakeLovelace:
    """Report one YAML dashboard that still uses the old ID."""

    def __init__(self, ws: FakeWebSocket, manual=None) -> None:
        self.ws = ws
        self.manual = manual or []

    async def update_dashboard_renames(self, rename_pairs) -> list:
        return []

    async def scan_renames(self, rename_pairs) -> list:
        return self.manual


class FakeDependencies:
    """Return a fixed dependency update result, or fail."""

    def __init__(self, result=None, error=None) -> None:
        self.result = result
        self.error = error

    async def update_all_dependencies_batch(self, rename_pairs, states, script_config_ids=None) -> dict:
        if self.error:
            raise self.error
        return self.result


class RecordingContext:
    """Collect job log entries."""

    def __init__(self) -> None:
        self.logs = []

    def progress(self, *args, **kwargs) -> None:
        """Ignore progress updates."""

    def log(self, step: str, message: str) -> None:
        self.logs.append((step, message))


def dependency_result(**overrides) -> dict:
    result = {
        "scenes": {"success": [], "failed": []},
        "scripts": {"success": [], "failed": []},
        "automations": {"success": ["automation.ui_made"], "failed": []},
        "groups": {"success": [], "failed": []},
        "total_success": 1,
        "total_failed": 0,
        "errors": [],
        "not_editable": [{"kind": "automations", "id": "automation.from_yaml"}],
    }
    result.update(overrides)
    return result


PAIRS = [("light.old", "light.new")]


def run(dependencies, ws, manual=None):
    ctx = RecordingContext()
    references = asyncio.run(
        web_ui._update_entity_references(
            dependencies,
            ReferenceUpdater(dependencies, FakeLovelace(ws, manual)),
            PAIRS,
            [],
            ctx,
        )
    )
    return references, ctx


@pytest.fixture(autouse=True)
def no_registry(monkeypatch):
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", None)


def test_yaml_config_still_using_old_id_requires_action() -> None:
    """A non-editable automation that references the entity is a to-do item."""
    ws = FakeWebSocket({"light.old": {"automation": ["automation.ui_made", "automation.from_yaml"]}})

    references, ctx = run(FakeDependencies(dependency_result()), ws)

    assert references["action_required"] == [
        {"kind": "automation", "target": "automation.from_yaml", "old": "light.old", "new": "light.new"}
    ]
    assert ("ACTION", "automation automation.from_yaml: replace light.old with light.new") in ctx.logs


def test_unrelated_yaml_config_is_not_reported() -> None:
    """Non-editable configs that do not use the entity need nothing."""
    references, _ = run(FakeDependencies(dependency_result()), FakeWebSocket())

    assert references["action_required"] == []


def test_failed_update_reports_every_remaining_reference() -> None:
    """When the update itself fails, every config still using the ID is listed."""
    ws = FakeWebSocket({"light.old": {"script": ["script.any"], "scene": ["scene.any"]}})

    references, _ = run(FakeDependencies(error=RuntimeError("HA unavailable")), ws)

    assert [item["target"] for item in references["action_required"]] == ["script.any", "scene.any"]


def test_unknown_state_is_reported_when_search_fails() -> None:
    """Being unable to check is itself something the user must know about."""
    references, _ = run(FakeDependencies(dependency_result()), FakeWebSocket(error=RuntimeError("no search")))

    [item] = references["action_required"]
    assert item["kind"] == "error"
    assert "no search" in item["detail"]


def test_failed_groups_and_yaml_dashboards_require_action() -> None:
    result = dependency_result(groups={"success": [], "failed": ["group.lights"]}, not_editable=[])
    manual = [{"dashboard": "wall-panel", "old": "light.old", "new": "light.new"}]

    references, _ = run(FakeDependencies(result), FakeWebSocket(), manual)

    assert references["action_required"] == [
        {"kind": "group", "target": "group.lights", "detail": "update failed"},
        {"kind": "dashboard", "target": "wall-panel", "old": "light.old", "new": "light.new"},
    ]


def test_action_summary_is_part_of_the_message() -> None:
    assert web_ui._action_summary([]) == ""
    assert web_ui._action_summary([{"kind": "error"}]) == "; action required: 1 manual update"
