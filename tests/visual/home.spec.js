// Visual regression for the main UI. The header and layout shell are static
// and render without a Home Assistant backend; the data panels are not, so
// they are masked. A dependency bump that changes the rendered styling (e.g. a
// Tailwind minor altering generated CSS) shifts the screenshot and fails here.
const { test, expect } = require("@playwright/test");

test("home page shell renders with expected styling", async ({ page }) => {
  await page.goto("/");

  // Static, data-independent anchor — must be visible before we snapshot.
  await expect(page.locator("header.desktop-header")).toBeVisible();

  // Let fonts and layout settle (data fetches fail without HA — that's fine).
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(1000);

  await expect(page).toHaveScreenshot("home.png", {
    fullPage: true,
    // Data-dependent regions are empty/error without a backend → mask them.
    mask: [page.locator(".panel-container")],
  });
});

test("batch rename keeps drafts while the selection expands", async ({ page }) => {
  await page.goto("/");

  const rows = await page.evaluate(async () => {
    const app = entityManager();
    app.hierarchy = {
      areas: [
        { id: "kitchen", name: "Kitchen" },
        { id: "office", name: "Office" },
      ],
      devices: [
        { id: "light", area_id: "kitchen", name: "Kitchen Light", base_name: "Light" },
        { id: "plug", area_id: "office", name: "Office Plug", base_name: "Plug" },
        { id: "sensor", area_id: "office", name: "Office Sensor", base_name: "Sensor" },
      ],
      entities: [],
    };
    app.refreshBatchRenamePreviews = async () => {};

    app.batchRename.selected = ["light", "plug"];
    await app.openBatchRenameReview();
    app.batchRename.rows.find((row) => row.device_id === "light").base_name = "Ceil";
    app.batchRename.rows.find((row) => row.device_id === "plug").base_name = "Desk";
    app.rememberBatchRenameDraft("light", "Ceil");
    app.rememberBatchRenameDraft("plug", "Desk");
    app.closeBatchRenameReview();

    app.batchRename.selected.push("sensor");
    await app.openBatchRenameReview();
    return app.batchRename.rows.map((row) => [row.device_id, row.base_name]);
  });

  expect(rows).toEqual([
    ["light", "Ceil"],
    ["plug", "Desk"],
    ["sensor", "Sensor"],
  ]);
});

test("batch rename selects and unselects multiple areas independently", async ({ page }) => {
  await page.goto("/");

  const state = await page.evaluate(() => {
    const app = entityManager();
    app.hierarchy.devices = [
      { id: "kitchen-light", area_id: "kitchen" },
      { id: "kitchen-plug", area_id: "kitchen" },
      { id: "office-light", area_id: "office" },
      { id: "office-disabled", area_id: "office", disabled_by: "user" },
    ];

    app.toggleBatchAreaDevices("kitchen");
    app.toggleBatchAreaDevices("office");
    const selectedAcrossAreas = [...app.batchRename.selected];
    const areaCount = app.batchRenameAreaCount;
    app.toggleBatchAreaDevices("kitchen");

    return {
      selectedAcrossAreas,
      areaCount,
      selectedAfterKitchenRemoved: app.batchRename.selected,
    };
  });

  expect(state.selectedAcrossAreas).toEqual([
    "kitchen-light",
    "kitchen-plug",
    "office-light",
  ]);
  expect(state.areaCount).toBe(2);
  expect(state.selectedAfterKitchenRemoved).toEqual(["office-light"]);
});

test("batch preview keeps expanded rows stable while recalculating", async ({ page }) => {
  await page.goto("/");

  const result = await page.evaluate(async () => {
    const app = entityManager();
    app.namingConfig = { templates: {} };
    app.hierarchy = {
      floors: [],
      areas: [],
      devices: [{ id: "light", name: "Old Light", base_name: "Light", area_id: null }],
      entities: [{
        id: "light.old_light",
        registry_id: "registry-light",
        device_id: "light",
        original_name: "Light",
        user_name: null,
      }],
    };
    app.deviceNamingContext = () => ({});
    app.entityNamingContext = () => ({ entity: "Light" });

    const previousChanges = [{ old_id: "light.old_light", new_id: "light.preview" }];
    app.batchRename.rows = [{
      device_id: "light",
      current_name: "Old Light",
      base_name: "New Light",
      new_name: "Old Light",
      planned_entities: previousChanges,
      entity_changes: previousChanges,
      conflicts: [],
      has_changes: true,
      preview_open: true,
    }];

    let finishRequest;
    window.fetch = () => new Promise((resolve) => { finishRequest = resolve; });
    const refresh = app.refreshBatchRenamePreviews();
    await Promise.resolve();
    const whilePending = {
      sameChanges: app.batchRename.rows[0].entity_changes === previousChanges,
      previewOpen: app.batchRename.rows[0].preview_open,
    };

    finishRequest({
      ok: true,
      json: async () => ({ devices: [{
        device_id: "light",
        new_name: "New Light",
        device_changed: true,
        entities: [{
          old_id: "light.old_light",
          new_id: "light.new_light",
          old_name: "Light",
          new_name: "Light",
          changed: true,
        }],
      }] }),
    });
    await refresh;

    return {
      whilePending,
      after: {
        sameChanges: app.batchRename.rows[0].entity_changes === previousChanges,
        previewOpen: app.batchRename.rows[0].preview_open,
        newName: app.batchRename.rows[0].new_name,
        previewing: app.batchRename.previewing,
      },
    };
  });

  expect(result.whilePending).toEqual({ sameChanges: true, previewOpen: true });
  expect(result.after).toEqual({
    sameChanges: false,
    previewOpen: true,
    newName: "New Light",
    previewing: false,
  });
});

