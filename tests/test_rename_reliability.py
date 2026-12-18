"""Tests for rename reliability: pending reference updates, recovery and preview drift."""

import asyncio
from types import SimpleNamespace

import pytest

from jobs import (
    PENDING_REFERENCES,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_RUNNING,
    TERMINAL_STATES,
    JobContext,
    JobStore,
    JobWorker,
    new_job,
)
import web_ui

NO_REFERENCES = {
    "dependencies_updated": 0,
    "dependency_errors": [],
    "dashboards_updated": [],
    "dashboard_manual_updates": [],
    "action_required": [],
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A job store and an unstarted worker in place of the app's own."""
    job_store = JobStore(str(tmp_path), terminal_states=TERMINAL_STATES)
    monkeypatch.setitem(web_ui.renamer_state, "job_store", job_store)
    monkeypatch.setitem(web_ui.renamer_state, "worker", JobWorker(job_store))
    return job_store


def _context(store, job_type="rename_devices", payload=None):
    job = new_job(job_type, payload or {}, job_id=f"{job_type}-job")
    store.save(job)
    return job, JobContext(job, store)


# --------------------------------------------------------------------------- #
# Recording ID changes
# --------------------------------------------------------------------------- #


def test_recorded_renames_survive_in_the_stored_job(store):
    job, ctx = _context(store)

    ctx.record_rename("light.old", "light.new")

    assert store.load(job["job_id"])[PENDING_REFERENCES] == [["light.old", "light.new"]]
    assert ctx.pending_renames() == [("light.old", "light.new")]
    ctx.clear_pending_renames()
    assert store.load(job["job_id"])[PENDING_REFERENCES] == []


def test_reconcile_returns_the_interrupted_jobs(store):
    store.save(new_job("t", {}, job_id="running") | {"state": STATE_RUNNING})
    store.save(new_job("t", {}, job_id="done") | {"state": STATE_COMPLETED})

    interrupted = JobWorker(store).reconcile_on_start()

    assert [job["job_id"] for job in interrupted] == ["running"]


def test_batch_updates_references_of_a_device_that_failed_after_renaming(store, monkeypatch):
    """IDs a failing device already changed still get their references rewritten."""

    async def fake_rename_device(payload, ctx, update_references=True, session=None):
        ctx.record_rename(f"light.{payload['device_id']}_old", f"light.{payload['device_id']}_new")
        if payload["device_id"] == "dev2":
            raise RuntimeError("connection lost")
        pair = (f"light.{payload['device_id']}_old", f"light.{payload['device_id']}_new")
        return {"entities_failed": 0, "rename_pairs": [pair]}

    class FakeSession:
        async def close(self):
            pass

    async def fake_open_session():
        return FakeSession()

    reference_calls = []

    async def fake_references(rename_pairs, ctx):
        reference_calls.append(list(rename_pairs))
        ctx.clear_pending_renames()
        return dict(NO_REFERENCES)

    monkeypatch.setattr(web_ui, "_rename_device", fake_rename_device)
    monkeypatch.setattr(web_ui, "_open_rename_session", fake_open_session)
    monkeypatch.setattr(web_ui, "_update_batch_references", fake_references)
    job, ctx = _context(store, payload={"devices": [{"device_id": "dev1"}, {"device_id": "dev2"}]})

    result = asyncio.run(web_ui.rename_devices_handler(job, ctx))

    assert result["failed"] == 1
    assert reference_calls == [[("light.dev1_old", "light.dev1_new"), ("light.dev2_old", "light.dev2_new")]]
    assert store.load(job["job_id"])[PENDING_REFERENCES] == []


# --------------------------------------------------------------------------- #
# Recovery
# --------------------------------------------------------------------------- #


def test_start_queues_a_reference_update_for_an_interrupted_job(store):
    interrupted = new_job("rename_devices", {}, job_id="interrupted") | {
        "state": STATE_RUNNING,
        PENDING_REFERENCES: [["light.a", "light.b"]],
    }
    store.save(interrupted)
    store.save(new_job("rename_device", {}, job_id="clean") | {"state": STATE_RUNNING})

    web_ui.renamer_state["worker"].reconcile_on_start()
    web_ui._recover_pending_references()

    recovery = [job for job in store.list_jobs() if job["type"] == "update_references"]
    assert len(recovery) == 1
    assert recovery[0][PENDING_REFERENCES] == [["light.a", "light.b"]]
    assert recovery[0]["payload"] == {"interrupted_job_id": "interrupted"}
    assert web_ui.renamer_state["worker"].queue.get_nowait() == recovery[0]["job_id"]
    original = store.load("interrupted")
    assert original["state"] == STATE_FAILED
    assert original[PENDING_REFERENCES] == []
    assert recovery[0]["job_id"] in original["error"]


def test_recovery_job_rewrites_the_recorded_references(store, monkeypatch):
    calls = []

    async def fake_references(rename_pairs, ctx):
        calls.append(list(rename_pairs))
        ctx.clear_pending_renames()
        return dict(NO_REFERENCES)

    monkeypatch.setattr(web_ui, "_update_batch_references", fake_references)
    job, ctx = _context(store, "update_references")
    ctx.record_rename("light.a", "light.b")

    result = asyncio.run(web_ui.update_references_handler(job, ctx))

    assert calls == [[("light.a", "light.b")]]
    assert result["rename_pairs"] == [("light.a", "light.b")]


def test_failing_job_still_updates_references_of_renamed_entities(store, monkeypatch):
    calls = []

    async def failing_handler(job, ctx):
        ctx.record_rename("light.a", "light.b")
        raise RuntimeError("websocket closed")

    async def fake_references(rename_pairs, ctx):
        calls.append(list(rename_pairs))
        ctx.clear_pending_renames()
        return dict(NO_REFERENCES)

    monkeypatch.setattr(web_ui, "_update_batch_references", fake_references)
    job, ctx = _context(store, "rename_device")

    with pytest.raises(RuntimeError, match="websocket closed. References to 1 renamed entities were updated"):
        asyncio.run(web_ui._finishing_references(failing_handler)(job, ctx))
    assert calls == [[("light.a", "light.b")]]


def test_failing_reference_update_keeps_the_record_for_the_next_start(store, monkeypatch):
    async def failing_handler(job, ctx):
        ctx.record_rename("light.a", "light.b")
        raise RuntimeError("websocket closed")

    async def failing_references(rename_pairs, ctx):
        raise RuntimeError("HA unreachable")

    monkeypatch.setattr(web_ui, "_update_batch_references", failing_references)
    job, ctx = _context(store, "rename_device")

    with pytest.raises(RuntimeError, match="retried at the next start"):
        asyncio.run(web_ui._finishing_references(failing_handler)(job, ctx))
    assert store.load(job["job_id"])[PENDING_REFERENCES] == [["light.a", "light.b"]]


def test_handler_error_without_renames_is_reported_unchanged(store):
    async def failing_handler(job, ctx):
        raise RuntimeError("Unknown device")

    job, ctx = _context(store, "rename_device")

    with pytest.raises(RuntimeError, match="^Unknown device$"):
        asyncio.run(web_ui._finishing_references(failing_handler)(job, ctx))


# --------------------------------------------------------------------------- #
# Preview drift
# --------------------------------------------------------------------------- #


def _plan(new_name, *changes):
    return SimpleNamespace(
        new_name=new_name,
        entities=[SimpleNamespace(old_id=old, new_id=new) for old, new in changes],
    )


def test_plan_matching_the_preview_has_no_drift():
    plan = _plan("Kitchen Lamp", ("light.a", "light.kitchen_lamp"), ("sensor.x", "sensor.x"))
    expected = {"new_name": "Kitchen Lamp", "entity_ids": {"light.a": "light.kitchen_lamp"}}

    assert web_ui._plan_drift(plan, expected) is None
    assert web_ui._plan_drift(plan, None) is None


def test_plan_differing_from_the_preview_is_described():
    plan = _plan("Kitchen Lamp 2", ("light.a", "light.kitchen_lamp_2"), ("sensor.x", "sensor.kitchen_x"))
    expected = {"new_name": "Kitchen Lamp", "entity_ids": {"light.a": "light.kitchen_lamp"}}

    drift = web_ui._plan_drift(plan, expected)

    assert "changed since the preview" in drift
    assert "'Kitchen Lamp' is now 'Kitchen Lamp 2'" in drift
    assert "light.a -> light.kitchen_lamp is now light.kitchen_lamp_2" in drift
    assert "sensor.x -> unchanged is now sensor.kitchen_x" in drift


@pytest.mark.parametrize(
    "raw, error",
    [
        ({"new_name": "Lamp", "entity_ids": {"light.a": "light.b"}}, None),
        ("nope", "expected must be an object"),
        ({"new_name": 3}, "Invalid expected device name"),
        ({"entity_ids": ["light.a"]}, "Invalid expected entity IDs"),
        ({"entity_ids": {"light.a": "not an id"}}, "Invalid expected entity ID for light.a"),
    ],
)
def test_expected_plan_validation(raw, error):
    expected, message = web_ui._validated_expected_plan(raw)

    assert message == error
    if error is None:
        assert expected == raw
