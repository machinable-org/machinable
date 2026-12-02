"""A ``Figure`` drawn with Altair."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from machinable import Figure, Interface


class AltairFigure(Figure):
    class Config(BaseModel):
        result: str = "metrics"
        x: str = "step"
        y: str = "loss"
        mark: Literal["line", "point", "bar", "area"] = "line"
        title: str | None = None
        output: Literal["spec", "svg", "png"] = "spec"
        scale: float = 2.0
        max_rows: int = 100_000

    def chart(self, data: dict[str, Any]) -> Any:
        """The Altair chart over ``data``: legend label -> Altair data source."""
        import altair as alt

        layers = [
            getattr(alt.Chart(source), f"mark_{self.config.mark}")().encode(
                x=alt.X(self.config.x, type="quantitative"),
                y=alt.Y(self.config.y, type="quantitative"),
                color=alt.datum(label),
            )
            for label, source in data.items()
        ]
        chart = alt.layer(*layers)
        if self.config.title:
            chart = chart.properties(title=self.config.title)
        return chart

    def label(self, run: Interface) -> str:
        """A run's legend label: its module and nickname (or uuid)."""
        return f"{run.module} ({getattr(run, 'nickname', None) or run.uuid})"

    def render(self, operands: list[Interface]) -> dict | bytes | str:
        import altair as alt

        result = self.config.result
        if self.config.output == "spec":
            data = {
                self.label(run): alt.NamedData(**self.source(run, result))
                for run in operands
            }
            spec = self.chart(data).to_dict()
            # the spec reads the tables where they are; it carries no data
            spec.pop("datasets", None)
            return spec
        import pandas as pd
        import vl_convert as vlc

        frames = {}
        for run in operands:
            table = run.result(result)
            if table is None:
                raise ValueError(f"{run.module} ({run.uuid}) has no '{result}'")
            frames[self.label(run)] = pd.DataFrame(
                {k: list(v) for k, v in table.items()}
            ).head(self.config.max_rows)
        with alt.data_transformers.disable_max_rows():
            spec = self.chart(frames).to_dict()
        if self.config.output == "svg":
            return vlc.vegalite_to_svg(spec)
        return vlc.vegalite_to_png(spec, scale=self.config.scale)
