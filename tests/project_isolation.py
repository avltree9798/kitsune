"""Import a generated project's own ``app``/``database``/``bootstrap`` packages without disturbing the fixture application's."""
import contextlib
import sys

NAMES = ("app", "database", "bootstrap", "config", "routes")


@contextlib.contextmanager
def project_modules(path):
    saved = {m: sys.modules.pop(m) for m in list(sys.modules) if m.split(".")[0] in NAMES}
    sys.path.insert(0, str(path))
    try:
        yield
    finally:
        sys.path.remove(str(path))
        for m in [m for m in sys.modules if m.split(".")[0] in NAMES]:
            del sys.modules[m]
        sys.modules.update(saved)
