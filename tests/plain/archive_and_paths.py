"""ZIP member/type/size validation and safe filename validation (stdlib only).

    python tests/plain/archive_and_paths.py
"""
import importlib.util
import stat
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


archives = load("ab_archives", "asset_bridge_fork/helpers/archives.py")
downloads = load("ab_downloads_val", "asset_bridge_fork/helpers/downloads.py")

checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


def raises_safety(fn):
    try:
        fn()
    except archives.ArchiveSafetyError:
        return True
    except Exception:
        return False
    return False


check("validate_file_name accepts a normal asset filename",
      downloads.validate_file_name("Asset_1k_Color.png") == "Asset_1k_Color.png")


def bad_name(name):
    try:
        downloads.validate_file_name(name)
    except ValueError:
        return True
    return False


for bad in ("", ".", "..", "../x.png", "sub/x.png", "sub\\x.png", "a\x00b.png", "C:evil.png", "a..b.png"):
    check(f"validate_file_name rejects {bad!r}", bad_name(bad))


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            if mode is None:
                zf.writestr(name, data)
            else:
                info = zipfile.ZipInfo(name)
                info.external_attr = (mode | 0o644) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, data)


with tempfile.TemporaryDirectory() as td:
    td = Path(td)

    # Traversal / absolute / drive / backslash members rejected before any extraction.
    for member in ("../escape.txt", "/abs.txt", "C:/drive.txt", "sub/../../up.txt", "a\\b.txt", "sub/./x.txt"):
        zpath = td / "bad_path.zip"
        make_zip(zpath, [("good_File.png", b"ok", None), (member, b"bad", None)])
        out = td / "out_bad"
        out.mkdir(exist_ok=True)
        ok = raises_safety(lambda z=zpath, d=out: archives.extract_zip_safely(z, d))
        check(f"unsafe ZIP member {member!r} rejected and extracts nothing",
              ok and list(out.iterdir()) == [])

    # Symlink / special file member rejected.
    zlink = td / "symlink.zip"
    make_zip(zlink, [("link.png", b"target", stat.S_IFLNK)])
    out_link = td / "out_link"
    check("symlink ZIP member rejected", raises_safety(
        lambda: archives.extract_zip_safely(zlink, out_link)
    ) and not out_link.exists())

    # Member-count cap.
    zmany = td / "many.zip"
    make_zip(zmany, [(f"f_{i}.png", b"x", None) for i in range(5)])
    check("member count cap enforced", raises_safety(
        lambda: archives.extract_zip_safely(zmany, td / "o_many", max_members=4)
    ))

    # Per-member uncompressed size cap (even though compressed size is tiny).
    zbomb = td / "member_bomb.zip"
    make_zip(zbomb, [("Asset_1k_Color.png", b"a" * 5000, None)])
    check("per-member uncompressed cap not fooled by compression", raises_safety(
        lambda: archives.extract_zip_safely(zbomb, td / "o_mb", max_member_bytes=1000)
    ))

    # Total uncompressed size cap across members.
    ztot = td / "total_bomb.zip"
    make_zip(ztot, [(f"Asset_map{i}.png", b"b" * 1000, None) for i in range(3)])
    check("total uncompressed byte cap enforced", raises_safety(
        lambda: archives.extract_zip_safely(ztot, td / "o_tot", max_total_bytes=2500)
    ))

    # Case-insensitive duplicate targets rejected (cross-platform collision safety).
    zdup = td / "dup.zip"
    make_zip(zdup, [("Asset_Color.png", b"1", None), ("asset_color.png", b"2", None)])
    check("duplicate case-colliding ZIP paths rejected", raises_safety(
        lambda: archives.extract_zip_safely(zdup, td / "o_dup")
    ))

    # Valid ZIP containing explicit directory entries (subdir/ and __MACOSX/) extracts files only.
    zok = td / "valid_dirs.zip"
    make_zip(zok, [
        ("subdir/", b"", stat.S_IFDIR),
        ("__MACOSX/", b"", stat.S_IFDIR),
        ("Asset_Color.png", b"color-bytes", None),
        ("subdir/Asset_NormalGL.png", b"norm-bytes", None),
        ("__MACOSX/._Asset_Color.png", b"junk", None),
    ])
    out_ok = td / "out_ok"
    extracted = archives.extract_zip_safely(zok, out_ok)
    check("valid ZIP with subdirectory and __MACOSX entries extracts files safely",
          len(extracted) == 3
          and (out_ok / "Asset_Color.png").read_bytes() == b"color-bytes"
          and (out_ok / "subdir" / "Asset_NormalGL.png").read_bytes() == b"norm-bytes"
          and all(p.is_file() for p in extracted))

print(f"ALL {checks} CHECKS PASSED")
