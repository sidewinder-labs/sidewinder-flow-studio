"""A sample reports.duckdb, laid out as report_store.publish_report writes it."""
import sys
import time
from pathlib import Path

import duckdb
import pytest

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

# What Report nodes typically publish, the AI assistant's usual output included.
REPORTS = {
    "sales_ok": """
c1, c2 = st.columns(2)
c1.metric("Rows", len(df))
c2.metric("Total", f"{df['amount'].sum():,.0f}")
st.bar_chart(df.groupby('region')['amount'].sum())
st.dataframe(df)
""",
    "plain_table": "",
    "deprecated_width": "st.dataframe(df, use_container_width=True)",
    "removed_param": "import numpy as np\nst.image(np.zeros((4, 4, 3), dtype='uint8'), use_column_width=True)",
    "removed_function": "st.experimental_rerun()",
    "broken_code": "st.write(df['no_such_column'])",
}


@pytest.fixture()
def reports_db(tmp_path, monkeypatch):
    path = tmp_path / "reports.duckdb"
    con = duckdb.connect(str(path))
    con.execute("""CREATE TABLE _reports (name VARCHAR PRIMARY KEY, kind VARCHAR, code VARCHAR,
                   row_count BIGINT, updated_at DOUBLE)""")
    for name, code in REPORTS.items():
        con.execute(f"""CREATE TABLE "{name}" AS SELECT * FROM (VALUES ('EU', 10.0), ('US', 32.5), ('EU', 7.5))
                        t(region, amount)""")
        con.execute("INSERT INTO _reports VALUES (?, 'dashboard', ?, 3, ?)", [name, code, time.time()])
    con.execute("""CREATE TABLE "old_explore" AS SELECT 1 AS x""")
    con.execute("INSERT INTO _reports VALUES ('old_explore', 'explore', '', 1, ?)", [time.time()])
    con.close()
    import render
    monkeypatch.setenv("REPORTS_DB", str(path))
    monkeypatch.setattr(render, "DB_PATH", str(path))
    render.load_table.clear()
    return path
