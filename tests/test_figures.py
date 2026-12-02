"""Figure and image results: specs over declared tables, and drawn pictures."""

import base64
import os

import numpy as np
import pytest
from pydantic import BaseModel

from machinable import Figure, Index, Interface, get
from machinable import results as R
from tests.test_results import _on, bucket  # noqa: F401

PNG = R.PNG_SIGNATURE + b"\x00\x00\x00\rIHDR" + b"\x00" * 17
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"/>'


def curve(source: str = "loss") -> dict:
    return {
        "data": {"name": source},
        "mark": "line",
        "encoding": {
            "x": {"field": "step", "type": "quantitative"},
            "y": {"field": "loss", "type": "quantitative"},
        },
    }


class Train(Interface):
    def __call__(self):
        steps = np.arange(4)
        self.save_result("loss", {"step": steps, "loss": 1.0 / (steps + 1)})
        self.save_result("curve", curve(), kind="figure")
        self.save_result("drawn", SVG.encode())


class Retrain(Train):
    pass


class Compare(Interface):
    def __call__(self):
        (run,) = self.uses
        spec = {
            "layer": [
                {**curve("run"), "mark": "point"},
                {"data": None, "mark": "line"},
            ]
        }
        self.save_result("compared", spec, kind="figure", data={"run": (run, "loss")})


def test_a_figure_reads_its_own_tables_and_used_ones(tmp_storage):
    run = get(Train).launch()
    manifest = run.results_manifest()
    assert manifest["results"]["curve"]["data"] == {"loss": {"result": "loss"}}
    assert run.result("curve") == curve()
    assert run.result("drawn") == SVG.encode()
    assert manifest["results"]["drawn"]["format"] == "svg"
    assert manifest["results"]["drawn"]["file"].endswith(".svg")

    compare = get(Compare, uses=[run]).launch()
    entry = compare.results_manifest()["results"]["compared"]
    assert entry["kind"] == "figure"
    assert entry["data"] == {"run": {"record": run.uuid, "result": "loss"}}


def test_a_figure_is_data_that_names_its_tables(tmp_storage):
    run = get(Train).launch()
    other = get(Train, {}, uses=[]).materialize()

    def refused(spec, match, **kwargs):
        with pytest.raises(R.ResultError, match=match):
            run.save_result("bad", spec, kind="figure", **kwargs)

    refused({"data": {"url": "https://example.org/x.csv"}, "mark": "line"}, "name")
    refused({"data": {"values": [{"a": 1}]}, "mark": "line"}, "name")
    refused({"data": {"sequence": {"start": 0, "stop": 3}}}, "name")
    refused({**curve(), "datasets": {"x": []}}, "datasets")
    refused({**curve(), "encoding": {"href": {"field": "x"}}}, "href")
    refused({"mark": "line"}, "names no data")
    refused(["not", "a", "spec"], "JSON object")
    refused(curve("nope"), "not a table")
    refused(curve("curve"), "not a table")  # a figure, not a table
    refused(curve(), "not used", data={"nope": "loss"})
    refused(curve("x"), "does not use", data={"x": (other, "loss")})
    with pytest.raises(R.ResultError, match="Only a figure"):
        run.save_result("bad", {"a": 1}, data={"x": "loss"})
    # free-form metadata is never read
    run.save_result("ok", {**curve(), "usermeta": {"url": "x"}}, kind="figure")
    assert "bad" not in run.results_manifest()["results"]


def test_an_image_is_png_or_svg(tmp_storage):
    run = get(Train).materialize()
    run.save_result("png", PNG)
    run.save_result("svg", '<?xml version="1.0"?>\n' + SVG, kind="image")
    found = run.results_manifest()["results"]
    assert (found["png"]["format"], found["svg"]["format"]) == ("png", "svg")
    assert run.result("png") == PNG
    with pytest.raises(R.ResultError, match="neither"):
        run.save_result("bad", b"GIF89a")
    with pytest.raises(R.ResultError, match="replaced, not appended"):
        run.save_result("png", PNG, append=True)
    run.save_result("loss", {"step": np.arange(2), "loss": np.ones(2)})
    run.save_result("curve", curve(), kind="figure")
    with pytest.raises(R.ResultError, match="replaced, not appended"):
        run.save_result("curve", curve(), kind="figure", append=True)


def test_figures_and_images_come_with_the_catalog(bucket):  # noqa: F811
    uuid = _on(bucket, "a", lambda: get(Train).launch().uuid)

    stack, storage = bucket["machine"]("b")
    with stack:
        storage.sync()
        assert any("/results/curve." in r for r in storage.reads)
        assert any("/results/drawn." in r for r in storage.reads)
        assert not any(".zarr/" in r for r in storage.reads)
        found = Interface.find_by_id(uuid)
        storage.reads.clear()
        assert found.result("curve") == curve()
        assert found.result("drawn") == SVG.encode()
        assert storage.reads == []
        assert Index.get().get_by_id(uuid).bytes_missing


def test_the_server_serves_figures_and_images(tmp_storage):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from machinable import Project
    from machinable.api.app import create_app
    from machinable.server import Server

    run = get(Train).launch()
    app = create_app(
        project_dir=Project.get().path(),
        ambient_connections=Server._ambient_connections(),
    )
    with TestClient(app) as client:
        base = f"/v1/executions/{run.uuid}/results"
        figure = client.get(f"{base}/curve").json()
        assert figure["kind"] == "figure" and figure["value"] == curve()
        assert figure["data"] == {"loss": {"result": "loss"}}
        image = client.get(f"{base}/drawn").json()
        assert image["format"] == "svg"
        assert base64.b64decode(image["data"]) == SVG.encode()
    assert os.path.isdir(run.local_directory())


