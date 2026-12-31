"""Catalog UTF-8 encoding, whitespace line handling, sanitization and atomic writes.

    python tests/plain/catalog_utf8_atomic.py
"""
import importlib.util
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ab_catalog", ROOT / "asset_bridge_fork" / "helpers" / "catalog.py")
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)

checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


check("sanitize_segment removes / \\ : and control chars",
      catalog.sanitize_segment("metal:hard/alloy\\x\n") == "metal;hard-alloy-x")
check("sanitize_segment strips control chars and newlines",
      "\n" not in catalog.sanitize_segment("a\x00\nb") and catalog.sanitize_segment("a\x00\nb") == "ab")
check("sanitize_segment rejects '.' and '..' traversal segments",
      catalog.sanitize_segment("..") not in {".", ".."} and catalog.sanitize_segment(".") not in {".", ".."})
check("sanitize_catalog_name converts colons and newlines to safe text",
      catalog.sanitize_catalog_name("foo:bar\nbaz").count(":") == 0
      and "\n" not in catalog.sanitize_catalog_name("foo:bar\nbaz"))

with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    path = td / "blender_assets.cats.txt"
    # Pre-populate messy UTF-8 catalog with whitespace-only lines, CRLF and extra colons.
    messy = (
        "# comment\r\n"
        "VERSION 1\r\n"
        "\r\n"
        "   \t  \n"
        "11111111-1111-1111-1111-111111111111:Møbel/Træ:Møbel:Træ\r\n"
        "22222222-2222-2222-2222-222222222222:Metal:Rouille:Métal\n"
    )
    path.write_text(messy, encoding="utf-8")

    cat_file = catalog.AssetCatalogFile(td, load_from_file=True)
    check("UTF-8 catalog parses cleanly and skips whitespace-only lines", len(cat_file.catalogs) == 2)
    text_after = path.read_text(encoding="utf-8")
    entry_lines = [ln for ln in text_after.splitlines() if ln and not ln.startswith(("#", "VERSION"))]
    check("every catalog line has exactly 3 colon-separated fields and UTF-8 round-trips",
          all(ln.count(":") == 2 for ln in entry_lines) and "Møbel" in text_after)

    # Atomic write spy: verify os.replace called with a same-dir temp file and no .tmp remains.
    replace_calls = []
    orig_replace = catalog.os.replace

    def spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return orig_replace(src, dst)

    catalog.os.replace = spy_replace
    try:
        cat_file.add_catalog("Spécie:Nouvelle", "Matériel/Spécial:Chaud")
        out = cat_file.write()
        cat_file2 = catalog.AssetCatalogFile(td, load_from_file=True)
    finally:
        catalog.os.replace = orig_replace

    check("write uses os.replace from temp file in same directory",
          any(src.parent == dst.parent == td and dst == path for src, dst in replace_calls))
    check("no leftover .tmp files after atomic catalog write", not list(td.glob("*.tmp")))
    check("sanitized special-category catalog round-trips in UTF-8",
          "Matériel/Spécial;Chaud" in cat_file2.catalogs)
    check("all stored paths/names contain no raw newlines or unescaped separator issues",
          all(":" not in c.name and "\n" not in c.name and "\n" not in c.path for c in cat_file2.catalogs.values()))

    # ensure_catalog_exists with clean_path is idempotent even when name != path.
    n_before = len(cat_file2.catalogs)
    cat_file2.ensure_catalog_exists("LabelOnly", "Parent/Child Path")
    cat_file2.ensure_catalog_exists("LabelOnly", "Parent/Child Path")
    check("ensure_catalog_exists deduplicates by catalog path", len(cat_file2.catalogs) == n_before + 1)

print(f"ALL {checks} CHECKS PASSED")