test("categories count pending devices and kept entities stop counting", async ({ page }) => {
  await page.goto("/");

  const result = await page.evaluate(async () => {
    const app = entityManager();
    app.categoryMode = "area";
    app.hierarchy = {
      floors: [],
      areas: [{ id: "living", name: "A very long living room name that used to be cut off" }],
      devices: [
        { id: "clean", area_id: "living", name: "Lamp", suggested_name: "Lamp" },
        { id: "dirty", area_id: "living", name: "Plug", suggested_name: "Plug" },
      ],
      entities: [{
        id: "switch.my_plug",
        registry_id: "registry-plug",
        device_id: "dirty",
        original_name: "Plug",
        suggested_name: "Plug",
        suggested_entity_id: "switch.living_plug",
        needs_rename: true,
      }],
    };
    const before = app.sortedCategories[0];

    window.fetch = async () => new Response("{}", { status: 200 });
    await app.setEntityDeviation(app.hierarchy.entities[0], true);
    const kept = { ...app.hierarchy.entities[0] };
    const after = app.sortedCategories[0];

    await app.setEntityDeviation(app.hierarchy.entities[0], false);
    const restored = app.sortedCategories[0];

    return {
      before: [before.deviceCount, before.pendingCount],
      after: [after.deviceCount, after.pendingCount],
      restored: [restored.deviceCount, restored.pendingCount],
      kept: [kept.needs_rename, kept.deviation, kept.template_entity_id, kept.suggested_entity_id],
    };
  });

  expect(result.before).toEqual([2, 1]);
  expect(result.after).toEqual([2, 0]);
  expect(result.restored).toEqual([2, 1]);
  expect(result.kept).toEqual([false, true, "switch.living_plug", "switch.my_plug"]);
});

test("conflicts, orphans and kept Z2M names count apart; next pending walks devices", async ({ page }) => {
  await page.goto("/");

  const result = await page.evaluate(async () => {
    const app = entityManager();
    app.categoryMode = "area";
    app.hierarchy = {
      floors: [],
      areas: [
        { id: "a", name: "Attic" },
        { id: "b", name: "Basement" },
        { id: "c", name: "Cellar" },
      ],
      devices: [
        { id: "a1", area_id: "a", name: "Fan", suggested_name: "Fan", base_name: "Fan" },
        { id: "a2", area_id: "a", name: "Lamp", suggested_name: "Lamp", base_name: "Lamp" },
        { id: "b1", area_id: "b", name: "Pump", suggested_name: "Pump", base_name: "Pump" },
        { id: "c1", area_id: "c", name: "Plug", suggested_name: "Plug", base_name: "Plug",
          z2m_drift: true, z2m_current_name: "old", z2m_expected_name: "Plug" },
      ],
      entities: [
        { id: "fan.x", registry_id: "r1", device_id: "a1", needs_rename: true, suggested_entity_id: "fan.attic_fan" },
        { id: "light.x", registry_id: "r2", device_id: "a2", needs_rename: true, id_conflict: true },
        { id: "switch.x", registry_id: "r3", device_id: "b1", is_orphan: true },
      ],
    };
    app.brokenReferences = [{ area_id: "b", missing_entity_id: "switch.gone" }];
    const pick = ({ id, pendingCount, conflictCount, orphanCount, brokenCount, done }) =>
      ({ id, pendingCount, conflictCount, orphanCount, brokenCount, done });

    const counts = app.sortedCategories.map(pick);
    const progress = app.cleanupProgress;

    const visited = [];
    app.goToNextPending();
    visited.push(app.selectedDevice);
    app.goToNextPending();
    visited.push(app.selectedDevice);

    window.fetch = async () => new Response("{}", { status: 200 });
    await app.setZ2mDeviation(app.hierarchy.devices.find((d) => d.id === "c1"), true);
    const afterKeep = app.sortedCategories.find((c) => c.id === "c");
    const rows = app.categoryRows.map((row) => row.isDivider ? `done:${row.count}:${row.open}` : row.id);

    return { counts, progress, visited, cellarDone: afterKeep.done, rows };
  });

  expect(result.counts).toEqual([
    { id: "a", pendingCount: 1, conflictCount: 1, orphanCount: 0, brokenCount: 0, done: false },
    { id: "b", pendingCount: 0, conflictCount: 0, orphanCount: 1, brokenCount: 1, done: false },
    { id: "c", pendingCount: 1, conflictCount: 0, orphanCount: 0, brokenCount: 0, done: false },
  ]);
  expect(result.progress).toEqual({ total: 4, clean: 0, pending: 2, percent: 0 });
  expect(result.visited).toEqual(["a1", "c1"]);
  expect(result.cellarDone).toBe(true);
  // The selected Cellar stays visible, so the Done group is open.
  expect(result.rows).toEqual(["a", "b", "done:1:true", "c"]);
});

