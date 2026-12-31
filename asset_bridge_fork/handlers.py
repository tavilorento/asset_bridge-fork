import traceback
import bpy
from bpy.app import handlers
from bpy.types import Scene
from mathutils import Vector as V

from .api import get_asset_lists
from .constants import ASSET_LIB_NAME, DIRS
from .helpers.drawing import point_under_mouse
from .helpers.assets import download_and_import_asset
from .settings import get_ab_settings


def get_asset_quality(context):
    return get_ab_settings(context).asset_quality


def get_browser_area(name) -> bpy.types.Area:
    """Find an asset browser area for context, if available."""
    overrides = []
    wm = getattr(bpy.context, "window_manager", None)
    for window in (wm.windows if wm is not None else ()):
        if window.screen is None:
            continue
        for area in window.screen.areas:
            if area.type == "FILE_BROWSER" and area.ui_type == "ASSETS":
                overrides.append({"window": window, "area": area})
    for override in overrides:
        try:
            with bpy.context.temp_override(**override):
                handle = bpy.context.asset
                if handle and handle.metadata.description == name:
                    return override["area"]
        except RuntimeError:
            continue
    if overrides:
        return overrides[0]["area"]
    return None


def link_method(area):
    if area is None:
        return "APPEND_REUSE"
    import_method = area.spaces.active.params.import_method
    if import_method == "FOLLOW_PREFS":
        lib = bpy.context.preferences.filepaths.asset_libraries.get(ASSET_LIB_NAME)
        import_method = lib.import_method if lib else "APPEND_REUSE"
    if import_method == "PACK":
        return "APPEND"
    return import_method


# Non-dummy world/material names tracked per scene/object (stored as names, not stale RNA).
prev_materials = {}
prev_world = {}

# Track in-flight drop replacements so leaving the dummy in place during download never
# triggers duplicate imports, and failed dummies are not re-downloaded in an infinite loop.
_pending_slots = set()       # (scene_name, obj_name, slot_idx, dummy_mat_name)
_pending_worlds = set()      # (scene_name, dummy_world_name)
_pending_models = set()      # (scene_name, obj_name)
_blocked_slots = set()
_blocked_worlds = set()
_blocked_models = set()

# Dummies created/observed during drag so undo_post is scoped and never unlinks shared data.
_drag_dummy_materials = set()
_drag_dummy_worlds = set()
_drag_dummy_objects = set()

_pending_scene_names = set()
_processing_imports = False
_in_undo_post = False


def _start_drop_import(scene, asset, *, location=None, target_object_name="", material_slot_index=-1,
                       on_completion=None, on_cancel=None, reload=False):
    """Main-thread entry starting async download+import for a drop replacement."""
    with bpy.context.temp_override(scene=scene):
        return download_and_import_asset(
            bpy.context,
            asset,
            None,
            draw=True,
            location=V(location) if location is not None else V(),
            on_completion=on_completion,
            on_cancel=on_cancel,
            reload=reload,
            target_object_name=target_object_name,
            material_slot_index=material_slot_index,
            scene_name=scene.name,
        )


def _build_drop_asset(name, quality, link_method_str):
    item = get_asset_lists().all_assets.get(name)
    if item is None:
        return None
    try:
        if item.poll():
            return None
        return item.to_asset(quality, link_method_str)
    except Exception:
        traceback.print_exc()
        return None


def _safe_mouse_location():
    try:
        found = point_under_mouse(bpy.context, V((0, 0)), V((0, 0)))
        if found is not None:
            return found
    except (ValueError, RuntimeError, ZeroDivisionError):
        pass
    return V((0, 0, 0))


def _slot_for(obj_name, idx):
    obj = bpy.data.objects.get(obj_name)
    if obj is None or not (0 <= idx < len(obj.material_slots)):
        return None
    return obj.material_slots[idx]


def _cleanup_unused_material(name):
    mat = bpy.data.materials.get(name)
    if mat is not None and mat.users == 0:
        bpy.data.materials.remove(mat)


def _cleanup_unused_world(name):
    world = bpy.data.worlds.get(name)
    if world is not None and world.users == 0:
        bpy.data.worlds.remove(world)


def _process_pending_imports():
    """Run imports outside dependency-graph evaluation, where context overrides work."""
    global _processing_imports
    manager = getattr(bpy.context, "window_manager", None)
    if manager is not None and manager.is_interface_locked:
        return 0.1
    names = tuple(_pending_scene_names)
    _pending_scene_names.clear()
    _processing_imports = True
    try:
        for name in names:
            scene = bpy.data.scenes.get(name)
            if scene is not None:
                try:
                    with bpy.context.temp_override(scene=scene):
                        _process_scene_imports(scene, None)
                except Exception:
                    traceback.print_exc()
    finally:
        _processing_imports = False
    return None


