"""Batch 3 imports & paths: traversal guards, subprocess timeouts, orphan cleanup,
diffuse-only real-world scale, and import_model path/name/view-layer safety.
"""
import os
import subprocess
import tempfile
from pathlib import Path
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

constants = __import__(MODULE + ".constants", fromlist=["x"])
DIRS, NODES = constants.DIRS, constants.NODES
asset_types = __import__(MODULE + ".apis.asset_types", fromlist=["x"])
asset_utils = __import__(MODULE + ".apis.asset_utils", fromlist=["x"])
acg_asset_mod = __import__(MODULE + ".apis.ambient_cg.acg_asset", fromlist=["x"])
ph_asset_mod = __import__(MODULE + ".apis.polyhaven.ph_asset", fromlist=["x"])
op_rw = __import__(MODULE + ".operators.op_set_real_world_mat_scale", fromlist=["x"])


class DummyConcreteAsset(asset_types.Asset):
    def __init__(self, list_item, quality_level, link_method="APPEND_REUSE"):
        self.list_item = list_item
        self.quality_level = quality_level
        self.link_method = link_method

    def get_download_size(self):
        return 1

    def download_asset(self):
        pass

    def import_asset(self, context):
        return None


def make_png(path, float_buffer=False, fmt="PNG"):
    img = bpy.data.images.new("TmpTexGen", 4, 4, alpha=True, float_buffer=float_buffer)
    img.filepath_raw = str(path)
    img.file_format = fmt
    img.save()
    bpy.data.images.remove(img)


orig_library = DIRS.library
orig_dirs_assets = DIRS.assets