test("batch rename selects entities without a device next to devices", async ({ page }) => {
  await page.goto("/");

  const result = await page.evaluate(async () => {
    const app = entityManager();
    app.categoryMode = "area";
    app.hierarchy = {
      floors: [],
      areas: [
        { id: "kitchen", name: "Kitchen" },
        { id: "office", name: "Office" },
      ],
      devices: [
        { id: "lamp", area_id: "kitchen", name: "Kitchen Lamp", base_name: "Lamp", suggested_name: "Lamp" },
        { id: "plug", area_id: "office", name: "Plug", base_name: "Plug", suggested_name: "Plug" },
      ],
      entities: [
        // Device entities: the lamp needs a rename, the plug does not.
        { id: "light.old_lamp", device_id: "lamp", area_id: "kitchen", needs_rename: true },
        { id: "switch.office_plug", device_id: "plug", area_id: "office", needs_rename: false },
        // Entities without a device.
        { id: "automation.old_lights", area_id: "kitchen", original_name: "Lights", needs_rename: true },
        { id: "script.old_night", area_id: "kitchen", original_name: "Night", needs_rename: true },
        { id: "automation.office_desk", area_id: "office", original_name: "Desk", needs_rename: true },
        { id: "automation.kitchen_ok", area_id: "kitchen", original_name: "Ok", needs_rename: false },
        { id: "automation.no_area", original_name: "Nowhere", needs_rename: true },
      ],
    };
    const selection = () => [[...app.batchRename.selected].sort(), [...app.batchRename.selectedEntities].sort()];

    // In the open area only, devices and entities without a device.
    app.selectedArea = "kitchen";
    app.selectNeedingRenameBatchDevices();
    const area = selection();

    // The whole home, by scope; each replaces the selection.
    const home = {};
    for (const scope of ["all", "devices", "entities", "automations"]) {
      app.selectHomeNeedingRename(scope);
      home[scope] = selection();
    }

    // A group checkbox selects every entity of that group in the area.
    app.batchRename.selected = [];
    app.batchRename.selectedEntities = [];
    app.toggleBatchGroup("__automations__");
    const group = selection();

    // The review previews devices and entities in one request.
    let request;
    window.fetch = async (url, options) => {
      request = JSON.parse(options.body);
      return {
        ok: true,
        json: async () => ({
          devices: [],
          entities: [
            { old_id: "automation.old_lights", new_id: "automation.kitchen_lights", old_name: "Lights", new_name: "Lights", changed: true },
            { old_id: "automation.kitchen_ok", new_id: "automation.kitchen_ok", old_name: "Ok", new_name: "Ok", changed: false },
          ],
        }),
      };
    };
    app.batchRename.resetEntityIds = true;
    await app.openBatchRenameReview();
    return {
      area,
      home,
      group,
      request,
      rows: app.batchRename.entityRows.map((row) => [row.entity_id, row.has_changes, row.id_diff.new]),
      ready: app.batchRenameReadyCount,
      label: app.batchRenameSubmitLabel,
    };
  });

  expect(result.area).toEqual([["lamp"], ["automation.old_lights", "script.old_night"]]);
  expect(result.home.all).toEqual([["lamp"], ["automation.office_desk", "automation.old_lights", "script.old_night"]]);
  expect(result.home.devices).toEqual([["lamp"], []]);
  expect(result.home.entities).toEqual([[], ["automation.office_desk", "automation.old_lights", "script.old_night"]]);
  expect(result.home.automations).toEqual([[], ["automation.office_desk", "automation.old_lights"]]);
  expect(result.group).toEqual([[], ["automation.kitchen_ok", "automation.old_lights"]]);
  expect(result.request).toEqual({
    devices: [],
    entities: [{ entity_id: "automation.old_lights" }, { entity_id: "automation.kitchen_ok" }],
    entity_options: { reset_entity_ids: true, reset_entity_names: false },
  });
  expect(result.rows).toEqual([
    ["automation.old_lights", true, "kitchen"],
    ["automation.kitchen_ok", false, ""],
  ]);
  expect(result.ready).toBe(1);
  // Translations are not loaded here: only entities are counted, no devices.
  expect(result.label).toBe("batch_rename.rename 1 units.entities");
});
