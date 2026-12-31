from pathlib import Path
from threading import Event, Lock, Thread

import bpy
from bpy.types import Operator
import gpu
from gpu.types import GPUBatch
from mathutils import Vector as V
from gpu_extras.batch import batch_for_shader

from ..settings import get_ab_settings
from ..constants import DIRS
from ..helpers.math import vec_divide
from ..helpers.drawing import Shaders, get_active_window_region
from ..apis.asset_utils import download_file, file_name_from_url

handlers = []
_active_instances = {}


def _add_draw_handler(callback, args):
    return bpy.types.SpaceFileBrowser.draw_handler_add(callback, args, "WINDOW", "POST_PIXEL")


def _remove_draw_handler(handle):
    bpy.types.SpaceFileBrowser.draw_handler_remove(handle, "WINDOW")


def _add_modal_handler(context, op):
    context.window_manager.modal_handler_add(op)


def _image_texture(image):
    return gpu.texture.from_image(image)


def _restore_cursor(context=None):
    win = None
    if context is not None:
        win = getattr(context, "window", None)
    if win is None:
        win = getattr(bpy.context, "window", None)
    if win is not None:
        try:
            win.cursor_modal_restore()
        except (RuntimeError, AttributeError):
            pass


class AB_OT_view_high_res_previews(Operator):
    """Show a high resolution preview for this asset"""
    bl_idname = "asset_bridge.view_high_res_previews"
    bl_label = "View High Res Previews"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        try:
            if bpy.app.background or DIRS.high_res_previews is None:
                return False
            ab = get_ab_settings(context)
            return ab is not None and ab.selected_asset is not None
        except Exception:
            return False

    def invoke(self, context, event):
        self._cleaned = False
        self.done = False
        self.images = []
        self.textures = []
        self.index = 0
        self.multiple_images = False
        self._handle = None
        self._draw_attached = False
        self._timer_cb = None
        self._loaded_once = False
        self._cancel_event = Event()
        self._results_lock = Lock()
        self._results = {}
        self._worker_errors = []
        self.event = event
        self.region_size = (
            V((context.region.width, context.region.height))
            if getattr(context, "region", None) is not None
            else V((0, 0))
        )
        self.shader = getattr(Shaders, "UNIFORM_COLOR", None)
        self.image_shader = getattr(Shaders, "IMAGE", None)

        ab = get_ab_settings(context)
        list_item = ab.selected_asset if ab is not None else None
        if list_item is None or DIRS.high_res_previews is None:
            if hasattr(self, "report"):
                self.report({"ERROR"}, "No asset selected for high resolution preview.")
            return {"CANCELLED"}

        urls = list(list_item.get_high_res_urls() or [])
        plan = []
        for i, url in enumerate(urls):
            fname = f"{list_item.ab_idname}_{i}_{file_name_from_url(url)}"
            path = DIRS.high_res_previews / fname
            plan.append((i, url, fname, path))
        self._expected_paths = [entry[3] for entry in plan]

        missing = []
        for entry in plan:
            i, url, fname, path = entry
            if path.is_file():
                self._results[i] = path
            else:
                missing.append((i, url, fname))

        self._worker_done = not missing
        self._worker_thread = None

        def download_missing():
            for i, url, fname in missing:
                if self._cancel_event.is_set():
                    break
                try:
                    result_path = download_file(url, DIRS.high_res_previews, file_name=fname)
                    with self._results_lock:
                        self._results[i] = result_path
                except Exception as exc:
                    with self._results_lock:
                        self._worker_errors.append(str(exc))
            self._worker_done = True

        if missing:
            self._worker_thread = Thread(target=download_missing, daemon=True, name="ABHighResPreview")
            self._worker_thread.start()

        _active_instances[id(self)] = self

        def poll_timer():
            if getattr(self, "_cleaned", False):
                return None
            if self._check_worker(context):
                self._timer_cb = None
                return None
            return 0.05

        self._timer_cb = poll_timer
        bpy.app.timers.register(poll_timer, first_interval=0.05)
        _add_modal_handler(context, self)

        # Cached previews load immediately; missing ones are fetched off-thread.
        if self._worker_done:
            self._check_worker(context)
        return {"RUNNING_MODAL"}

    def _check_worker(self, context):
        """Main-thread step: once background downloads finish, load images/textures once."""
        if getattr(self, "_cleaned", False):
            return True
        if not self._worker_done or self._loaded_once:
            return True

        files = []
        for i in range(len(self._expected_paths)):
            path = self._results.get(i, self._expected_paths[i])
            if path is not None and Path(path).is_file():
                files.append(Path(path))

        if not files:
            if hasattr(self, "report"):
                self.report({"ERROR"}, "Could not download high resolution preview images.")
            self.cancel(context)
            return True

        self._loaded_once = True
        try:
            for file in files:
                image = bpy.data.images.load(str(file))
                image.name = "." + image.name
                image.colorspace_settings.name = "Linear" if bpy.app.version < (4, 0, 0) else "Linear Rec.709"
                self.images.append(image)
                self.textures.append(_image_texture(image))

            self.multiple_images = len(self.images) > 1
            if not self._draw_attached and self.images:
                self._handle = _add_draw_handler(
                    self.draw_callback_px,
                    (context, list(files)),
                )
                handlers.append(self._handle)
                self._draw_attached = True
        except Exception:
            self._cleanup(context)
            raise
        return True

    def modal(self, context, event):
        if getattr(self, "_cleaned", False):
            return {"CANCELLED"}

        # ESC / RIGHTMOUSE are handled BEFORE any mouse-bounds / out-of-region checks.
        if event.type in {"RIGHTMOUSE", "ESC"}:
            return self.cancel(context)

        self._check_worker(context)
        if getattr(self, "_cleaned", False):
            return {"CANCELLED"}

        self.event = event
        mouse_region = V((event.mouse_region_x, event.mouse_region_y))
        win = getattr(context, "window", None)
        if win is not None:
            try:
                win.cursor_modal_set("DEFAULT")
            except (RuntimeError, AttributeError):
                pass

        region = get_active_window_region(V((event.mouse_x, event.mouse_y)))
        if region is not None:
            self.region_size = V((region.width, region.height))

        if any(c < 0 for c in mouse_region) or any(c > r for (c, r) in zip(mouse_region, self.region_size)):
            if mouse_region != V((-1, -1)):
                return {"PASS_THROUGH"}

        if event.type in {"SPACE"} or not self._loaded_once or not self.images:
            return {"PASS_THROUGH" if self.images else "RUNNING_MODAL"}

        if mouse_region.y < 50 and self.multiple_images and region is not None:
            if win is not None:
                try:
                    win.cursor_modal_set("HAND")
                except (RuntimeError, AttributeError):
                    pass
            if event.type == "LEFTMOUSE" and event.value == "PRESS":
                if mouse_region.x < region.width / 2:
                    self.index -= 1
                else:
                    self.index += 1
                region.tag_redraw()

        return {"RUNNING_MODAL"}

    def cancel(self, context):
        self._cleanup(context)
        return {"CANCELLED"}

    def _cleanup(self, context=None):
        """Idempotent cleanup: timer, draw handler, textures, owned images, cursor."""
        if getattr(self, "_cleaned", False):
            return False
        self._cleaned = True
        self.done = True

        _active_instances.pop(id(self), None)

        if hasattr(self, "_cancel_event"):
            self._cancel_event.set()

        timer_cb = getattr(self, "_timer_cb", None)
        self._timer_cb = None
        if timer_cb is not None:
            try:
                if bpy.app.timers.is_registered(timer_cb):
                    bpy.app.timers.unregister(timer_cb)
            except (ValueError, RuntimeError):
                pass

        handle = getattr(self, "_handle", None)
        self._handle = None
        self._draw_attached = False
        if handle is not None:
            try:
                _remove_draw_handler(handle)
            except (RuntimeError, ValueError, TypeError):
                pass
            handlers[:] = [h for h in handlers if h != handle]

        # Drop GPU texture references BEFORE removing any image datablock.
        self.textures = []
        images = getattr(self, "images", []) or []
        self.images = []
        for image in images:
            try:
                name = image.name
            except ReferenceError:
                continue
            live_image = bpy.data.images.get(name)
            if live_image is not None and live_image.users == 0:
                bpy.data.images.remove(live_image)

        _restore_cursor(context)
        return True

    def draw_callback_px(self, context, files):
        # Guard empty images before modulo so an empty/loading preview can never crash.
        if getattr(self, "_cleaned", False) or len(self.images) == 0 or not self.textures:
            return
        if self.shader is None or self.image_shader is None:
            return

        coords = ((0, 0), (0, 1), (1, 1), (1, 0))
        indices = ((0, 1, 2), (2, 3, 0))
        region_size = self.region_size
        coords = [V(c) for c in coords]
        back_coords = [c * region_size for c in coords]

        sh = self.shader
        gpu.state.blend_set("ALPHA")
        try:
            batch: GPUBatch = batch_for_shader(sh, "TRIS", {"pos": back_coords}, indices=indices)
            sh.bind()
            sh.uniform_float("color", (0.1, 0.1, 0.1, 0.7))
            batch.draw(sh)

            idx = self.index % len(self.images)
            image = self.images[idx]
            texture = self.textures[idx]

            size = V((image.size[0], image.size[1]))
            coefficient = min(vec_divide(region_size, size))
            size = size * coefficient * 0.9
            offset = (region_size - size) / 2
            image_coords = [c * size + offset for c in coords]
            batch = batch_for_shader(
                self.image_shader,
                "TRIS",
                {"pos": image_coords, "texCoord": coords},
                indices=indices,
            )
            self.image_shader.uniform_sampler("image", texture)
            self.image_shader.bind()
            batch.draw(self.image_shader)

            if not self.multiple_images:
                return

            arrow_coords = [V(c) for c in ((1.5, 0), (1.5, 2), (0, 1))]
            size = V([25] * 2)
            color = (1, 1, 1, 0.7)

            offset = V((0, 0))
            offset.x = (region_size.x - (size.x * 1.5)) / 2 - size.x
            offset.y += 10
            coords = [c * size + offset for c in arrow_coords]
            batch = batch_for_shader(sh, "TRIS", {"pos": coords})
            sh.bind()
            sh.uniform_float("color", color)
            batch.draw(sh)

            offset = V((0, 0))
            offset.x = (region_size.x - (size.x * 1.5)) / 2 + size.x
            offset.y += 10
            for coord in arrow_coords:
                coord.x = 1.5 - coord.x
            coords = [c * size + offset for c in arrow_coords]
            batch = batch_for_shader(sh, "TRIS", {"pos": coords})
            sh.bind()
            sh.uniform_float("color", color)
            batch.draw(sh)
        finally:
            gpu.state.blend_set("NONE")
            gpu.state.line_width_set(1.0)


def unregister():
    for inst in list(_active_instances.values()):
        try:
            inst._cleanup()
        except Exception:
            pass
    _active_instances.clear()
    for handler in list(handlers):
        try:
            _remove_draw_handler(handler)
        except (RuntimeError, ValueError, TypeError):
            pass
    handlers.clear()
