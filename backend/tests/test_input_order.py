"""Which connected node is df, df2, df3: the order they were connected in, and
the same before saving, after saving, and after moving the flow elsewhere."""
import asyncio

import pytest

from app.core import frame_cache
from app.core.config import settings
from app.engine import executor
from app.engine.executor import parents_of
from app.services import portability as pt
from app.services import project_service as ps


def edge(source, target="j", order=None, id=None):
    # React Flow's own ids: they start with the source, so sorting by id is sorting by source
    e = {"id": id or f"xy-edge__{source}-{target}", "source": source, "target": target}
    return e if order is None else {**e, "data": {"order": order}}


def test_inputs_are_in_the_order_they_were_connected():
    assert parents_of("j", [edge("b", order=1), edge("a", order=2)]) == ["b", "a"]


def test_saving_does_not_change_the_order():
    f = {"nodes": [{"id": x} for x in "abcj"], "edges": [edge("c", order=1), edge("a", order=2), edge("b", order=3)]}
    assert parents_of("j", f["edges"]) == parents_of("j", ps.canonical_flow(f)["edges"]) == ["c", "a", "b"]


def test_flows_from_before_keep_the_order_they_had_when_saved():
    old = [edge("b"), edge("a"), edge("c", id="a-first")]
    was = [e["source"] for e in ps.canonical_flow({"nodes": [], "edges": old})["edges"]]
    assert parents_of("j", old) == was == ["c", "a", "b"]


def test_a_new_connection_to_an_old_node_comes_last():
    assert parents_of("j", [edge("a", order=1), edge("m"), edge("z")]) == ["m", "z", "a"]


@pytest.mark.parametrize("data", [None, {}, {"order": None}, {"order": "x"}, {"order": True}])
def test_an_odd_order_counts_as_none(data):
    assert parents_of("j", [{**edge("b"), "data": data}, edge("a", order=1)]) == ["b", "a"]


def test_exporting_and_importing_keeps_the_order(tmp_path, monkeypatch):
    """Import gives every connection a new random id: without a stored order,
    df and df2 could swap."""
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path))
    p = ps.create_project("P")
    names = "abcdefj"
    flow = {**p["flows"][0], "nodes": [{"id": x, "type": "processor", "data": {"label": f"node {x}", "code": ""}} for x in names],
            "edges": [edge(x) for x in "abcdef"]}
    saved = ps.save_project(p["id"], {"flows": [flow]})
    for _ in range(3):
        new = pt.import_flows(pt.export_flows(saved, None, include_custom=False, sfs_version="2.6.0"))["flows"][0]
        label = {n["id"]: n["data"]["label"] for n in new["nodes"]}
        j = next(i for i, x in label.items() if x == "node j")
        assert [label[i] for i in parents_of(j, new["edges"])] == [f"node {x}" for x in "abcdef"]


@pytest.mark.parametrize("engine,code", [
    ("pandas", "df = pd.DataFrame({'who': [df.who[0] + df2.who[0]]})"),
    ("duckdb", "SELECT df.who || df2.who AS who FROM df, df2"),
])
def test_a_join_gives_the_same_result_before_and_after_saving(tmp_path, monkeypatch, engine, code):
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path))

    async def quiet(*_):
        pass
    monkeypatch.setattr(executor.ws_manager, "broadcast", quiet)
    src = [{"id": x, "type": "processor", "data": {"label": x, "code": f"df = pd.DataFrame({{'who': ['{x}']}})"}} for x in "ab"]
    f = {"id": "f", "nodes": [*src, {"id": "j", "type": "processor", "data": {"label": "j", "engine": engine, "code": code}}],
         "edges": [edge("b", order=1), edge("a", order=2)]}
    for version in (f, ps.canonical_flow(f)):
        asyncio.run(executor.execute_flow("p", version, {}, {}))
        assert frame_cache.load_frame("p", "j")["who"].tolist() == ["ba"]
