"""Figure and image results: specs over declared tables, and drawn pictures."""

import base64
import os

import numpy as np
import pytest

from machinable import Index, Interface, get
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