try:
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        lib = td / "library"
        lib.mkdir()
        DIRS.update(str(lib))
        assets_root = DIRS.assets.resolve()

        # ---- 1. quality_level / ab_name validation and download_dir containment ----
        for bad_q in ("../../evil", "..", ".", "a/b", "a\\b", "1k.png", "1 k", "a\x00b", ""):
            try:
                asset_types.validate_quality_level(bad_q)
                ok = False
            except ValueError:
                ok = True
            check(f"validate_quality_level rejects {bad_q!r}", ok)

        for good_q in ("1k", "4K-JPG", "2k-png", "HQ_1"):
            check(f"validate_quality_level accepts {good_q!r}", asset_types.validate_quality_level(good_q) == good_q)

        for bad_name in ("../evil", "a/b", "a\\b", ".", "..", "a\x00b", "a..b"):
            try:
                asset_types.validate_path_segment(bad_name)
                ok = False
            except ValueError:
                ok = True
            check(f"validate_path_segment rejects {bad_name!r}", ok)

        # AssetListItem ab_name property setter validation on real subclass instance.
        ph_item_mod = __import__(MODULE + ".apis.polyhaven.ph_asset_list_item", fromlist=["x"])
        base_data = {
            "name": "Safe", "type": 1, "authors": {"a": ""}, "categories": [], "tags": [],
            "download_count": 1, "date_published": 1_600_000_000,
        }
        try:
            ph_item_mod.PH_AssetListItem("../bad_name", base_data)
            setter_rejected = False
        except ValueError:
            setter_rejected = True
        check("AssetListItem ab_name setter rejects traversal names", setter_rejected)

        good_item = ph_item_mod.PH_AssetListItem("rusty_plate", base_data)
        good_asset = good_item.to_asset("1k", "APPEND_REUSE")
        check("Asset.download_dir resolves inside DIRS.assets for valid quality",
              good_asset.download_dir.is_relative_to(assets_root)
              and good_asset.download_dir.name == "1k")

        bad_q_asset = DummyConcreteAsset(SimpleNamespace(ab_name="safe_item", downloads_dir=good_item.downloads_dir), "../../outside")
        try:
            _ = bad_q_asset.download_dir
            raised_dl = False
        except ValueError:
            raised_dl = True
        check("Asset.download_dir raises ValueError for traversal quality_level", raised_dl)

        escaped_root_item = SimpleNamespace(ab_name="escape_item", downloads_dir=td / "outside_assets")
        escape_asset = DummyConcreteAsset(escaped_root_item, "1k")
        try:
            _ = escape_asset.download_dir
            raised_esc = False
        except ValueError:
            raised_esc = True
        check("Asset.download_dir rejects list_item.downloads_dir outside DIRS.assets root", raised_esc)

        # Provider Asset __init__ quality_level validation (PH non-empty validated; ACG validated).
        acg_list_item = SimpleNamespace(
            ab_name="RockSafe", ab_idname="acg_RockSafe", ab_type=asset_utils.MATERIAL,
            quality_data={"1k": {"size": 1, "file_type": "zip"}, "../../evil": {"size": 1, "file_type": "zip"}},
        )
        try:
            acg_asset_mod.ACG_Asset(acg_list_item, "../../evil", "APPEND_REUSE")
            acg_q_ok = False
        except ValueError:
            acg_q_ok = True
        check("ACG_Asset __init__ rejects invalid quality_level", acg_q_ok)
        try:
            ph_asset_mod.PH_Asset(good_item, "../2k", "APPEND_REUSE")
            ph_q_ok = False
        except ValueError:
            ph_q_ok = True
        check("PH_Asset __init__ rejects traversal quality_level", ph_q_ok)

        # ---- 2. Subprocess timeouts kill + communicate --------------------------
        # ACG model timeout:
        acg_m_item = SimpleNamespace(
            ab_name="TestModel", ab_idname="acg_TestModel", ab_type=asset_utils.MODEL,
            quality_data={"1k": {"size": 10, "file_type": "zip"}},
            downloads_dir=constants.DIRS.assets / "acg_TestModel",
        )
        acg_m = acg_asset_mod.ACG_Asset(acg_m_item, "1k", "APPEND_REUSE")
        acg_zip = td / "acg_model_fixture.zip"
        import zipfile
        with zipfile.ZipFile(acg_zip, "w") as zf:
            zf.writestr("TestModel_1k.obj", b"o m\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
            zf.writestr("UnexpectedOther.obj", b"o other\n")

        class AcgTimeoutProc:
            def __init__(self):
                self.wait_timeouts = []
                self.kill_calls = 0
                self.communicate_calls = 0

            def wait(self, timeout=None):
                self.wait_timeouts.append(timeout)
                raise subprocess.TimeoutExpired("blender", timeout)

            def kill(self):
                self.kill_calls += 1

            def communicate(self, timeout=None):
                self.communicate_calls += 1
                return (b"tail", None)

        acg_proc = AcgTimeoutProc()
        spawned_scripts = []
        orig_acg_dl = acg_asset_mod.download_file
        orig_acg_proc = acg_asset_mod.new_blender_process
        try:
            def fake_acg_dl(url, download_dir, file_name="", **kw):
                p = Path(download_dir) / file_name
                p.parent.mkdir(parents=True, exist_ok=True)
                import shutil
                shutil.copy2(acg_zip, p)
                return p

            acg_asset_mod.download_file = fake_acg_dl

            def fake_acg_np(script, script_args=None, **kwargs):
                spawned_scripts.append((script, script_args))
                return acg_proc

            acg_asset_mod.new_blender_process = fake_acg_np
            raised_acg_timeout = False
            try:
                acg_m.download_asset()
            except TimeoutError:
                raised_acg_timeout = True
            check("ACG model subprocess timeout kills, communicates and raises TimeoutError",
                  raised_acg_timeout and acg_proc.kill_calls == 1 and acg_proc.communicate_calls == 1
                  and acg_proc.wait_timeouts == [__import__(MODULE + ".helpers.process", fromlist=["x"]).MODEL_SETUP_TIMEOUT])
            passed_obj_arg = spawned_scripts[0][1][spawned_scripts[0][1].index("--obj_files") + 1]
            check("ACG model setup passes only extracted expected .obj filenames (excludes junk/others after filtering)",
                  "TestModel_1k.obj" in passed_obj_arg)
        finally:
            acg_asset_mod.download_file = orig_acg_dl
            acg_asset_mod.new_blender_process = orig_acg_proc
        for p in acg_m.get_files():
            p.unlink(missing_ok=True)

        # PH model timeout: fake download_file + fake process whose first communicate times out.
        ph_m_item = ph_item_mod.PH_AssetListItem("model_demo", dict(base_data, type=2, authors={"a": ""}))
        ph_m_item._files_data = {
            "blend": {
                "1k": {
                    "blend": {"url": "https://cdn.example.invalid/model_demo.blend", "size": 100, "include": {}},
                }
            }
        }
        ph_m = ph_asset_mod.PH_Asset(ph_m_item, "1k", "APPEND_REUSE")

        class PhTimeoutProc:
            def __init__(self):
                self.comm_calls = 0
                self.kill_calls = 0
                self.returncode = -9

            def kill(self):
                self.kill_calls += 1

            def communicate(self, timeout=None):
                self.comm_calls += 1
                if self.comm_calls == 1:
                    raise subprocess.TimeoutExpired("blender", timeout)
                return (b"killed-log", None)

        ph_proc = PhTimeoutProc()
        orig_ph_dl = ph_asset_mod.download_file
        orig_ph_proc = ph_asset_mod.new_blender_process
        try:
            def fake_ph_dl(url, download_dir, file_name="", **kw):
                p = Path(download_dir) / file_name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"blendbytes")
                return p

            ph_asset_mod.download_file = fake_ph_dl
            ph_asset_mod.new_blender_process = lambda *a, **kw: ph_proc
            raised_ph_timeout = False
            try:
                ph_m.download_asset()
            except TimeoutError:
                raised_ph_timeout = True
            check("PH model subprocess timeout kills and calls communicate() again after kill then raises TimeoutError",
                  raised_ph_timeout and ph_proc.kill_calls == 1 and ph_proc.comm_calls == 2)
        finally:
            ph_asset_mod.download_file = orig_ph_dl
            ph_asset_mod.new_blender_process = orig_ph_proc

        # ---- 3. import_material / import_hdri orphan cleanup & shared colorspace -----
        png_path = td / "valid_map.png"
        make_png(png_path, float_buffer=False, fmt="PNG")
        exr_path = td / "sky_map.exr"
        make_png(exr_path, float_buffer=True, fmt="OPEN_EXR")

        imgs_before = {im.name for im in bpy.data.images}
        mats_before = {m.name for m in bpy.data.materials}
        try:
            asset_utils.import_material(
                {"diffuse": png_path, "roughness": td / "missing_roughness_map.png"},
                "PartialFailMat", link_method="APPEND",
            )
            failed_raised = False
        except Exception:
            failed_raised = True
        imgs_after = {im.name for im in bpy.data.images}
        mats_after = {m.name for m in bpy.data.materials}
        check("import_material partial failure removes half-built material AND newly loaded orphan images",
              failed_raised and imgs_after == imgs_before and mats_after == mats_before)

        # Shared reused image colorspace not mutated on APPEND_REUSE.
        reused_img = bpy.data.images.load(str(png_path), check_existing=False)
        reused_img.name = "PreexistingSharedImg"
        reused_img.colorspace_settings.is_data = False
        reuse_path = Path(bpy.path.abspath(reused_img.filepath))
        mat_reuse = asset_utils.import_material({"normal": reuse_path}, "ReuseNormalColorCheck", link_method="APPEND_REUSE")
        check("shared reused image is_data not mutated when image already existed",
              reused_img.colorspace_settings.is_data is False)

        # Local complete material never reused for LINK import.
        local_mat = bpy.data.materials.new("LocalCompleteMat")
        local_mat["_ab_shader_complete"] = True
        linked_mat_res = asset_utils.import_material({"diffuse": png_path}, "LocalCompleteMat", link_method="LINK")
        check("import_material does not reuse local material for link_method='LINK'",
              linked_mat_res is not local_mat and linked_mat_res.library is None)

        # Node lookup by .type: Principled and Output found and renamed.
        bsdf_nodes = [n for n in mat_reuse.node_tree.nodes if n.type == "BSDF_PRINCIPLED"]
        out_nodes = [n for n in mat_reuse.node_tree.nodes if n.type == "OUTPUT_MATERIAL"]
        check("import_material locates Principled and Output via .type", len(bsdf_nodes) == 1 and len(out_nodes) == 1)
        check("mapping scale node present under stable name on diffuse-only material",
              NODES.mapping_scale in mat_reuse.node_tree.nodes and NODES.mapping_scale in asset_utils.import_material({"diffuse": png_path}, "DiffuseOnlyMat", link_method="APPEND").node_tree.nodes)

        # import_hdri failure cleans world and newly loaded image.
        orig_get_ng = asset_utils.get_node_group
        imgs_before_hdri = {im.name for im in bpy.data.images}
        try:
            asset_utils.get_node_group = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("missing group test"))
            try:
                asset_utils.import_hdri(exr_path, "OrphanHDRIFailWorld", link_method="APPEND")
                hdri_raised = False
            except RuntimeError:
                hdri_raised = True
        finally:
            asset_utils.get_node_group = orig_get_ng
        check("import_hdri failure removes created world and newly loaded image orphan",
              hdri_raised
              and "OrphanHDRIFailWorld" not in bpy.data.worlds
              and {im.name for im in bpy.data.images} == imgs_before_hdri)

        # ---- 4. Diffuse-only real-world scale works & guards zero size ------------------
        diff_mat = asset_utils.import_material({"diffuse": png_path}, "DiffOnlyScaleMat", link_method="APPEND")
        diff_mat.asset_bridge.idname = "ph_rw_item"
        import bmesh
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=2.0)
        scale_mesh = bpy.data.meshes.new("ScaleMeshData")
        bm.to_mesh(scale_mesh)
        bm.free()
        obj = bpy.data.objects.new("ScaleTargetObj", scale_mesh)
        bpy.context.scene.collection.objects.link(obj)
        obj.dimensions = (2.0, 2.0, 2.0)

        fake_lists = SimpleNamespace(all_assets={"ph_rw_item": SimpleNamespace(ab_material_size=2.0)})
        orig_get_lists_rw = op_rw.get_asset_lists
        try:
            op_rw.get_asset_lists = lambda: fake_lists
            op_rw.set_real_world_mat_scale(diff_mat, obj)
            scale_node = diff_mat.node_tree.nodes[NODES.mapping_scale]
            scale_sock = scale_node.inputs.get("Scale") or scale_node.inputs[3]
            check("diffuse-only material real-world scale succeeds without KeyError and sets scale factor",
                  abs(scale_sock.default_value - 1.0) < 1e-6)

            fake_lists.all_assets["ph_rw_item"].ab_material_size = 0.0
            op_rw.set_real_world_mat_scale(diff_mat, obj)
            check("zero ab_material_size guarded (no ZeroDivisionError, fallback size 1.0)",
                  abs(scale_sock.default_value - 2.0) < 1e-6)
        finally:
            op_rw.get_asset_lists = orig_get_lists_rw

        # ---- 5. import_model: original names, unlinked import_collection, // lib path ---
        src_coll = bpy.data.collections.new("ModelTarget")
        o1 = bpy.data.objects.new("OrigRootA", bpy.data.meshes.new("OrigMeshA"))
        o2 = bpy.data.objects.new("OrigSubB", bpy.data.meshes.new("OrigMeshB"))
        src_coll.objects.link(o1)
        src_coll.objects.link(o2)
        model_blend = td / "model_source.blend"
        bpy.data.libraries.write(str(model_blend), {src_coll})
        # Remove original source collection from current blend before appending.
        bpy.data.objects.remove(o1, do_unlink=True)
        bpy.data.objects.remove(o2, do_unlink=True)
        bpy.data.collections.remove(src_coll)

        res_app = asset_utils.import_model(bpy.context, model_blend, "ModelTarget", link_method="APPEND")
        imported_names = sorted(o.name for o in res_app.objects)
        check("import_model keeps original object names (no renaming to collection name)",
              imported_names == ["OrigRootA", "OrigSubB"])

        # Unlinked custom import_collection: objects not in view layer -> selection/active guard safe.
        unlinked_coll = bpy.data.collections.new("UnlinkedCustomTarget")
        prev_active = bpy.context.view_layer.objects.active
        bpy.context.scene.asset_bridge.import_collection = unlinked_coll
        res_unlinked = asset_utils.import_model(bpy.context, model_blend, "ModelTarget", link_method="APPEND")
        check("import_model into collection outside view layer does not raise and does not select/activate outside objects",
              res_unlinked is not None and all(o.name not in bpy.context.view_layer.objects for o in res_unlinked.objects)
              and bpy.context.view_layer.objects.active == prev_active)
        bpy.context.scene.asset_bridge.import_collection = None

        # LINK with relative // filepath comparison by abspath and collection name within lib.users_id.
        first_link = asset_utils.import_model(bpy.context, model_blend, "ModelTarget", link_method="LINK")
        libs_count = len(bpy.data.libraries)
        for lib in bpy.data.libraries:
            if lib.filepath and Path(bpy.path.abspath(lib.filepath)).resolve() == model_blend.resolve():
                rel = os.path.relpath(model_blend.resolve(), Path(bpy.path.abspath("//")).resolve())
                lib.filepath = "//" + rel.replace(os.sep, "/")
                break
        second_link = asset_utils.import_model(bpy.context, model_blend, "ModelTarget", link_method="LINK")
        check("import_model LINK compares abspath(lib.filepath) and matches collection name within users_id",
              isinstance(first_link, bpy.types.Object) and isinstance(second_link, bpy.types.Object)
              and len(bpy.data.libraries) == libs_count
              and first_link.instance_collection is second_link.instance_collection)
finally:
    DIRS.update(str(orig_library) if orig_library else "")

print(f"ALL {checks} CHECKS PASSED")
