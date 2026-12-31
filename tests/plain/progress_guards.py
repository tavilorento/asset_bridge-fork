"""Progress max<=0 guards, thread-safe increment, and instance-only end() cleanup.

    python tests/plain/progress_guards.py
"""
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = "ab_progress_test_pkg"

calls = []
redraws = []


def update_prop(data, name, value):
    calls.append((name, value))
    if data is not None:
        setattr(data, name, value)


def force_ui_update(*args, **kwargs):
    redraws.append((args, kwargs))


checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


parent = types.ModuleType(PKG)
parent.__path__ = []
helpers_pkg = types.ModuleType(f"{PKG}.helpers")
helpers_pkg.__path__ = []
mt_mod = types.ModuleType(f"{PKG}.helpers.main_thread")
mt_mod.update_prop = update_prop
mt_mod.force_ui_update = force_ui_update

saved = {k: sys.modules.get(k) for k in (PKG, f"{PKG}.helpers", f"{PKG}.helpers.main_thread")}
sys.modules[PKG] = parent
sys.modules[f"{PKG}.helpers"] = helpers_pkg
sys.modules[f"{PKG}.helpers.main_thread"] = mt_mod
try:
    spec = importlib.util.spec_from_file_location(
        f"{PKG}.helpers.progress", ROOT / "asset_bridge_fork" / "helpers" / "progress.py"
    )
    prog_mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{PKG}.helpers.progress"] = prog_mod
    spec.loader.exec_module(prog_mod)
    Progress = prog_mod.Progress

    class DummyData:
        pass

    d_zero = DummyData()
    p_zero = Progress(0, d_zero, "progress_prop")
    check("Progress(max=0) does not raise ZeroDivisionError", p_zero.read() == 0.0)
    p_zero.progress = 50
    check("Progress(max=0).read stays 0.0 when progress changes", p_zero.read() == 0.0 and p_zero.progress == 50)
    p_zero.progress = 0

    p_neg = Progress(-5, DummyData(), "progress_prop")
    p_neg.progress = 10
    check("Progress(max<0).read returns 0.0", p_neg.read() == 0.0)

    d1, d2 = DummyData(), DummyData()
    p1 = Progress(10, d1, "progress_prop")
    p2 = Progress(20, d2, "progress_prop")
    check("initial _active flag set on both instances",
          d1.progress_prop_active is True and d2.progress_prop_active is True)

    p1.progress = 5
    check("normal progress percentage computes", p1.read() == 50.0 and d1.progress_prop == 50.0)

    p1.end()
    check("end() clears instance data/propname and resets _progress",
          p1.data is None and p1.propname == "" and p1.progress == 0 and d1.progress_prop_active is False)
    check("end() on one instance leaves other instance's state untouched",
          p2.data is d2 and p2.propname == "progress_prop" and d2.progress_prop_active is True)

    p1.end()
    p1.cancel()
    check("end() and cancel() are safe after instance cleanup",
          p1.data is None and p1.cancelled is True and d2.progress_prop_active is True)

    # Threaded increment smoke check (lock-protected updates).
    p_inc = Progress(1000, DummyData(), "progress_prop")
    threads = []
    for _ in range(4):
        t = __import__("threading").Thread(target=lambda: [p_inc.increment(1) for _ in range(50)])
        threads.append(t)
        t.start()
    for t in threads:
        t.join()
    check("increment() accumulates across threads without lost updates", p_inc.progress == 200)
finally:
    for name, value in saved.items():
        if value is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = value
    sys.modules.pop(f"{PKG}.helpers.progress", None)

print(f"ALL {checks} CHECKS PASSED")
