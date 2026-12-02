A `Figure` drawn with [Altair](https://altair-viz.github.io). It saves a Vega-Lite spec that reads its operands by reference, so a figure over a running interface stays current and nothing is copied.

## Usage

Used as it is, it draws `y` over `x` from each operand's `result` table, one color per run:

```python
from machinable import get

runs = [get("train", {"lr": lr}).launch() for lr in (1e-3, 1e-2)]
curves = get("altair_figure", {"result": "metrics", "x": "step", "y": "loss"}).of(*runs)
curves.launch().figure()  # the spec, its data named <run uuid>.metrics
```

The same chart over the same runs is the same record, so asking again returns it drawn already.

For another chart, subclass it and build the chart from `data`, one Altair source per run by legend label (`alt.NamedData` for a spec, a DataFrame for an image):

```python
import altair as alt

class Bars(AltairFigure):
    def chart(self, data):
        return alt.layer(*(
            alt.Chart(d).mark_bar().encode(x="arm:N", y="mean(score):Q")
            for d in data.values()
        ))
```

A chart's own data transformations are Vega-Lite's, so the spec stays data: no inline values and no URLs. Data that is not held by any operand goes in a table the figure saves itself (`self.save_result`, `self.source(self, "<table>")`).
