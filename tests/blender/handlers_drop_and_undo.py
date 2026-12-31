"""Drag/drop dummy replacement: keep dummy until success, restore prior on cancel, scoped undo_post."""
import os
from types import SimpleNamespace

import bpy

MODULE = os.environ["ADDON_MODULE"]
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


if MODULE not in bpy.context.preferences.addons:
    bpy.context.preferences.addons.new().module = MODULE

handlers_mod = __import__(MODULE + ".handlers", fromlist=["x"])
constants = __import__(MODULE + ".constants", fromlist=["x"])
DIRS = constants.DIRS

orig_lib = DIRS.library
orig_lib_assets = DIRS.assets

import tempfile
from pathlib import Path


with tempfile.TemporaryDirectory() as td:
    lib = Path(td) / "lib"
    lib.mkdir()
    DIRS.update(str(lib))
    scene = bpy.context.scene

    orig_handlers_attrs = {k: getattr(handlers_mod, k) for k in (
        "get_asset_quality", "get_browser_area", "link_method", "get_asset_lists", "_start_drop_import", "_safe_mouse_location",
    )}

    try:
        handlers_mod.get_asset_quality = lambda ctx: "1k"
        handlers_mod.get_browser_area = lambda name: None
        handlers_mod.link_method = lambda area: "APPEND_REUSE"
        handlers_mod._safe_mouse_location = lambda: __import__("mathutils").Vector((0, 0, 0))

        fake_items = {
            "mat_asset": SimpleNamespace(ab_idname="mat_asset", poll=lambda: "", to_asset=lambda q, lm: SimpleNamespace(kind="mat", q=q, lm=lm)),
            "sky_asset": SimpleNamespace(ab_idname="sky_asset", poll=lambda: "", to_asset=lambda q, lm: SimpleNamespace(kind="sky", q=q, lm=lm)),
            "model_asset": SimpleNamespace(ab_idname="model_asset", poll=lambda: "", to_asset=lambda q, lm: SimpleNamespace(kind="model", q=q, lm=lm)),
        }
        handlers_mod.get_asset_lists = lambda: SimpleNamespace(all_assets=fake_items)

        drop_calls = []

        def fake_start_drop(sc, asset, **kwargs):
            drop_calls.append((sc, asset, kwargs))
            return "fake_task"

        handlers_mod._start_drop_import = fake_start_drop
        handlers_mod.reset_import_state()

        # ---- A. Material drop: dummy kept while pending, restored on cancel ----------------
        prior_mat = bpy.data.materials.new("PriorRealMat")
        prior_mat2 = bpy.data.materials.new("PriorRealMat2")
        mesh = bpy.data.meshes.new("DropTargetMesh")
        mesh.materials.append(prior_mat)
        mesh.materials.append(prior_mat2)
        obj = bpy.data.objects.new("DropTargetObj", mesh)
        scene.collection.objects.link(obj)

        dummy_mat1 = bpy.data.materials.new("DropDummyMat1")
        dummy_mat1.asset_bridge.is_dummy = True
        dummy_mat1.asset_bridge.idname = "mat_asset"
        obj.material_slots[0].material = dummy_mat1

        # Seed prior non-dummy snapshot (object already had prior_mat in slot 0 before dummy appeared).
        handlers_mod.prev_materials[obj.name] = [prior_mat.name, prior_mat2.name]

        handlers_mod._process_scene_imports(scene, None, force=True)
        check("material drop keeps dummy and prior datablocks intact BEFORE async import succeeds",
              bpy.data.materials.get("DropDummyMat1") is not None
              and bpy.data.materials.get("PriorRealMat") is not None
              and obj.material_slots[0].material == dummy_mat1
              and len(drop_calls) == 1)
        mat_call_kwargs = drop_calls[0][2]
        check("drop passes string object name and int slot index (no raw MaterialSlot RNA)",
              mat_call_kwargs.get("target_object_name") == obj.name
              and mat_call_kwargs.get("material_slot_index") == 0
              and isinstance(mat_call_kwargs.get("target_object_name"), str)
              and isinstance(mat_call_kwargs.get("material_slot_index"), int))

        # Second immediate depsgraph pass while still pending must NOT start duplicate import.
        handlers_mod._process_scene_imports(scene, None, force=True)
        check("pending dummy does not re-trigger duplicate import on subsequent depsgraph passes",
              len(drop_calls) == 1)

        # Cancel: restores prior material on slot and cleans now-unused dummy.
        mat_call_kwargs["on_cancel"]()
        check("material drop on_cancel restores prior material and removes unused dummy material",
              obj.material_slots[0].material == prior_mat
              and bpy.data.materials.get("DropDummyMat1") is None
              and not handlers_mod._pending_slots)

        # ---- B. Material drop completion replaces slot with real material and cleans dummy ----
        drop_calls.clear()
        dummy_mat2 = bpy.data.materials.new("DropDummyMat2")
        dummy_mat2.asset_bridge.is_dummy = True
        dummy_mat2.asset_bridge.idname = "mat_asset"
        obj.material_slots[0].material = dummy_mat2
        handlers_mod.prev_materials[obj.name] = [prior_mat.name, prior_mat2.name]

        handlers_mod._process_scene_imports(scene, None, force=True)
        check("second drop (new dummy name) starts import even after earlier cancel", len(drop_calls) == 1)
        real_new_mat = bpy.data.materials.new("ImportedRealMatFromAB")
        drop_calls[0][2]["on_completion"](real_new_mat)
        check("material completion puts real material into slot and removes old dummy material",
              obj.material_slots[0].material == real_new_mat and bpy.data.materials.get("DropDummyMat2") is None)

        # ---- C. Model drop: dummy object stays with is_dummy=True until completion; kept on cancel ----
        dummy_obj = bpy.data.objects.new("DummyModelDropObj", None)
        dummy_obj.asset_bridge.is_dummy = True
        dummy_obj.asset_bridge.idname = "model_asset"
        scene.collection.objects.link(dummy_obj)

        drop_calls.clear()
        handlers_mod._process_scene_imports(scene, None, force=True)
        check("model drop does NOT delete dummy object or flip is_dummy before import succeeds",
              bpy.data.objects.get("DummyModelDropObj") is not None
              and dummy_obj.asset_bridge.is_dummy is True
              and len(drop_calls) == 1)

        # Cancel model: leaves placeholder dummy in place and does not loop re-trigger.
        drop_calls[0][2]["on_cancel"]()
        calls_after_cancel = len(drop_calls)
        handlers_mod._process_scene_imports(scene, None, force=True)
        check("model drop on_cancel keeps dummy placeholder and blocks infinite auto-retry",
              bpy.data.objects.get("DummyModelDropObj") is not None and len(drop_calls) == calls_after_cancel)

        # Second model for success replacement.
        dummy_obj2 = bpy.data.objects.new("DummyModelSuccessObj", None)
        dummy_obj2.asset_bridge.is_dummy = True
        dummy_obj2.asset_bridge.idname = "model_asset"
        scene.collection.objects.link(dummy_obj2)
        drop_calls.clear()
        handlers_mod._process_scene_imports(scene, None, force=True)
        model_calls = [c for c in drop_calls if c[2].get("target_object_name", "") == ""]
        assert len(model_calls) == 1, f"expected 1 model import call, got {len(model_calls)}"
        model_calls[0][2]["on_completion"](SimpleNamespace(name="RealModel"))
        check("model completion removes old dummy object only after import completes",
              bpy.data.objects.get("DummyModelSuccessObj") is None)

        # ---- D. Scoped undo_post: restores tracked dummy and ignores unrelated untracked data ----
        handlers_mod.reset_import_state()
        untracked_mat = bpy.data.materials.new("UntrackedDummyMat")
        untracked_mat.asset_bridge.is_dummy = True
        mesh.materials[0] = untracked_mat
        # Untracked material is NOT in _drag_dummy_materials -> undo_post must not touch slot or delete it.
        handlers_mod.undo_post(scene, None)
        check("undo_post ignores untracked dummies (scoped to drag-tracked items and never deletes shared data)",
              obj.material_slots[0].material == untracked_mat and bpy.data.materials.get("UntrackedDummyMat") is not None)
        mesh.materials[0] = prior_mat
        bpy.data.materials.remove(untracked_mat)

        # Tracked dummy gets restored to prior slot on undo_post.
        dummy_for_undo = bpy.data.materials.new("TrackedUndoDummy")
        dummy_for_undo.asset_bridge.is_dummy = True
        mesh.materials[0] = dummy_for_undo
        handlers_mod._drag_dummy_materials.add(dummy_for_undo.name)
        handlers_mod.prev_materials[obj.name] = [prior_mat.name]
        handlers_mod.undo_post(scene, None)
        check("undo_post on tracked drag dummy restores prior slot material and removes unused dummy",
              obj.material_slots[0].material == prior_mat and bpy.data.materials.get("TrackedUndoDummy") is None)

        # ---- E. No dead local-list loop left in handlers module --------------------------
        import inspect
        src = inspect.getsource(handlers_mod._process_scene_imports)
        check("dead local-list prev_materials loop removed from _process_scene_imports",
              "if not mat:" not in src and "mats[i] = prev_mats[i]" not in src)
    finally:
        handlers_mod.reset_import_state()
        for k, v in orig_handlers_attrs.items():
            setattr(handlers_mod, k, v)
        DIRS.update(str(orig_lib) if orig_lib else "")

print(f"ALL {checks} CHECKS PASSED")
