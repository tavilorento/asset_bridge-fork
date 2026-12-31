"""HTTP download_file policy/filename checks and ambientCG safe ZIP/HDRI integration.

All HTTP is against a local 127.0.0.1 mock server with explicit opt-in; production
download calls are never made. Runs headless with --background --factory-startup.
"""
import os
import shutil
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

asset_utils = __import__(MODULE + ".apis.asset_utils", fromlist=["x"])
acg_asset_mod = __import__(MODULE + ".apis.ambient_cg.acg_asset", fromlist=["x"])
archives = __import__(MODULE + ".helpers.archives", fromlist=["x"])
http = __import__(MODULE + ".helpers.http", fromlist=["x"])
constants = __import__(MODULE + ".constants", fromlist=["x"])

ACG_Asset = acg_asset_mod.ACG_Asset
HDRI = asset_utils.HDRI
MATERIAL = asset_utils.MATERIAL

BODY = b"asset-payload-bytes" * 1000


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/ok":
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY)
        elif self.path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_address[1]}"


def write_zip(path, names_and_data, dirs=()):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for d in dirs:
            zf.writestr(d, b"")
        for name, data in names_and_data:
            zf.writestr(name, data)


try:
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        constants.set_runtime_dir(td / "runtime_override")
        lib_root = td / "lib_root"
        lib_root.mkdir()
        constants.DIRS.update(str(lib_root))
        try:
            # ---- HTTP download_file policy & filename validation -------------------
            blocked_file = td / "should_not_exist.bin"
            try:
                asset_utils.download_file(f"{base}/ok", td, blocked_file.name)
                blocked = False
            except OSError:
                blocked = True
            check("download_file rejects http:// without allow_local_http opt-in", blocked and not blocked_file.exists())

            for bad in ("../escape.bin", "sub/escape.bin", "sub\\escape.bin", "bad\x00name.bin", "C:bad.bin"):
                try:
                    asset_utils.download_file(f"{base}/ok", td / "http", bad, allow_local_http=True)
                    ok = False
                except ValueError:
                    ok = True
                check(f"download_file rejects unsafe file_name {bad!r} before network",
                      ok and not (td / "escape.bin").exists())

            ok_path = asset_utils.download_file(f"{base}/ok", td / "http", "safe_name.bin", allow_local_http=True)
            check("download_file with local opt-in writes exact file via unique temp",
                  ok_path.read_bytes() == BODY and not list(ok_path.parent.glob("*.part")))

            try:
                asset_utils.download_file("file:///etc/passwd", td / "http", "stolen.txt", allow_local_http=True)
                file_ok = False
            except OSError:
                file_ok = True
            check("download_file blocks file:// scheme even with local http opt-in",
                  file_ok and not (td / "http" / "stolen.txt").exists())

            # ---- ACG file_type allowlist --------------------------------------------
            for bad_type in ("exe", "../zip", "zip/evil", "", None):
                item = SimpleNamespace(
                    ab_name="TestRock",
                    ab_idname="acg_TestRock",
                    ab_type=MATERIAL,
                    quality_data={"1k": {"size": 10, "file_type": bad_type}},
                    downloads_dir=constants.DIRS.assets / "acg_TestRock",
                )
                try:
                    ACG_Asset(item, "1k", "APPEND_REUSE")
                    allowed = True
                except ValueError:
                    allowed = False
                check(f"ACG_Asset rejects file_type {bad_type!r}", not allowed)

            # ---- ACG material ZIP: dir entries, __MACOSX, junk filters -------------
            item_m = SimpleNamespace(
                ab_name="TestMat",
                ab_idname="acg_TestMat",
                ab_type=MATERIAL,
                quality_data={"1k": {"size": 100, "file_type": "zip"}},
                downloads_dir=constants.DIRS.assets / "acg_TestMat",
            )
            asset_m = ACG_Asset(item_m, "1k", "APPEND_REUSE")
            ddir = asset_m.download_dir
            ddir.mkdir(parents=True)
            preexisting_file = ddir / "user_notes.txt"
            preexisting_file.write_bytes(b"keep me")
            preexisting_dir = ddir / "existing_dir"
            preexisting_dir.mkdir()

            fixture_zip = td / "material_fixture.zip"
            write_zip(
                fixture_zip,
                [
                    ("TestMat_1k_Color.png", b"diffuse-bytes"),
                    ("subdir/TestMat_1k_Roughness.png", b"rough-bytes"),
                    ("TestMat_1k_NormalDX.png", b"dx-normal"),
                    ("TestMat_1k_PREVIEW.png", b"preview"),
                    ("TestMat_1k_extra.usdc", b"usd-data"),
                    ("__MACOSX/._TestMat_1k_Color.png", b"resource-fork"),
                ],
                dirs=("subdir/", "__MACOSX/", "empty_subdir/"),
            )

            orig_download_file = acg_asset_mod.download_file

            def fake_download(url, download_dir, file_name="", **kwargs):
                dest = Path(download_dir) / file_name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fixture_zip, dest)
                return dest

            acg_asset_mod.download_file = fake_download
            try:
                asset_m.download_asset()
            finally:
                acg_asset_mod.download_file = orig_download_file

            check("ACG extraction moves nested & root asset images into download_dir",
                  (ddir / "TestMat_1k_Color.png").read_bytes() == b"diffuse-bytes"
                  and (ddir / "TestMat_1k_Roughness.png").read_bytes() == b"rough-bytes")
            check("ACG extraction ignores __MACOSX resource forks and preview/dx/usdc junk",
                  not (ddir / "__MACOSX").exists()
                  and not (ddir / "._TestMat_1k_Color.png").exists()
                  and not (ddir / "TestMat_1k_NormalDX.png").exists()
                  and not (ddir / "TestMat_1k_PREVIEW.png").exists()
                  and not (ddir / "TestMat_1k_extra.usdc").exists())
            check("ACG extraction never touches pre-existing files or directories",
                  preexisting_file.read_bytes() == b"keep me" and preexisting_dir.is_dir())
            check("ACG extraction cleans downloaded zip and temp extraction dir",
                  not (ddir / asset_m.file_name).with_suffix(".zip").exists()
                  and not (ddir / "TestMat_1k.zip").exists()
                  and not [p for p in ddir.iterdir() if p.name.startswith(".ab-extract-")])

            # ---- ACG HDRI deterministic .exr/.hdr selection -------------------------
            item_h = SimpleNamespace(
                ab_name="TestSky",
                ab_idname="acg_TestSky",
                ab_type=HDRI,
                quality_data={"2k": {"size": 100, "file_type": "zip"}},
                downloads_dir=constants.DIRS.assets / "acg_TestSky",
            )
            asset_h = ACG_Asset(item_h, "2k", "APPEND_REUSE")
            fixture_hdri_zip = td / "hdri_fixture.zip"
            write_zip(fixture_hdri_zip, [
                ("00_first_alphabetically.hdr", b"hdr-fake"),
                ("zz_deterministic.exr", b"exr-fake"),
                ("TestSky_readme_notes.txt", b"text notes kept by name"),
            ])

            def fake_hdri_download(url, download_dir, file_name="", **kwargs):
                dest = Path(download_dir) / file_name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fixture_hdri_zip, dest)
                return dest

            captured_hdri = []

            def fake_import_hdri(image_file, name, link_method):
                captured_hdri.append(Path(image_file).name)
                return bpy.data.worlds.new("FakeImportedHDRIWorld")

            prev_world = bpy.context.scene.world
            orig_import_hdri = acg_asset_mod.import_hdri
            acg_asset_mod.download_file = fake_hdri_download
            acg_asset_mod.import_hdri = fake_import_hdri
            fake_world = None
            try:
                asset_h.download_asset()
                fake_world = asset_h.import_asset(bpy.context)
            finally:
                acg_asset_mod.download_file = orig_download_file
                acg_asset_mod.import_hdri = orig_import_hdri
                bpy.context.scene.world = prev_world
                for w in list(bpy.data.worlds):
                    if w.name.startswith("FakeImportedHDRIWorld"):
                        bpy.data.worlds.remove(w)

            check("ACG HDRI import deterministically selects .exr over earlier-sorting .hdr/.txt",
                  captured_hdri == ["zz_deterministic.exr"] and fake_world is not None)

            # No HDRI files -> clean ValueError, never picks a text file or raises IndexError.
            for p in asset_h.get_files():
                if p.suffix.lower() in {".exr", ".hdr"}:
                    p.unlink()
            try:
                asset_h.import_asset(bpy.context)
                raised_value = False
            except ValueError:
                raised_value = True
            check("ACG HDRI with no .exr/.hdr files raises ValueError", raised_value)
            for p in asset_h.get_files():
                p.unlink()

            # ---- ACG ZIP size/member caps via integration --------------------------
            cap_item = SimpleNamespace(
                ab_name="CapMat",
                ab_idname="acg_CapMat",
                ab_type=MATERIAL,
                quality_data={"1k": {"size": 100, "file_type": "zip"}},
                downloads_dir=constants.DIRS.assets / "acg_CapMat",
            )
            cap_asset = ACG_Asset(cap_item, "1k", "APPEND_REUSE")
            cap_zip = td / "cap_fixture.zip"
            write_zip(cap_zip, [
                ("CapMat_1k_Color.png", b"small"),
                ("CapMat_1k_Normal.png", b"N" * 8192),
            ])

            def fake_cap_download(url, download_dir, file_name="", **kwargs):
                dest = Path(download_dir) / file_name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cap_zip, dest)
                return dest

            saved_member_cap = archives.MAX_ZIP_MEMBER_BYTES
            acg_asset_mod.download_file = fake_cap_download
            try:
                archives.MAX_ZIP_MEMBER_BYTES = 1024
                raised_cap = False
                try:
                    cap_asset.download_asset()
                except archives.ArchiveSafetyError:
                    raised_cap = True
            finally:
                archives.MAX_ZIP_MEMBER_BYTES = saved_member_cap
                acg_asset_mod.download_file = orig_download_file

            cap_dir = cap_asset.download_dir
            check("ACG per-member cap rejects oversized ZIP before any file moved",
                  raised_cap
                  and not (cap_dir / "CapMat_1k_Color.png").exists()
                  and not (cap_dir / "CapMat_1k_Normal.png").exists()
                  and not [p for p in cap_dir.iterdir() if p.name.startswith(".ab-extract-")])

            # Traversal member in ACG archive rejected too.
            trav_item = SimpleNamespace(
                ab_name="TravMat",
                ab_idname="acg_TravMat",
                ab_type=MATERIAL,
                quality_data={"1k": {"size": 100, "file_type": "zip"}},
                downloads_dir=constants.DIRS.assets / "acg_TravMat",
            )
            trav_asset = ACG_Asset(trav_item, "1k", "APPEND_REUSE")
            trav_zip = td / "trav_fixture.zip"
            write_zip(trav_zip, [("../evil.png", b"bad"), ("TravMat_1k_Color.png", b"good")])

            def fake_trav_download(url, download_dir, file_name="", **kwargs):
                dest = Path(download_dir) / file_name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(trav_zip, dest)
                return dest

            acg_asset_mod.download_file = fake_trav_download
            try:
                raised_trav = False
                try:
                    trav_asset.download_asset()
                except archives.ArchiveSafetyError:
                    raised_trav = True
            finally:
                acg_asset_mod.download_file = orig_download_file
            check("ACG traversal member rejected during asset download and temp dir cleaned",
                  raised_trav
                  and not (cap_dir.parent / "evil.png").exists()
                  and not (trav_asset.download_dir / "TravMat_1k_Color.png").exists()
                  and not [p for p in trav_asset.download_dir.iterdir() if p.name.startswith(".ab-extract-")])
        finally:
            constants.DIRS.update("")
            constants.set_runtime_dir(None)
finally:
    server.shutdown()
    server.server_close()

print(f"ALL {checks} CHECKS PASSED")