# -- the Figure kind ---------------------------------------------------------------


class Lines(Figure):
    class Config(BaseModel):
        result: str = "loss"
        output: str = "spec"

    def render(self, runs):
        if self.config.output == "svg":
            return SVG
        return {
            "layer": [
                {
                    **curve(),
                    "data": self.source(run, self.config.result),
                    "encoding": {"color": {"datum": run.uuid}},
                }
                for run in runs
            ]
        }


class Joined(Figure):
    """Data no one table holds: the figure saves a table, then draws it."""

    def render(self, runs):
        tables = [run.result("loss") for run in runs]
        arms = [np.full(len(t["step"]), i) for i, t in enumerate(tables)]
        self.save_result(
            "joined",
            {
                "step": np.concatenate([t["step"] for t in tables]),
                "loss": np.concatenate([t["loss"] for t in tables]),
                "arm": np.concatenate(arms),
            },
        )
        return {**curve(), "data": self.source(self, "joined")}


def test_a_figure_is_a_record_over_the_records_it_draws(tmp_storage):
    runs = [get(Train).launch()]
    figure = get(Lines).of(*runs).launch()
    name = f"{runs[0].uuid}.loss"

    assert figure.kind == "Figure" and isinstance(figure, Figure)
    assert figure.predicate["operands"] == [runs[0].uuid]
    assert [u.uuid for u in figure.uses] == [runs[0].uuid]
    entry = figure.results_manifest()["results"]["figure"]
    assert entry["data"] == {name: {"record": runs[0].uuid, "result": "loss"}}
    assert figure.figure()["layer"][0]["data"] == {"name": name}

    # the same chart over the same records is the same record; found again,
    # it knows what it draws
    assert get(Lines).of(*runs).launch().uuid == figure.uuid
    found = Interface.find_by_id(figure.uuid)
    assert [o.uuid for o in found.operands] == [runs[0].uuid]
    assert found.predicate == figure.predicate
    # another encoding is another figure, and an image is saved as one
    drawn = get(Lines, {"output": "svg"}).of(*runs).launch()
    assert drawn.uuid != figure.uuid
    assert drawn.figure() == SVG.encode()


def test_a_figure_may_draw_a_table_it_saves_itself(tmp_storage):
    run = get(Train).launch()
    figure = get(Joined).of(run, run).launch()
    found = figure.results_manifest()["results"]
    assert found["figure"]["data"] == {"joined": {"result": "joined"}}
    assert len(figure.result("joined")["arm"]) == 8


def test_a_figure_names_what_it_needs(tmp_storage):
    run = get(Train).launch()
    with pytest.raises(ValueError, match="materialize"):
        get(Lines).of(Train())
    figure = get(Lines).of(run).materialize()
    with pytest.raises(RuntimeError, match="before"):
        figure.of(run)

    class Unwritten(Figure):
        pass

    with pytest.raises(NotImplementedError, match="render"):
        get(Unwritten).of(run).materialize()()
    # a table of a record the figure is not of, or one the record lacks
    other = get(Retrain).launch()

    class Stray(Figure):
        def render(self, runs):
            return {**curve(), "data": self.source(other, "loss")}

    with pytest.raises(ValueError, match="bind it"):
        get(Stray).of(run).materialize()()
    with pytest.raises(ValueError, match="no 'missing'"):
        get(Lines, {"result": "missing"}).of(run).materialize()()
    assert get(Lines).figure() is None


def test_the_mcp_draws_a_figure(tmp_path):
    pytest.importorskip("fastmcp")
    import asyncio
    import shutil

    from fastmcp import Client

    from machinable.mcp.server import create_server

    project = tmp_path / "project"
    shutil.copytree(
        "tests/samples/project",
        project,
        ignore=shutil.ignore_patterns("storage", ".machinable.sqlite", "__pycache__"),
    )
    (project / "fig_runs.py").write_text(
        "import numpy as np\nfrom machinable import Interface\n\n\n"
        "class Run(Interface):\n"
        "    def __call__(self):\n"
        "        self.save_result('loss', {'step': np.arange(3), 'loss': np.ones(3)})\n"
    )
    (project / "fig_lines.py").write_text(
        "from machinable import Figure\n\n\n"
        "class Lines(Figure):\n"
        "    def render(self, runs):\n"
        "        return {'layer': [{'data': self.source(r, 'loss'), 'mark': 'line'} "
        "for r in runs]}\n"
    )
    server = create_server(str(project))

    async def main():
        async with Client(server) as c:
            run = (await c.call_tool("launch", {"target": "fig_runs"})).data
            ask = {"figure": "fig_lines", "operands": [run["uuid"]]}
            drawn = (await c.call_tool("figure", ask)).data
            again = (await c.call_tool("figure", ask)).data
            missing = (
                await c.call_tool("figure", {**ask, "operands": ["fig_lines"]})
            ).data
            wrong = (
                await c.call_tool(
                    "figure", {"figure": "fig_runs", "operands": [run["uuid"]]}
                )
            ).data
            return run, drawn, again, missing, wrong

    run, drawn, again, missing, wrong = asyncio.run(main())
    assert drawn["ok"] is True and drawn["cached"] is False
    assert drawn["kind"] == "figure"
    name = f"{run['uuid']}.loss"
    assert drawn["data"] == {name: {"record": run["uuid"], "result": "loss"}}
    assert again["cached"] is True and again["figure_uuid"] == drawn["figure_uuid"]
    assert missing["ok"] is False and "no such record" in missing["error"]
    assert wrong["ok"] is False and "not a Figure" in wrong["error"]
