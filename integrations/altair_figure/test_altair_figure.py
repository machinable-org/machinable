import os

import numpy as np
import pytest
from pydantic import BaseModel

from machinable import Index, Interface, Project, Storage, get

alt = pytest.importorskip("altair")


class Train(Interface):
    class Config(BaseModel):
        rate: float = 0.1

    def __call__(self):
        steps = np.arange(5)
        self.save_result(
            "metrics", {"step": steps, "loss": self.config.rate / (steps + 1)}
        )


@pytest.fixture()
def project(tmp_path):
    with (
        Storage(str(tmp_path)),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(os.path.dirname(__file__)),
    ):
        yield


def test_a_spec_reads_the_runs_tables_by_reference(project):
    a = get(Train, {"rate": 0.1}).launch()
    b = get(Train, {"rate": 0.2}).launch()
    figure = get("altair_figure", {"title": "loss"}).of(a, b).launch()

    spec = figure.figure()
    assert "datasets" not in spec
    assert [layer["data"] for layer in spec["layer"]] == [
        {"name": f"{a.uuid}.metrics"},
        {"name": f"{b.uuid}.metrics"},
    ]
    entry = figure.results_manifest()["results"]["figure"]
    assert entry["data"] == {
        f"{a.uuid}.metrics": {"record": a.uuid, "result": "metrics"},
        f"{b.uuid}.metrics": {"record": b.uuid, "result": "metrics"},
    }
    # the same chart over the same runs is the same record
    assert get("altair_figure", {"title": "loss"}).of(a, b).launch().uuid == (
        figure.uuid
    )


def test_an_image_is_drawn_with_vl_convert(project):
    pytest.importorskip("vl_convert")
    a = get(Train).launch()
    figure = get("altair_figure", {"output": "svg"}).of(a).launch()
    assert figure.figure().startswith(b"<svg")
    assert figure.results_manifest()["results"]["figure"]["format"] == "svg"
