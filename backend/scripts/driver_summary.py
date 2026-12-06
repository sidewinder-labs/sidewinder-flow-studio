"""Print a one-line summary of the connection types this image has and whether
each one's driver imports, plus the optional libraries. Run at Docker build
time so a missing driver shows up in the build log instead of as a failed
connection test in the UI.

The types come from the registry: the built-in ones and those of the
connector packs built into the image (SFS_PLUGINS), so nothing here lists
databases by hand."""
import importlib
import logging

logging.disable(logging.WARNING)

from app import connectors                    # noqa: E402
from app.engine.registry import load_plugins  # noqa: E402

LIBRARIES = {"fastread": "connectorx", "deltalake": "deltalake", "iceberg": "pyiceberg",
             "sqlglot": "sqlglot", "ibis": "ibis"}


def importable(module: str) -> bool:
    try:
        importlib.import_module(module)
        return True
    except Exception:
        return False


load_plugins()
status = {t.dialect: t.available()[0] for t in connectors.all_types()}
status |= {name: importable(mod) for name, mod in LIBRARIES.items()}
ok = [n for n, good in status.items() if good]
missing = [n for n, good in status.items() if not good]
print(f"SFS drivers: {len(ok)}/{len(status)} ok: {' '.join(ok) or '-'}"
      f" | missing: {' '.join(missing) or '-'}")
