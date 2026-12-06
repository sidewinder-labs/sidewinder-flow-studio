"""What a connector pack builds on: part of the plugin API (2.3 and later).

A pack's sql or storage type imports from here, never from other SFS
modules, so SFS can reorganise its internals without breaking packs:

    from app.connectors import kit

    def url(v: kit.ConnView) -> str:
        return kit.generic("clickhouse+http", 8123)(v)

Connections
    ConnView                  what url/test/storage_options hooks receive
    options, userinfo, hostinfo, database_path, query, generic
                              URL building (app.connectors.urls)
Explore
    ExploreHooks, MEDIAN_UNSUPPORTED
fast_write (a bulk_write hook)
    WriteJob, prepare_table, executemany, arrow_rows
fast_read (an arrow_reader hook)
    FastReadError             raise it with the database's own message
    ChunkReader               an HTTP body's chunks as a file for pyarrow.ipc

docs/PLUGINS.md describes each hook. Anything not listed here may change.
"""
from __future__ import annotations

from app.connectors import MEDIAN_UNSUPPORTED, ConnView, ExploreHooks
from app.connectors.bulk import WriteJob, arrow_rows, executemany, prepare_table
from app.connectors.urls import database_path, generic, hostinfo, options, query, userinfo
from app.engine.fast_read import ChunkReader, FastReadError

__all__ = ["ConnView", "ExploreHooks", "MEDIAN_UNSUPPORTED", "options", "userinfo", "hostinfo", "database_path",
           "query", "generic", "WriteJob", "prepare_table", "executemany", "arrow_rows", "ChunkReader",
           "FastReadError"]