@handlers.persistent
def depsgraph_update_pre_handler(scene: Scene, _):
    """Coalesce graph notifications; never import or override context here."""
    if bpy.app.background or _processing_imports or _in_undo_post:
        return
    _pending_scene_names.add(scene.name)
    if not bpy.app.timers.is_registered(_process_pending_imports):
        bpy.app.timers.register(_process_pending_imports, first_interval=0.01)


def _process_scene_imports(scene: Scene, _, *, force=False):
    """Replace drag-dropped dummy assets only after their download+import succeeds.

    Dummies are left in place while loading; completion replaces the slot/world/object and
    removes the unused dummy datablock, while cancel/failure restores prior slot/world (or
    leaves the dummy model placeholder) instead of losing data mid-flight.
    """
    if (bpy.app.background and not force) or DIRS.assets is None:
        return

    quality = get_asset_quality(bpy.context)
    reload = bpy.context.window_manager.asset_bridge.reload_asset

    # ---- HDRIs -------------------------------------------------------------------------
    world = scene.world
    if world is not None and world.asset_bridge.is_dummy:
        w_key = (scene.name, world.name)
        wname = world.name
        if w_key not in _pending_worlds and w_key not in _blocked_worlds:
            _drag_dummy_worlds.add(wname)
            prior_wname = prev_world.get(scene.name)
            if prior_wname == wname:
                prior_wname = None
            asset = _build_drop_asset(world.asset_bridge.idname, quality, link_method(get_browser_area(world.asset_bridge.idname)))
            if asset is None:
                _blocked_worlds.add(w_key)
            else:
                _pending_worlds.add(w_key)

                def on_world_done(imported, sc_name=scene.name, dummy_name=wname, wkey=w_key):
                    _pending_worlds.discard(wkey)
                    sc = bpy.data.scenes.get(sc_name)
                    if sc is not None and imported is not None:
                        sc.world = imported
                        prev_world[sc_name] = imported.name
                    _cleanup_unused_world(dummy_name)

                def on_world_cancel(sc_name=scene.name, dummy_name=wname, wkey=w_key, prior=prior_wname):
                    _pending_worlds.discard(wkey)
                    _blocked_worlds.add(wkey)
                    sc = bpy.data.scenes.get(sc_name)
                    if sc is not None:
                        sc.world = bpy.data.worlds.get(prior) if prior else None
                    _cleanup_unused_world(dummy_name)

                try:
                    _start_drop_import(
                        scene, asset, location=_safe_mouse_location(),
                        on_completion=on_world_done, on_cancel=on_world_cancel, reload=reload,
                    )
                except Exception:
                    on_world_cancel()
                    traceback.print_exc()

    if scene.world is not None and not scene.world.asset_bridge.is_dummy:
        prev_world[scene.name] = scene.world.name

    # ---- Materials ---------------------------------------------------------------------
    for obj in list(scene.objects):
        prior_list = prev_materials.get(obj.name, [])
        slots = list(obj.material_slots)
        for i, slot in enumerate(slots):
            mat = slot.material
            if mat is None or not mat.asset_bridge.is_dummy:
                continue
            m_key = (scene.name, obj.name, i, mat.name)
            if m_key in _pending_slots or m_key in _blocked_slots:
                continue
            _drag_dummy_materials.add(mat.name)
            prior_mat_name = prior_list[i] if i < len(prior_list) else None
            if prior_mat_name == mat.name:
                prior_mat_name = None

            asset = _build_drop_asset(mat.asset_bridge.idname, quality, link_method(get_browser_area(mat.asset_bridge.idname)))
            if asset is None:
                _blocked_slots.add(m_key)
                continue
            _pending_slots.add(m_key)

            def on_mat_done(imported_mat, obj_name=obj.name, idx=i, dummy_name=mat.name, pkey=m_key):
                _pending_slots.discard(pkey)
                if imported_mat is None:
                    return
                live_slot = _slot_for(obj_name, idx)
                if live_slot is not None:
                    live_slot.material = imported_mat
                _cleanup_unused_material(dummy_name)

            def on_mat_cancel(obj_name=obj.name, idx=i, dummy_name=mat.name, prior=prior_mat_name, pkey=m_key):
                _pending_slots.discard(pkey)
                _blocked_slots.add(pkey)
                live_slot = _slot_for(obj_name, idx)
                # Restore prior material only while the slot still holds this dummy.
                if live_slot is not None and live_slot.material and live_slot.material.name == dummy_name:
                    live_slot.material = bpy.data.materials.get(prior) if prior else None
                _cleanup_unused_material(dummy_name)

            try:
                _start_drop_import(
                    scene, asset, location=_safe_mouse_location(),
                    target_object_name=obj.name, material_slot_index=i,
                    on_completion=on_mat_done, on_cancel=on_mat_cancel, reload=reload,
                )
            except Exception:
                on_mat_cancel()
                traceback.print_exc()

        # Update non-dummy snapshot (keeping prior values for pending dummy slots).
        snapshot = []
        for i, slot in enumerate(obj.material_slots):
            m = slot.material
            if m is not None and m.asset_bridge.is_dummy:
                snapshot.append(prior_list[i] if i < len(prior_list) else None)
            else:
                snapshot.append(m.name if m is not None else None)
        prev_materials[obj.name] = snapshot

    # ---- Models ------------------------------------------------------------------------
    objs = [o for o in scene.objects if o.asset_bridge.is_dummy]
    for obj in objs:
        obj_name = obj.name
        m_key = (scene.name, obj_name)
        if m_key in _pending_models or m_key in _blocked_models:
            continue
        _drag_dummy_objects.add(obj_name)
        asset = _build_drop_asset(obj.asset_bridge.idname, quality, link_method(get_browser_area(obj.asset_bridge.idname)))
        if asset is None:
            _blocked_models.add(m_key)
            continue

        # Keep dummy object in the scene until the real model is imported.
        _pending_models.add(m_key)

        def on_model_done(_imported, name=obj_name, pkey=m_key):
            _pending_models.discard(pkey)
            dummy = bpy.data.objects.get(name)
            if dummy is not None and dummy.asset_bridge.is_dummy:
                bpy.data.objects.remove(dummy, do_unlink=True)

        def on_model_cancel(name=obj_name, pkey=m_key):
            # Leave the dummy placeholder in place on cancel/failure; don't auto-retry loop.
            _pending_models.discard(pkey)
            _blocked_models.add(pkey)

        try:
            _start_drop_import(
                scene, asset, location=None,
                on_completion=on_model_done, on_cancel=on_model_cancel, reload=reload,
            )
        except Exception:
            on_model_cancel()
            traceback.print_exc()


