"""A ``Figure`` is an ``Interface`` shaped like ``Inference``."""

from __future__ import annotations

from typing import Any

from machinable.interface import Interface

FIGURE_RESULT = "figure"


class Figure(Interface):
    """A chart as an interface."""

    kind = "Figure"
    default = None

    def __init__(
        self,
        version=None,
        uses=None,
        derived_from: Interface | None = None,
    ) -> None:
        super().__init__(version=version, uses=uses, derived_from=derived_from)
        self._sources: dict[str, tuple[Interface, str]] = {}

    def source(self, record: Interface, result: str) -> dict[str, str]:
        """A spec's data source reading ``record``'s table ``result`` by reference.

        Returns ``{"name": ...}`` to place in the spec, and records where the
        name points so the saved figure says it. ``record`` is an operand, or
        the figure itself for a table it saved first (``self.save_result``).
        """
        if record is self:
            name = result
        elif record.uuid is not None and record.uuid in {u.uuid for u in self.uses}:
            name = f"{record.uuid}.{result}"
        else:
            raise ValueError(
                f"A figure reads the records it is of: {record.module} is not one "
                "(bind it with of())"
            )
        self._sources[name] = (record, result)
        return {"name": name}

    def render(self, operands: list[Interface]) -> dict | bytes | str:
        """Draw the figure of ``operands`` (the records bound with :meth:`of`).

        Return a Vega-Lite spec whose data sources come from :meth:`source`
        (it reads the tables by reference), or the figure drawn already, PNG
        or SVG, from the tables themselves (``operand.result(name)``).
        """
        raise NotImplementedError(
            f"{type(self).__name__} must implement render(operands) -> spec or "
            "image: read each operand's table with self.source(operand, '<result>')"
        )

    def __call__(self) -> dict | bytes | str:
        """Render the operands and save the output."""
        from machinable import results

        self._sources = {}
        output = self.render(self.operands)
        if isinstance(output, dict):
            data: dict[str, Any] = {}
            for name in results.source_names(output):
                if name not in self._sources:
                    continue  # this figure's own table of that name, if it is one
                record, result = self._sources[name]
                if record is self:
                    data[name] = result
                    continue
                declared = (record.results_manifest() or {}).get("results") or {}
                if result not in declared:
                    raise ValueError(
                        f"{record.module} ({record.uuid}) has no '{result}'"
                    )
                data[name] = (record, result)
            self.save_result(FIGURE_RESULT, output, kind="figure", data=data)
        else:
            self.save_result(FIGURE_RESULT, output, kind="image")
        return output

    def figure(self) -> dict | bytes | None:
        """The saved output (a spec or an image), or ``None`` before it is drawn."""
        if not self.is_mounted():
            return None
        return self.result(FIGURE_RESULT)
