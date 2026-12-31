from time import time

import bpy
import gpu
import bl_math
from bpy.props import StringProperty, FloatVectorProperty
from bpy.types import Context, Operator
from mathutils import Color
from mathutils import Vector as V
from gpu_extras.batch import batch_for_shader
from bpy_extras.view3d_utils import location_3d_to_region_2d

from .op_report_message import report_exceptions

from ..api import get_asset_lists
from ..settings import get_ab_settings
from ..helpers.math import Rectangle, lerp
from ..helpers.prefs import get_prefs
from .op_cancel_task import cancel_task
from ..helpers.drawing import Shaders, get_active_window_region
from .op_report_message import report_message

handlers = []
_active_instances = {}


def _add_draw_handler(callback, args):
    return bpy.types.SpaceView3D.draw_handler_add(callback, args, "WINDOW", "POST_PIXEL")


def _remove_draw_handler(handle):
    bpy.types.SpaceView3D.draw_handler_remove(handle, "WINDOW")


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


class AB_OT_draw_import_progress(Operator):
    bl_idname = "asset_bridge.draw_import_progress"
    bl_label = "Draw Import Progress"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return not bpy.app.background

    task_name: StringProperty()

    location: FloatVectorProperty(description="The position to draw the progress in 3D space")

    asset_id: StringProperty()

    def invoke(self, context, event):
        # Blender checks that invoke() takes (self, context, event), which the
        # exception-reporting wrapper hides, so it wraps a private method instead.
        return self._invoke(context, event) or {"CANCELLED"}

    @report_exceptions()
    def _invoke(self, context, event):
        self._cleaned = False
        self.done = False
        self.handler = None
        self.texture = None
        self.image = None
        self.shader = getattr(Shaders, "UNIFORM_COLOR", None)
        self.image_shader = getattr(Shaders, "IMAGE", None)
        self.start_time = time()
        self.factor = 0
        self.finish_time = 0
        self.cancel_box = Rectangle()
        self.region = None

        try:
            asset_list_item = get_asset_lists().all_assets[self.asset_id]
            self.image = bpy.data.images.load(str(asset_list_item.preview_file))
            self.image.name = self.task_name
            if self.image.size[1] == 0:
                raise ValueError(f"Preview image has zero height: {asset_list_item.preview_file}")
            self.aspect = self.image.size[0] / self.image.size[1]
            self.texture = _image_texture(self.image)

            self.region = get_active_window_region(V((event.mouse_x, event.mouse_y)), fallback_area_type="VIEW_3D")

            handle = _add_draw_handler(
                self.draw_callback_px,
                (context, V(self.location)),
            )
            self.handler = handle
            handlers.append(handle)

            _active_instances[id(self)] = self
            _add_modal_handler(context, self)
            return {"RUNNING_MODAL"}
        except Exception:
            self._cleanup(context)
            raise

    def get_task(self, context):
        """Re-fetch the task each iteration so removing other tasks doesn't invalidate RNA refs."""
        ab = get_ab_settings(context)
        for task in ab.tasks:
            if task.name == self.task_name:
                return task
        return ab.tasks.get(self.task_name)

    def modal(self, context, event):
        if getattr(self, "_cleaned", False):
            return {"CANCELLED"}

        # Cleanup runs in modal(), never from inside draw_callback_px.
        if self.done:
            self._cleanup(context)
            return {"FINISHED"}

        if event.type == "ESC":
            try:
                cancel_task(self.task_name)
            except Exception:
                pass
            return self.cancel(context)

        # Guard self.region before touching region.x/y.
        region = getattr(self, "region", None)
        over_cancel = False
        if region is not None:
            mouse_pos = V((event.mouse_x, event.mouse_y)) - V((region.x, region.y))
            if self.cancel_box.isinside(mouse_pos):
                over_cancel = True
                win = getattr(context, "window", None)
                if win is not None:
                    try:
                        win.cursor_modal_set("HAND")
                    except (RuntimeError, AttributeError):
                        pass
            else:
                _restore_cursor(context)

        if over_cancel and event.type == "LEFTMOUSE" and event.value == "PRESS":
            if "FINISHED" in cancel_task(self.task_name):
                report_message("INFO", "Download cancelled")

        return {"PASS_THROUGH"}

    def cancel(self, context):
        self._cleanup(context)
        return {"CANCELLED"}

    def finish(self):
        """Mark the widget done; actual cleanup happens in modal() (or cancel)."""
        self.done = True

    def _cleanup(self, context=None):
        """Idempotent cleanup of draw handler, owned texture/image and modal cursor."""
        if getattr(self, "_cleaned", False):
            return False
        self._cleaned = True
        self.done = True

        _active_instances.pop(id(self), None)

        handle = getattr(self, "handler", None)
        self.handler = None
        if handle is not None:
            try:
                _remove_draw_handler(handle)
            except (RuntimeError, ValueError, TypeError):
                pass
            try:
                handlers[:] = [h for h in handlers if h != handle]
            except Exception:
                pass

        # Drop GPU texture references BEFORE removing any image datablock.
        self.texture = None
        if hasattr(self, "textures"):
            self.textures = []

        image_name = None
        image = getattr(self, "image", None)
        self.image = None
        if image is not None:
            try:
                image_name = image.name
            except ReferenceError:
                image_name = None
        if image_name:
            live_image = bpy.data.images.get(image_name)
            if live_image is not None and live_image.users == 0:
                bpy.data.images.remove(live_image)

        _restore_cursor(context)
        return True

    def draw_callback_px(self, context: Context, location: V):
        if getattr(self, "_cleaned", False) or self.done:
            return
        if getattr(context, "region", None) is None:
            return
        self.region = context.region

        task = self.get_task(context)
        if task is None or not task.progress or task.cancelled or task.finished:
            if not self.finish_time:
                self.finish_time = time()

        prefs = get_prefs(context)
        redraw = False
        scale = V((1, 1))
        scale *= prefs.widget_scale * context.preferences.view.ui_scale
        if self.finish_time:
            time_diff = time() - self.finish_time
        else:
            time_diff = time() - self.start_time

        speed = 1
        popup_time = 0.4 / prefs.widget_anim_speed / speed
        if time_diff < popup_time:
            time_diff /= popup_time
            time_diff = bl_math.smoothstep(0, popup_time, time_diff)
            time_diff = 1 - time_diff if self.finish_time else time_diff
            scale *= time_diff
            redraw = True
        elif self.finish_time:
            # Never remove draw handlers or images from inside a draw callback.
            self.done = True
            return

        target = 1 if self.finish_time else task.progress_prop / 100
        fac = lerp(min(0.1 * prefs.widget_anim_speed * speed, 1), self.factor, target)
        if (target - fac) > 0.01:
            redraw = True
        self.factor = fac

        if redraw and context.area is not None:
            context.area.tag_redraw()

        # In headless/test contexts without GPU shaders, state logic above is complete.
        if self.shader is None or self.image_shader is None or self.image is None or self.texture is None:
            return

        coords = ((0, 0), (0, 1), (1, 1), (1, 0))
        indices = ((0, 1, 2), (2, 3, 0))
        line_indeces = [(0, 1), (1, 2), (2, 3), (3, 0)]

        offset = location_3d_to_region_2d(context.region, context.region.data, location)
        line_width = 2 * prefs.widget_scale
        size = scale * 100

        height = 0.16
        arrow_coords = [V(c) * size + offset - V((line_width / 2, 0)) for c in [(0, 0), (0, height), (height, height)]]
        offset.y += height * size.y

        bar_height = 20 * scale.y
        line_coords = [V(c) * size + V((0, bar_height if c[1] else 0)) for c in coords]
        line_coords = [c + offset for c in line_coords]
        line_coords += [line_coords[0] + V((0, bar_height)), line_coords[3] + V((0, bar_height))]
        line_indeces += [[4, 5]]

        image_size = size.copy()
        image_size.x *= self.aspect
        if self.aspect > 1:
            image_size *= 1 / self.aspect

        image_offset = offset.copy()
        image_offset.x += (size.x / 2) - (image_size.x / 2)
        image_offset.y += bar_height + ((size.y / 2) - (image_size.y / 2))

        image_coords = tuple(V(c) * image_size + image_offset for c in coords)

        bar_size = size.copy()
        bar_size.y = bar_height
        bar_size.x *= fac
        bar_size.x *= (size.x - bar_height) / max(size.x, 0.000001)
        bar_coords = tuple(V(c) * bar_size + offset for c in coords)

        c_min = V((size.x - bar_height, 0))
        c_max = V((size.x, bar_height))
        self.cancel_box = Rectangle(c_min + offset, c_max + offset)

        line_coords += [c_min.copy() + offset, V((c_min.x, c_max.y)) + offset]
        line_indeces += [[6, 7]]

        cancel_size = 0.7
        min_offset = c_min + V([bar_height / 2] * 2)
        max_offset = c_max - V([bar_height / 2] * 2)
        c_min = (c_min - min_offset) * cancel_size + min_offset
        c_max = (c_max - max_offset) * cancel_size + max_offset

        cancel_coords = [c_min, c_max, (c_min.x, c_max.y), (c_max.x, c_min.y)]
        cancel_coords = [V(c) + offset for c in cancel_coords]

        background_coords = line_coords[:4]
        sh = self.shader
        gpu.state.blend_set("ALPHA")
        try:
            batch = batch_for_shader(sh, "TRIS", {"pos": background_coords}, indices=indices)
            sh.bind()
            sh.uniform_float("color", (0.1, 0.1, 0.1, 0.7))
            batch.draw(sh)

            batch = batch_for_shader(self.image_shader, "TRIS", {"pos": image_coords, "texCoord": coords}, indices=indices)
            self.image_shader.uniform_sampler("image", self.texture)
            self.image_shader.bind()
            batch.draw(self.image_shader)

            batch = batch_for_shader(sh, "TRIS", {"pos": bar_coords}, indices=indices)
            sh.bind()
            color = Color()
            color.hsv = (lerp(fac, 0, 1 / 3), 1, lerp(fac, 1, 0.8))
            sh.uniform_float("color", list(color) + [0.8])
            batch.draw(sh)

            gpu.state.line_width_set(line_width)
            batch = batch_for_shader(sh, "LINES", {"pos": line_coords}, indices=line_indeces)
            sh.bind()
            sh.uniform_float("color", (1, 1, 1, 0.9))
            batch.draw(sh)

            batch = batch_for_shader(sh, "TRIS", {"pos": arrow_coords})
            sh.bind()
            sh.uniform_float("color", (1, 1, 1, 0.9))
            batch.draw(sh)

            batch = batch_for_shader(sh, "LINES", {"pos": cancel_coords})
            sh.bind()
            sh.uniform_float("color", (1, 0, 0, 0.9))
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
