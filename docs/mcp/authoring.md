# Authoring for agents

The MCP exposes machinable as curated, task-shaped tools (not one per endpoint),
readable resources (the spec the agent writes against), and prompts (canned workflows).
The leverage is in the resources, since a handful of good, current-API examples makes
first-try code correct.

## Tools

**Authoring**

| Tool | Purpose |
| --- | --- |
| `list_modules` | the project's interface modules (module, kind, doc, is-widget) |
| `get_module(module)` | resolved schema: config fields + the `~version` vocabulary (signatures + docs) |
| `resolve_config(target, version)` | dry-run a compact version → resolved config + CLI, no materialize |
| `read_source` / `write_source` / `move_source` / `delete_source` | edit project files; `write_source` re-imports and returns any import/syntax error |
| `search_interfaces(module, filters)` | find runs by config |
| `create_interface` / `launch` / `run_status` | materialize / run / poll |
| `call(interface, method, …)` | invoke any method (the generic compute hook) |
| `provenance(uuid, depth, rels)` | the node-link provenance graph: recipe (config/context/derivation) plus history (executions and the code manifest each used) |

**Inference**

| Tool | Purpose |
| --- | --- |
| `outperforms` / `differs` / `beats_baseline` / `ranks` / `converges_faster` | the scientific vocabulary → a verdict |
| `infer(inference, operands, options)` | run any catalog inference by name |
| `figure(figure, operands, options)` | draw a `Figure` module over records (cached per chart × encoding × records): its Vega-Lite spec, tables by reference |
| `quantity(operand, name)` | probe an accessor: its value(s), or the contract naming what to write |

**Widget**: `read_widget_result`, `list_widgets`.

**A project's own.** A project's `Project` decides which tools its MCP serves. `on_resolve_mcp_tools(tools)` receives machinable's tools by name and returns the tools to serve. It can add tools, replace some (an override may call the original from `tools`) or leave some out; the default returns `tools` unchanged. Each tool is served under its key, with its docstring and signature, and also over [REST](/guide/server#the-mcp-over-rest). It runs in the project, as machinable's tools do. An override should keep the arguments of the tool it replaces, so that clients written against machinable's tools still work.

```python
# interface/project.py
from machinable import Interface, Project


class Lab(Project):
    def on_resolve_mcp_tools(self, tools):
        launch = tools["launch"]

        def investigation(uuid: str) -> dict:
            return Interface.find_by_id(uuid).view()

        def launch_for(
            target: str,
            version: list | None = None,
            uses: list[str] | None = None,
            question: str = "",
        ) -> dict:
            found = launch(target, version, uses)
            ...
            return found

        served = {**tools, "investigation": investigation, "launch": launch_for}
        del served["write_source"]  # this lab's agents do not edit code
        return served
```

## Resources

- **`guide://authoring`**: the one page that makes generated code correct. Config is
  always a pydantic `BaseModel`; encode axes as `version_*` methods (`~versions`); expose
  one run's measurement as a `<quantity>()`; the identity affordances
  (`Field(identifying=False)`, `predicate_from_manifest`).
- **`inferences://catalog`**: the available inferences, each with the atomic shape it
  requires (`scalar`/`series`) and the test it runs.
- **`examples://{name}`**: small, runnable, idiomatic templates: `interface`, `config`,
  `execution`, `aggregate`, `inference`, `widget`, and the end-to-end `investigate`.
- **`module://{module}`**: *this* project's resolved schema. **`widget-sdk://docs`**:
  the widget contract.

## Prompts

| Prompt | Emits |
| --- | --- |
| `investigate(hypothesis)` | the full [research loop](./workflow.md) |
| `scaffold-aggregate(name, axis)` | an aggregate skeleton (grid `launch()` + a quantity stub) |
| `add-inference(name, requires)` | a new `Inference` subclass skeleton |
| `scaffold-widget(name, description)` | a `Widget` + `render` skeleton |
| `new-interface(name)` | a generic interface scaffold |

## Teaching, in the order an agent hits it

1. `guide://authoring`: the mental model, with each contract as a short example.
2. `examples://investigate`: one coherent end-to-end project.
3. Single-concept `examples://{…}` for the contract being written.
4. The project's own `get_module`/`source`, since it is its own teaching material.
5. Runtime contracts (the `NotImplementedError`, import errors on `write_source`,
   schema reflection) correct the agent in context.

The examples and `guide://authoring` live in `src/machinable/mcp/teaching/`.
