# The CLI

The `machinable` command mirrors the Python API: name a module, optionally a
[version](./versions.md) and config overrides, and call methods.

```bash
machinable get <module> [~version …] [key=value …] [--method …]
```

## Resolving and launching

```bash
machinable get optimize lr=0.5 --launch          # resolve + run __call__
machinable get optimize lr=0.5 --launch --loss   # then call .loss() and print it
machinable get train ~adam lr=3e-4 --launch       # versions and overrides
machinable get spike_sort ~~sessions --launch     # an axis: one token, many executions
```

- `key=value` sets a config override (dotted paths nest: `optimizer.lr=0.1`).
- `~version` applies a [version method](./versions.md) (`~adam`, `~large`).
- `~~axis` expands the interface over an
  [axis](./versions.md#axes-one-token-many-runs), so the command launches every run it
  denotes. `--launch` is incremental, so re-running only does the new work.
- `--<method>` calls a method on the resolved interface; a returned value is printed.
  `--launch` runs the interface. Arguments follow the same convention as
  [`~versions`](./versions.md): `--summary(top=3)` calls `summary(top=3)` (quote the
  token if your shell parses parentheses).
- `.<path>` is shorthand for `interface.<path>`: `machinable get .example` is
  `machinable get interface.example`.

## Chaining contexts

List several modules; all but the last are opened as contexts wrapping the final one,
the CLI equivalent of nested `with` blocks (e.g. an [execution](./execution.md) or a
[scope](/guide/identity#predicates-and-scopes)):

```bash
machinable get multiprocess processes=4 train ~sgd --launch
#               └── context ──────────┘ └── target ──┘
```

## Choosing where results live

By default results go to `./storage`. Point machinable at a specific storage location
by opening `machinable.storage` as a context:

```bash
PYTHONPATH=.:$PYTHONPATH machinable get machinable.storage directory=$STORAGE <interfaces…>
```

A handy alias for your `.bashrc`:

```bash
function ma { PYTHONPATH=.:$PYTHONPATH machinable get machinable.storage directory=$STORAGE "$@"; }
# then:  ma optimize lr=0.5 --launch
```

## Other commands

```bash
machinable modules          # list the project's discoverable interfaces
machinable completion bash  # print a Tab-completion script (also: zsh)
machinable version          # print the installed version
machinable fetch            # download declared remotes without importing them
machinable console URL      # attach the terminal console to a running API server
machinable sync --status ID # bring home how runs elsewhere are doing (one JSON line each)
machinable mcp --project .  # launch the research MCP server (see Agents & MCP)
machinable help get         # usage
```

`machinable modules` lists the interfaces `machinable get` can resolve, and `machinable completion` wires Tab completion for module names, `~versions` and `~~axes` ([Discovering modules](./discovery.md)). `machinable fetch` supports [inspecting remote code](./storage.md#remotes-shareable-interfaces) before it ever executes. `machinable console` is documented with the [API server](./server.md#the-console).

`machinable sync --status <id> [<id> ...]` follows runs dispatched to another machine through the transport they were dispatched with so their status markers, and a scheduler's answer about their jobs, arrive in one connection per machine, printing one JSON line (`id`, `record`, `state`) per run and ends. Without `--status` it brings each record home whole.

The `machinable mcp` server is documented in [Agents & MCP → Setup](/mcp/setup).
