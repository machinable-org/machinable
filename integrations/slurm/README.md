Requires the Slurm command-line tools (`sbatch`, `squeue`, `scancel`, and `sacct` where the cluster keeps accounting) on the host, or on the far side of a [transport](../ssh/README.md).

## Usage

```python
from machinable import get

with get("slurm", {"ranks": 8, "preamble": "mpirun"}):
    ...  # your component
```

Before submitting, the execution lists the jobs and asks `Proceed? [Y/n]`. Set `confirm` to `False` to submit without asking. Without a terminal to answer on (a server, an agent, a script whose standard input is not a terminal) it does not ask and submits.

## A sweep is one array job

Runs dispatched together whose resources are the same are submitted as one array job (`--array=0-N`), each task running one of them; `array_limit` caps how many run at once (`--array=0-N%limit`). Set `array` to `False` for one job per run. Runs that wait for another run of the same dispatch (`uses`), and runs staged to node-local scratch (`node_local`), are submitted on their own.

Each task writes its run's stream to the run's `job.out`; Slurm's own lines about a task (a kill at its time limit, say) land in `array-<task>.out` in the first run's directory, which `slurm.json`'s `output` names.

## Following what was submitted

The run-record keeps `slurm.json` and `dispatcher.json`, which names this execution and the transport it went through, so a later process can follow or stop the run:

```bash
machinable sync --status <id> [<id> ...]
```

`machinable sync --status` (or `Transport.sync_status(runs)` in Python) brings home the status markers of many runs on one machine in one connection, and in the same round trip asks Slurm about their jobs: one `squeue` for all of them, `sacct` for those that left the queue. It prints one JSON line per run (`id`, `record`, `state`) and ends by itself; nothing stays running on the login node and nothing but a POSIX shell and Slurm's commands runs there.

What the queue says is written into the working copies:

- A job **in the queue** updates `slurm.json`:

  | Field | |
  |---|---|
  | `state` | Slurm's state (`PENDING`, `RUNNING`, ...) |
  | `reason` | why it waits, when that is not only its turn (`Priority`, `None` are left out): `Resources`, `Dependency`, `BeginTime`, `QOSMaxJobsPerUserLimit`, ... |
  | `expected_start` | when Slurm expects to start a waiting job (ISO 8601), or `null` |
  | `checked_at` | when the queue was asked |

- A job that **left the queue** is asked once with `sacct` and written as how it ended, unless the run's own markers already say: `finished_at` for `COMPLETED`; otherwise `failed_at` and `failure.json` with reason `timeout` (`TIMEOUT`, `DEADLINE`), `out_of_memory` (`OUT_OF_MEMORY`, or a job whose output says Slurm killed it for exceeding its memory where it enforces memory without cgroups), `preempted` (`PREEMPTED`, or `REQUEUED` by someone else), `cancelled` (`CANCELLED`) or `error` (anything else, and a job Slurm removed because what it waited for failed). `slurm.json` gets `ended` (`state`, `exit_code`, `at`) and the job is not asked about again. A job that died while it waited therefore no longer reads as pending. Where the cluster keeps no accounting, `scontrol show job` answers for as long as Slurm remembers the job (`MinJobAge`); a job gone from both that never started reads as failed (`error`).

- Without a working `squeue` (the controller unreachable, say) nothing is concluded.

`slurm.json` also holds what was submitted: `job_id`, `array_task_id` (for an array task, whose job Slurm knows as `<job_id>_<array_task_id>`), `dependency`, `environment_job_id`, `cmd` (the `#SBATCH` lines), `script`, `output` and `submitted_at`; and `cancelled_at` after a cancel.

## Cancelling

`Execution.cancel()` on a Slurm run calls `scancel` for its job, then writes the `cancelled` marker as for any run. A job that is still waiting never reads a marker, so the run is written as failed with reason `cancelled` right away.

## Requeue at a time limit or a preemption

With `requeue` on, the job is submitted with `--requeue` and `--signal=B:USR1@<requeue_signal>`: `requeue_signal` seconds before its time limit (Slurm may signal up to a minute earlier) the batch script writes the attempt's end (`failed_at`, reason `timeout`, then `dispatched_at`) and calls `scontrol requeue`, at most `max_requeues` times (`SLURM_RESTART_COUNT`); after that the job runs out its time. A job preempted under `PreemptMode=REQUEUE` is requeued by Slurm itself; the next status sync finds it waiting again and writes its attempt's end (`preempted`, from `sacct`) and `dispatched_at`.

Either way the attempt's end is followed by `dispatched_at` again, so while the job waits to start again the run reads as pending (not failed, not died; `failure.json` keeps the attempt's reason), and the job starts again on the same run-record, which continues with `resumed_at`; a payload that checkpoints with `save_file(name, state, atomic=True)` and starts from `load_file(name, default)` continues from where it was cut off (see "Recipe: checkpoint and resume" in the guide's advanced execution). The marker is written by the job's interpreter on the compute node. Requeue is off by default since a payload that does not checkpoint would start over each time.

## The environment from the lock

With `uv_sync` on, a dispatch first submits a short job (`environment_resources`, by default `--time=0:20:00`, on the runs' partition and account) that runs `uv sync --frozen` in the project directory on the cluster, and the runs wait for it (`--dependency=afterok:<id>`, `--kill-on-invalid-dep=yes`; a failed build fails them with reason `error`). The runs then use the project's `.venv/bin/python` unless `python` is set. Nothing is built on the login node. The `preamble` goes into the environment job as well (module loads, `UV_CACHE_DIR`, ...), and without `uv_sync` it remains the way to provide an environment.
