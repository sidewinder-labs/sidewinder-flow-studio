"""fast_write to a real MySQL with LOAD DATA LOCAL INFILE. Runs only when
SFS_TEST_MYSQL_URL points at a server with local_infile on, e.g.

    docker run -d --rm --name sfs-test-mysql -p 127.0.0.1:33061:3306 \\
      -e MYSQL_ROOT_PASSWORD=sfs-test -e MYSQL_DATABASE=sfs mysql:8.4 --local-infile=1
    SFS_TEST_MYSQL_URL=mysql+pymysql://root:sfs-test@127.0.0.1:33061/sfs pytest tests/test_mysql_load_data.py
"""
import datetime as dt
import os

import pandas as pd
import pytest
import sqlalchemy as sa

from app.engine import executor

URL = os.environ.get("SFS_TEST_MYSQL_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set SFS_TEST_MYSQL_URL to a MySQL with local_infile on")

AWKWARD = pd.DataFrame({
    "id": [1, 2, 3, 4],
    "txt": [None, "NULL", 'a "quoted", comma', "line1\nline2 · ünïcødé"],
    "amount": [1.5, None, -0.25, 1e10],
    "flag": [True, False, None, True],
    "day": [dt.date(2026, 1, 1), None, dt.date(2026, 12, 31), dt.date(2000, 2, 29)],
    "ts": pd.to_datetime(["2026-01-01 10:00:00.123456", None, "2026-06-30 23:59:59", "1999-12-31 00:00:00"], format="ISO8601"),
})


def _ctx(url):
    return executor.build_exec_context({"my": url}, {}, {}, {}, {"my": "mysql"})


def _read(url, table):
    eng = sa.create_engine(url)
    try:
        return pd.read_sql(f"SELECT * FROM {table} ORDER BY id", eng)
    finally:
        eng.dispose()


@pytest.mark.parametrize("local_infile", [True, False])
def test_load_data_and_inserts_store_the_same_values(local_infile, caplog):
    url = URL + ("?local_infile=1" if local_infile else "")
    table = f"sfs_load_{int(local_infile)}"
    eng = sa.create_engine(URL)
    with eng.begin() as c:
        c.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        c.exec_driver_sql(f"CREATE TABLE {table} (id INT, txt TEXT, amount DOUBLE, flag BOOL, day DATE, ts DATETIME(6))")
    eng.dispose()
    caplog.set_level("INFO", logger="sfs.fast_write")
    assert _ctx(url)["fast_write"](AWKWARD, "my", table) == 4
    assert ("rows (LOAD DATA)" in caplog.text) == local_infile
    got = _read(URL, table)
    assert pd.isna(got["txt"].iloc[0]) and got["txt"].tolist()[1:] == AWKWARD["txt"].tolist()[1:]
    assert pd.isna(got["amount"].iloc[1]) and got["amount"].iloc[3] == 1e10
    assert got["flag"].tolist()[:2] == [1, 0] and pd.isna(got["flag"].iloc[2])
    assert got["day"].tolist() == AWKWARD["day"].tolist()
    assert got["ts"].iloc[0] == pd.Timestamp("2026-01-01 10:00:00.123456") and pd.isna(got["ts"].iloc[1])
    # replace empties first, still one load
    assert _ctx(url)["fast_write"](AWKWARD.iloc[:2], "my", table, mode="replace") == 2
    assert len(_read(URL, table)) == 2


def test_a_failed_load_leaves_the_table_as_it_was():
    url = URL + "?local_infile=1"
    table = "sfs_load_atomic"
    eng = sa.create_engine(URL)
    with eng.begin() as c:
        c.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        c.exec_driver_sql(f"CREATE TABLE {table} (id INT NOT NULL PRIMARY KEY, v TEXT) ENGINE=InnoDB")
        c.exec_driver_sql(f"INSERT INTO {table} VALUES (0, 'kept')")
    eng.dispose()
    with pytest.raises(RuntimeError, match="loaded 0 of 1 rows.*Duplicate entry"):
        # Two batches; the second repeats a key. LOCAL would skip it with a warning.
        _ctx(url)["fast_write"](pd.DataFrame({"id": [1, 2, 2], "v": ["a", "b", "c"]}), "my", table, chunk_rows=2)
    assert _read(URL, table)["v"].tolist() == ["kept"]