@handlers.persistent
def undo_post(scene, _):
    """Scoped undo cleanup: only handles dummies tracked from drag-drop in this scene,
    restores prior world/slot and removes datablocks only once truly unused (users == 0).
    """
    global _in_undo_post
    if scene is None:
        return
    _in_undo_post = True
    try:
        w = scene.world
        if w is not None and w.asset_bridge.is_dummy and w.name in _drag_dummy_worlds:
            prior_name = prev_world.get(scene.name)
            scene.world = bpy.data.worlds.get(prior_name) if prior_name else None
            _cleanup_unused_world(w.name)

        for obj in list(scene.objects):
            prior_list = prev_materials.get(obj.name, [])
            for i, slot in enumerate(list(obj.material_slots)):
                mat = slot.material
                if mat is not None and mat.asset_bridge.is_dummy and mat.name in _drag_dummy_materials:
                    prior_mat_name = prior_list[i] if i < len(prior_list) else None
                    slot.material = bpy.data.materials.get(prior_mat_name) if prior_mat_name else None
                    _cleanup_unused_material(mat.name)

        for obj in [o for o in scene.objects if o.asset_bridge.is_dummy and o.name in _drag_dummy_objects]:
            bpy.data.objects.remove(obj, do_unlink=True)
    except Exception:
        traceback.print_exc()
    finally:
        _in_undo_post = False


@handlers.persistent
def reset_import_state(_=None):
    """Forget references to datablocks and pending state from the previous file/session."""
    if bpy.app.timers.is_registered(_process_pending_imports):
        bpy.app.timers.unregister(_process_pending_imports)
    _pending_scene_names.clear()
    prev_materials.clear()
    prev_world.clear()
    _pending_slots.clear()
    _pending_worlds.clear()
    _pending_models.clear()
    _blocked_slots.clear()
    _blocked_worlds.clear()
    _blocked_models.clear()
    _drag_dummy_materials.clear()
    _drag_dummy_worlds.clear()
    _drag_dummy_objects.clear()


def register():
    for collection, callback in (
        (handlers.depsgraph_update_pre, depsgraph_update_pre_handler),
        (handlers.undo_post, undo_post),
        (handlers.load_pre, reset_import_state),
    ):
        if callback not in collection:
            collection.append(callback)


def unregister():
    reset_import_state()
    for collection, callback in (
        (handlers.depsgraph_update_pre, depsgraph_update_pre_handler),
        (handlers.undo_post, undo_post),
        (handlers.load_pre, reset_import_state),
    ):
        if callback in collection:
            collection.remove(callback)
