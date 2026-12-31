import bpy
from bpy.types import Region, Context
import gpu
from mathutils import Vector as V
from bpy_extras.view3d_utils import (region_2d_to_origin_3d, region_2d_to_vector_3d)


class _ShaderDescriptor:
    """Lazy built-in GPU shader descriptor (safe on import in headless/background mode)."""

    def __init__(self, builtin_name):
        self.builtin_name = builtin_name
        self._shader = None

    def __get__(self, instance, owner=None):
        if bpy.app.background:
            return None
        if self._shader is None:
            self._shader = gpu.shader.from_builtin(self.builtin_name)
        return self._shader


class Shaders:
    UNIFORM_COLOR = _ShaderDescriptor("UNIFORM_COLOR")
    IMAGE = _ShaderDescriptor("IMAGE")


def get_active_area(mouse_pos):
    """Get the area the under the mouse position"""
    screen = getattr(bpy.context, "screen", None)
    if screen is None:
        return None
    mouse_pos = V(mouse_pos)

    for area in screen.areas:
        if (area.x < mouse_pos.x < area.x + area.width) and (area.y < mouse_pos.y < area.y + area.height):
            return area
    return None


def get_active_window_region(mouse_pos, fallback_area_type=""):
    """Get the window region of the area under the mouse position,
    The fallback area with the largest size is used if the region cannot be found"""
    area = get_active_area(mouse_pos)
    if not area and fallback_area_type:
        areas = set()
        wm = getattr(bpy.context, "window_manager", None)
        for window in (wm.windows if wm is not None else ()):
            if window.screen is None:
                continue
            for area in window.screen.areas:
                if area.type == fallback_area_type:
                    areas.add(area)

        if areas:
            area = max(areas, key=lambda area: area.width + area.height)

    if area:
        for region in area.regions:
            if region.type == "WINDOW":
                return region
    return None


def point_under_mouse(context: Context, mouse_pos_region: V, mouse_pos_window: V = None, region: Region = None):
    """Return the point in 3D space under the mouse position"""
    if region is None:
        if getattr(context, "region", None) is not None:
            region = context.region
        else:
            region = get_active_window_region(mouse_pos_window or V((0, 0)), fallback_area_type="VIEW_3D")
            if region is None:
                raise ValueError("Cannot find the active region")
            mouse_win = mouse_pos_window if mouse_pos_window is not None else V((region.width / 2, region.height / 2))
            mouse_pos_region = V(mouse_win) - V((region.x, region.y))
            if any(c < 0 for c in mouse_pos_region):
                mouse_pos_region = V((region.width / 2, region.height / 2))

    if region is None or getattr(region, "data", None) is None:
        raise ValueError("Cannot find the active region")

    depsgraph = context.evaluated_depsgraph_get()
    r3d = region.data

    view_vector = V(region_2d_to_vector_3d(region, r3d, mouse_pos_region))
    ray_origin = V(region_2d_to_origin_3d(region, r3d, mouse_pos_region))

    hit, location, *_ = context.scene.ray_cast(depsgraph, ray_origin, view_vector)

    if not hit:
        # If the ray doesn't intersect with any mesh, place on the XY ground plane.
        # Never divide by zero for horizontal view rays (abs(view_vector.z) ~ 0).
        if abs(view_vector.z) < 1e-6:
            direction = view_vector.normalized() if view_vector.length > 1e-8 else V((0, -1, 0))
            location = ray_origin + direction * max(ray_origin.length, 1.0) * 2.0
        elif (view_vector.z > 0 and ray_origin.z > 0) or (view_vector.z < 0 and ray_origin.z < 0):
            location = ray_origin + view_vector * (max(ray_origin.length, 1.0) / 2)
        else:
            t = -ray_origin.z / view_vector.z
            location = ray_origin + view_vector * t
    return V(location)
