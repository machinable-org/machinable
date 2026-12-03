import os
import posixpath
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

import arrow
import yaml
from pydantic import BaseModel, ConfigDict

from machinable import Execution, Index, Project, Transport
from machinable.errors import ExecutionFailed
from machinable.execution import failure_is_current
from machinable.utils import chmodx, run_and_stream


@dataclass
class _Planned:
    """A run prepared for submission."""

    executable: object
    run_record: Execution
    source_code: str
    project_subdir: str
    resources: dict
    # ids of runs in this dispatch it waits for, and job ids already queued
    after: list = field(default_factory=list)
    queued: list = field(default_factory=list)
    script: str = ""
    sbatch_arguments: list = field(default_factory=list)
    output: str | None = None


class Slurm(Execution):
    handoff = True

    class Config(BaseModel):
        model_config = ConfigDict(extra="forbid")

        preamble: str | None = ""
        mpi: str | None = "mpirun"
        mpi_args: str = ""
        wrap: list[str] = []
        python: str | None = None
        throttle: float = 0.5
        confirm: bool = True
        copy_project_source: bool = False
        resume_failed: bool | Literal["new", "skip"] = False
        dry: bool = False

        default_resources: dict[str, str] = {
            "-p": "development",
            "-t": "1:00:00",
        }
        rsync_excludes: list[str] = [".git"]
        rsync_filter: str | None = "dir-merge,- .gitignore"
        exclude_index_directory: bool = False

        node_local: bool = False
        local_dir: str | None = None
        venv_tar: str | None = None

        periodic_sync: bool = False
        periodic_sync_interval: int = 30

        array: bool = True
        """Submit runs with the same resources as one array job."""
        array_limit: int | None = None
        """At most this many tasks of an array run at once (``--array=…%N``)."""

        requeue: bool = False
        """Requeue a job at its time limit (and on preemption) to continue the run."""
        requeue_signal: int = 120
        """Seconds before the time limit at which the job requeues itself."""
        max_requeues: int = 3
        """Requeues at the time limit before a job is let run out."""

        uv_sync: bool = False
        """Build the project's environment from its ``uv.lock`` in a short job."""
        uv: str = "uv"
        """The ``uv`` executable on the cluster."""
        environment_resources: dict[str, str] = {"--time": "0:20:00"}
        """Resources of the environment job."""

    def _path(self, local: str) -> str:
        return Transport.get().path(local)

    def _run(self, cmd, **kwargs):
        return Transport.get().run(cmd, **kwargs)

    def __call__(self):
        queue = self._queue()
        planned: list[_Planned] = []
        for executable in self.pending_executables:
            if self._skip_if_launched(executable, queue):
                continue

            executable, skip = self._handle_resume_failed(executable)
            if skip:
                continue

            run_record = Execution()
            run_record.prepare_dispatch(executable, dispatcher=self)

            source_code, project_subdir = self._prepare_source_code(
                executable, run_record
            )
            resources = dict(self.computed_resources(executable) or {})
            planned.append(
                _Planned(executable, run_record, source_code, project_subdir, resources)
            )
        if not planned:
            return

        in_batch = {p.executable.id for p in planned}
        for p in planned:
            if "--dependency" in p.resources:
                continue  # the user's own
            for dependency in p.executable.uses or []:
                if dependency.id in in_batch:
                    p.after.append(dependency.id)
                elif (ref := _queued_ref(dependency, queue)) is not None:
                    p.queued.append(ref)

        submissions = self._group(planned)
        for group in submissions:
            if len(group) > 1:
                self._build_array_script(group)
            else:
                p = group[0]
                p.script, p.sbatch_arguments = self._build_script(
                    p.executable,
                    p.run_record,
                    p.source_code,
                    p.project_subdir,
                    p.resources,
                )
                p.output = p.resources.get("--output")
            for p in group:
                chmodx(p.run_record.save_file("slurm.sh", p.script))
                p.run_record.save_file("slurm.json", self._submission(p))

        environment = None
        if self.config.uv_sync:
            environment = self._environment_script(planned[0])

        if self.config.dry:
            for group in submissions:
                print("Dry run ... ", ", ".join(str(p.executable) for p in group))
            return

        # every record directory in one transfer, then the submissions;
        # slurm.json is this side's (the job id, the queue's state) and a later
        # pull must find no older copy there to bring back over it
        Transport.get().push_many(
            [p.executable.local_directory() for p in planned], exclude=["slurm.json"]
        )

        environment_job = None
        if environment is not None:
            environment_job = self._sbatch(environment, [])

        jobs: dict[str, str] = {}
        for i, group in enumerate(submissions):
            dependency = self._dependency(group, jobs, environment_job)
            arguments = []
            if dependency:
                arguments = [f"--dependency={dependency}", "--kill-on-invalid-dep=yes"]
            job_id = self._sbatch(
                group[0].run_record.local_directory("slurm.sh"), arguments
            )
            for task, p in enumerate(group):
                ref = f"{job_id}_{task}" if len(group) > 1 else str(job_id)
                jobs[p.executable.id] = ref
                p.run_record.save_file(
                    "slurm.json",
                    self._submission(
                        p,
                        job_id=job_id,
                        array_task_id=task if len(group) > 1 else None,
                        dependency=dependency,
                        environment_job_id=environment_job,
                    ),
                )
                print(f"{ref} for {p.executable.local_directory()}")

            if self.config.throttle > 0 and i < len(submissions) - 1:
                time.sleep(self.config.throttle)

    def _submission(self, p: _Planned, job_id=None, **extra) -> dict:
        """``slurm.json`` of a run as submitted (queue state is added by a sync)."""
        return {
            "job_id": job_id,
            **{key: value for key, value in extra.items() if value is not None},
            "cmd": p.sbatch_arguments,
            "script": p.script,
            "output": p.output,
            "submitted_at": str(arrow.now()) if job_id is not None else None,
        }

    def _group(self, planned: list[_Planned]) -> list[list[_Planned]]:
        """Runs in submission order: arrays of runs alike, then runs that wait.

        Runs that wait for another run of this dispatch are submitted alone and
        after it; so are all runs that stage to node-local scratch.
        """
        groups: dict[tuple, list[_Planned]] = {}
        singles = []
        for p in planned:
            if (
                not self.config.array
                or p.after
                or self.config.node_local
                or self.config.periodic_sync
            ):
                singles.append([p])
                continue
            key = (
                tuple(
                    sorted(
                        (k, str(v))
                        for k, v in p.resources.items()
                        if k not in ("--job-name", "--output", "--open-mode")
                    )
                ),
                tuple(p.queued),
                p.executable.config.get("mpi", self.config.mpi),
            )
            groups.setdefault(key, []).append(p)
        return list(groups.values()) + singles

    def _dependency(self, group, jobs, environment_job) -> str | None:
        """``--dependency`` of a submission: the user's, then the runs it waits for."""
        first = group[0]
        refs = list(first.queued) + [jobs[i] for i in first.after if i in jobs]
        if environment_job is not None:
            refs.append(str(environment_job))
        dependency = "afterok:" + ":".join(refs) if refs else None
        user = first.resources.get("--dependency")
        if user and dependency:
            return f"{user},{dependency}"
        return dependency

    def _sbatch(self, script_file: str, arguments: list[str]) -> int:
        cmd = ["sbatch", *arguments, self._path(script_file)]
        print(" ".join(cmd))
        try:
            output = self._run(cmd, check=True, env=os.environ)
            print(output.stdout)
        except subprocess.CalledProcessError as _ex:
            raise RuntimeError(
                f"Command {' '.join(cmd)} failed with exit code {_ex.returncode}:\n"
                f"STDOUT: {_ex.stdout}\n"
                f"STDERR: {_ex.stderr}"
            ) from _ex
        try:
            return int(output.stdout.strip().rsplit(" ", maxsplit=1)[-1].split(";")[0])
        except ValueError as _ex:
            raise RuntimeError(
                f"sbatch did not answer with a job id: {output.stdout!r}"
            ) from _ex

    def _environment_script(self, first: _Planned) -> str:
        """A short job that builds the project's environment from its lock."""
        project = self._path(Project.get().path())
        resources = {
            key: value
            for key, value in first.resources.items()
            if key in ("--partition", "--account", "--qos", "--clusters")
        }
        resources.update(self.canonicalize_resources(self.config.environment_resources))
        resources.setdefault("--job-name", f"environment-{first.executable.id}")
        resources.setdefault(
            "--output", self._path(first.run_record.local_directory("environment.out"))
        )
        resources.setdefault("--open-mode", "append")
        script = "#!/usr/bin/env bash\n"
        script += "\n".join(self._generate_sbatch_header(resources)) + "\n\n"
        if self.config.preamble:
            script += self.config.preamble.rstrip("\n") + "\n"
        script += f"cd {shlex.quote(project)}\n"
        script += f"{self.config.uv} sync --frozen\n"
        return chmodx(first.run_record.save_file("environment.sh", script))

    def _environment_python(self) -> str:
        return posixpath.join(
            self._path(Project.get().path()), ".venv", "bin", "python"
        )

    def _python(self) -> str:
        if self.config.python:
            return self.config.python
        if self.config.uv_sync:
            return self._environment_python()
        return sys.executable

    def _launch(self, command: str, run_directory: str, python: str) -> str:
        """The script's lines that run ``command``, requeueing at the time limit.

        With ``requeue``, Slurm signals the batch shell ``requeue_signal``
        seconds before the time limit (``--signal=B:USR1@…``); the shell marks
        the attempt's end (``failed_at``, reason ``timeout``) and requeues the
        job, whose next start continues the same run-record (``resumed_at``).
        """
        if not self.config.requeue:
            return command
        mark = (
            "from machinable import Execution; "
            f"run = Execution.from_directory({run_directory!r}); "
            "run.mark_failed("
            "'timeout', 'Slurm job reached its time limit and was requeued'); "
            "run.update_status('dispatched')"
        )
        limit = int(self.config.max_requeues)
        return (
            "_machinable_requeue() {\n"
            f'  if [ "${{SLURM_RESTART_COUNT:-0}}" -lt {limit} ]; then\n'
            f"    '{python}' -c \"{mark}\" || true\n"
            '    scontrol requeue "$SLURM_JOB_ID"\n'
            "  fi\n"
            "}\n"
            "trap _machinable_requeue USR1\n"
            f"{command} &\n"
            "_machinable_pid=$!\n"
            'while kill -0 "$_machinable_pid" 2>/dev/null; do\n'
            '  wait "$_machinable_pid"\n'
            "done\n"
            'wait "$_machinable_pid"'
        )

    def _requeue_resources(self, resources: dict) -> None:
        if self.config.requeue:
            resources.setdefault("--requeue", True)
            resources.setdefault(
                "--signal", f"B:USR1@{int(self.config.requeue_signal)}"
            )

    def _build_array_script(self, group: list[_Planned]) -> None:
        """One script for runs alike: each array task runs one of them."""
        first = group[0]
        resources = dict(first.resources)
        resources.setdefault("--job-name", f"{first.executable.id}+{len(group) - 1}")
        # Slurm's own lines (a kill at the time limit, say) for task i land in
        # the first run's directory; each task sends the run's stream to its
        # own job.out
        resources.setdefault(
            "--output", self._path(first.run_record.local_directory("array-%a.out"))
        )
        resources.setdefault("--open-mode", "append")
        limit = f"%{self.config.array_limit}" if self.config.array_limit else ""
        resources["--array"] = f"0-{len(group) - 1}{limit}"
        self._requeue_resources(resources)

        python = self._python()
        script = "#!/usr/bin/env bash\n"
        sbatch_arguments = self._generate_sbatch_header(resources)
        script += "\n".join(sbatch_arguments) + "\n\n"
        if self.config.preamble:
            script += self.config.preamble.rstrip("\n") + "\n"

        script += 'case "$SLURM_ARRAY_TASK_ID" in\n'
        for task, p in enumerate(group):
            run_directory = self._path(p.run_record.local_directory())
            program = self.dispatch_code(
                p.executable,
                project_directory=os.path.join(p.source_code, p.project_subdir),
                python=python,
                interface_directory=self._path(p.executable.local_directory()),
                run_record_directory=run_directory,
                inline=False,
            )
            dispatch_path = self._path(
                p.run_record.save_file("_dispatch.py", program + "\n")
            )
            command = self._command(p.executable, python, dispatch_path)
            job_out = posixpath.join(run_directory, "job.out")
            script += (
                f"  {task})\n"
                f"    _machinable_run={shlex.quote(run_directory)}\n"
                f"    exec >>{shlex.quote(job_out)} 2>&1\n"
                f"    _machinable_dispatch() {{ {command}; }}\n"
                "    ;;\n"
            )
            p.output = self._path(first.run_record.local_directory(f"array-{task}.out"))
        script += (
            '  *) echo "no run for array task $SLURM_ARRAY_TASK_ID" >&2; exit 1 ;;\n'
            "esac\n\n"
        )
        script += self._launch("_machinable_dispatch", "$_machinable_run", python)
        script += self._generate_debug_footer(first.executable)
        for p in group:
            p.script, p.sbatch_arguments = script, sbatch_arguments

    def _command(self, executable, python, dispatch_path) -> str:
        """``[wrap] [mpi] python dispatch``."""
        mpi = executable.config.get("mpi", self.config.mpi)
        mpi_args = self.config.mpi_args
        ranks = self._resolve_ranks(executable)
        if ranks is not None and mpi_args:
            mpi_args = mpi_args.replace("{ranks}", str(ranks))
        prefix = self._build_mpi_prefix(mpi, mpi_args)
        if self.config.wrap:
            prefix = " ".join(self.config.wrap) + " " + prefix
        return f"{prefix}'{python}' {dispatch_path}"

    def on_before_dispatch(self):
        if self.config.confirm and not self.config.dry and _interactive():
            return confirm(self)

    def on_compute_default_resources(self, executable):
        resources = dict(self.config.default_resources)
        if (nodes := executable.config.get("nodes", False)) not in [
            None,
            False,
        ]:
            resources["--nodes"] = nodes
        ranks = self._resolve_ranks(executable)
        if ranks is not None and ranks > 0:
            resources["--ntasks-per-node"] = ranks
        return resources

    @staticmethod
    def _resolve_ranks(executable):
        ranks = executable.config.get("ranks", False)
        if ranks in [None, False]:
            return None
        if ranks == -1:
            ranks = os.environ.get("MPI_RANKS", 0)
        return int(ranks)

    def _queue(self) -> dict:
        """This user's jobs in the queue, in one ``squeue``: by name and by id."""
        queue = {"names": {}, "refs": {}}
        if self.config.dry:
            return queue
        try:
            result = self._run(
                ["squeue", "-h", "-r", "--me", "-o", "%i|%j|%T"], check=False
            )
        except (OSError, subprocess.SubprocessError):
            return queue  # no Slurm on this host
        if result.returncode != 0:
            return queue
        for line in (result.stdout or "").splitlines():
            parts = line.strip().split("|")
            if len(parts) != 3:
                continue
            ref, name, state = parts
            queue["names"].setdefault(name, ref)
            queue["refs"][ref] = state
        return queue

    def _skip_if_launched(self, executable, queue):
        if (ref := _queued_ref(executable, queue)) is not None:
            print(
                f"{executable.id} is already launched with job_id={ref}, skipping ..."
            )
            return True
        return False

    # -- following what was submitted ----------------------------------------

    def on_cancel_run(self, run: Execution) -> None:
        """``scancel`` the run's job; a job that waits reads no marker."""
        submission = run.load_file("slurm.json", None)
        ref = job_ref(submission)
        if ref is None:
            return
        try:
            result = self._run(["scancel", ref], check=False)
        except (OSError, subprocess.SubprocessError):
            return
        if result.returncode != 0:
            return
        status = run.status_snapshot()
        if not status.is_finished and not status.is_failed:
            run.mark_failed("cancelled", f"Slurm job {ref} was cancelled (scancel)")
        submission["cancelled_at"] = str(arrow.now())
        run.save_file("slurm.json", submission, atomic=True)

    def on_status_query(self, runs: list[Execution]) -> str | None:
        """One ``squeue`` for the runs' jobs, ``sacct`` for those that left it."""
        refs, started, outputs = [], [], {}
        for run in runs:
            submission = run.load_file("slurm.json", None)
            ref = job_ref(submission)
            if ref is None or submission.get("ended"):
                continue
            refs.append(ref)
            status = run.status_snapshot()
            if status.is_started and not (
                status.is_finished or status.is_failed or status.is_pending
            ):
                started.append(ref)
            outputs[ref] = submission.get("output") or self._path(
                run.local_directory("job.out")
            )
        if not refs:
            return None
        return status_query(refs, started, outputs)

    def on_status(self, runs: list[Execution], output: str) -> None:
        """Write the queue's answer into the runs' working copies.

        A job in the queue updates ``slurm.json``'s ``state``, ``reason`` and
        ``expected_start``. A job that left it is written as how it ended:
        ``finished_at``, or ``failed_at`` with ``failure.json``'s reason
        (``timeout``, ``out_of_memory``, ``preempted``, ``cancelled``,
        ``error``), unless the run's own markers already say so. A started
        job back in the queue was requeued: its attempt's end is written, then
        ``dispatched_at``, so the run reads as pending until it continues with
        ``resumed_at``.
        """
        answer = parse_status(output)
        if not answer["squeue"]:
            return  # without a working squeue nothing can be concluded
        now = arrow.now()
        for run in runs:
            submission = run.load_file("slurm.json", None)
            ref = job_ref(submission)
            if ref is None or submission.get("ended"):
                continue
            status = run.status_snapshot()
            queued = answer["queue"].get(ref)
            attempts = answer["accounting"].get(ref) or []
            submission["checked_at"] = str(now)
            if queued is not None:
                pending = queued["state"] == "PENDING"
                submission["state"] = queued["state"]
                submission["reason"] = (
                    pending_reason(queued["reason"]) if pending else None
                )
                submission["expected_start"] = (
                    _timestamp(queued["start"]) if pending else None
                )
                ended = [a for a in attempts if a["state"] not in ACTIVE_STATES]
                if (
                    pending
                    and status.is_started
                    and not (status.is_finished or status.is_pending)
                ):
                    # a started job back in the queue was requeued: its
                    # attempt ended, and the run waits to resume (pending)
                    attempt = ended[-1] if ended else None
                    at = (_arrow(attempt["end"]) if attempt else None) or now
                    if attempt is not None and failure_is_current(
                        at, status.started_at, status.resumed_at
                    ):
                        reason = outcome(attempt, ref in answer["oom"])
                        if reason == "finished":
                            reason = "preempted"
                        if not status.is_failed:
                            run.mark_failed(
                                reason, describe(ref, attempt), timestamp=at
                            )
                    run.update_status(
                        "dispatched", timestamp=max(now, at.shift(microseconds=1))
                    )
                if ended:
                    submission["requeues"] = len(ended)
            elif attempts and attempts[-1]["state"] in ACTIVE_STATES:
                pass  # left the queue, but the accounting does not know yet
            else:
                attempt = attempts[-1] if attempts else None
                submission["state"] = attempt["state"] if attempt else None
                submission["reason"] = None
                submission["expected_start"] = None
                at = (_arrow(attempt["end"]) if attempt else None) or now
                submission["ended"] = {
                    "state": attempt["state"] if attempt else None,
                    "exit_code": attempt["exit_code"] if attempt else None,
                    "at": str(at),
                }
                if not (status.is_finished or status.is_failed):
                    if attempt is None:
                        if not status.is_started:
                            run.mark_failed(
                                "error",
                                f"Slurm job {ref} left the queue; Slurm keeps no "
                                "record of how it ended",
                                timestamp=at,
                            )
                    elif (
                        reason := outcome(attempt, ref in answer["oom"])
                    ) == "finished":
                        run.update_status("finished", timestamp=at)
                    else:
                        run.mark_failed(reason, describe(ref, attempt), timestamp=at)
            run.save_file("slurm.json", submission, atomic=True)

    def _handle_resume_failed(self, executable):
        if self.config.resume_failed is not True:
            if executable.executions.filter(lambda x: x.is_incomplete()).count() > 0:
                if self.config.resume_failed == "new":
                    return executable.new().materialize(), False
                elif self.config.resume_failed == "skip":
                    return executable, True
                else:
                    err = (
                        f"{executable.module} <{executable.id})> has previously been "
                        f"executed unsuccessfully. Set `resume_failed` to True, "
                        f"'new' or 'skip' to handle resubmission."
                    )
                    if self.config.dry:
                        print(err)
                    else:
                        raise ExecutionFailed(err)
        return executable, False

    def _prepare_source_code(self, executable, run_record):
        """Rsync source code into a local staging directory (if enabled).

        Returns (source_code, project_subdir) where project_subdir is the
        relative path from source_code to the actual project directory.  When
        `copy_project_source` is True the rsync copies the project contents
        directly so project_subdir is ".".  Otherwise source_code is cwd and
        the project may live in a subdirectory.
        """
        source_code = os.getcwd()
        project_subdir = make_relative_if_subpath(
            os.path.abspath(Project.get().path()), source_code
        )

        if self.config.exclude_index_directory:
            index = Index.get()
            index_directory = os.path.abspath(index.config.directory)
            index_exclude = make_relative_if_subpath(index_directory, source_code)
        else:
            index_exclude = None

        if not self.config.copy_project_source:
            return self._path(source_code), project_subdir

        print("Copy project source code ...")
        dest = run_record.local_directory("source_code")
        cmd = ["rsync", "-rLptgoD"]
        for exc in self.config.rsync_excludes:
            cmd += ["--exclude", exc]
        if index_exclude:
            cmd += ["--exclude", index_exclude]
        if self.config.rsync_filter:
            cmd += ["--filter", self.config.rsync_filter]
        cmd += [Project.get().path(""), dest]

        print(" ".join(cmd))
        if not self.config.dry:
            run_and_stream(cmd, check=True)
        else:
            print("Dry run, skipping rsync ...")

        # rsync copies the project contents directly into dest, so no subdir
        return self._path(dest), "."

    def _generate_sbatch_header(self, resources):
        lines = []
        for k, v in resources.items():
            if not k.startswith("--"):
                continue
            line = "#SBATCH " + k
            if v not in [None, True]:
                line += f"={v}"
            lines.append(line)
        return lines

    def _build_mpi_prefix(self, mpi, mpi_args):
        if not mpi:
            return ""
        prefix = mpi if mpi.endswith(" ") else mpi + " "
        if mpi_args:
            prefix += mpi_args
            if not prefix.endswith(" "):
                prefix += " "
        return prefix

    def _generate_node_local_setup(
        self, executable, source_code, resources, copy_source
    ):
        local_dir = self.config.local_dir or os.environ.get(
            "MACHINABLE_SLURM_LOCAL_DIR", "/tmp"
        )
        venv_tar = self.config.venv_tar or os.environ.get(
            "MACHINABLE_SLURM_VENV_TAR", None
        )
        venv_name = "venv"
        if venv_tar and ":" in venv_tar:
            venv_tar, venv_name = venv_tar.rsplit(":", 1)

        local_directory = self._path(executable.local_directory())
        fragment = ""

        distribute_cmds = []
        payload_items = []
        if copy_source:
            distribute_cmds += [
                f"mkdir -p {local_dir}/source_code",
                f"cp -fr {os.path.join(source_code, '')}. {local_dir}/source_code/",
            ]
            payload_items.append("source_code")
        distribute_cmds += [
            f"mkdir -p {local_dir}/{executable.uuid}",
            f"cp -fr {local_directory}/. {local_dir}/{executable.uuid}/",
        ]
        payload_items.append(executable.uuid)

        fragment += " && ".join(distribute_cmds) + "\n\n"
        fragment += f"cd {local_dir}\n"
        fragment += f"tar -cf payload_src.tar {' '.join(payload_items)}\n"

        # Commands to run on every node after sbcast
        unpack_cmds = [f"cd {local_dir}", "tar -xf payload.tar"]

        if venv_tar:
            fragment += f"sbcast --force {venv_tar} {local_dir}/venv.tar\n"
            unpack_cmds.append("tar -xf venv.tar")

        fragment += (
            f"sbcast --force {local_dir}/payload_src.tar {local_dir}/payload.tar\n"
        )

        distribute_script = " && ".join(unpack_cmds)
        fragment += "# Distribute files to each node's local directory\n"
        fragment += (
            f"srun --overlap --mem=0 --cpu-bind=none "
            f"-n $SLURM_NNODES -N $SLURM_NNODES --ntasks-per-node=1 "
            f"/bin/bash -c '{distribute_script}'\n\n"
        )

        if venv_tar:
            fragment += f". {local_dir}/{venv_name}/bin/activate\n\n"

        if copy_source:
            effective_source_code = f"{local_dir}/source_code"
        else:
            # Source stays at its original location, mirroring the
            # behavior when node_local is disabled.
            effective_source_code = source_code
        fragment += f"cd {effective_source_code}\n"

        # Determine effective python path
        effective_python = self.config.python
        if effective_python is None:
            effective_python = (
                f"{local_dir}/{venv_name}/bin/python3" if venv_tar else sys.executable
            )

        return fragment, effective_source_code, effective_python, local_dir

    def _resolve_controller_rank(self, resources):
        return 0

    @staticmethod
    def _last_node_srun_prefix():
        return (
            "srun --overlap --nodes=1 --ntasks=1 "
            '--nodelist="$(scontrol show hostnames $SLURM_JOB_NODELIST '
            '| tail -n 1)" '
        )

    def _generate_periodic_sync_start(
        self, executable, python, sync_file, local_dir, local_directory, resources
    ):
        """Generate the script fragment that starts the background sync daemon
        on the last allocated node (where the controller rank saves files).
        """
        controller_rank = self._resolve_controller_rank(resources)
        srun_prefix = self._last_node_srun_prefix()
        return (
            f"{srun_prefix}{python} {sync_file} "
            f'--source "{local_dir}/{executable.uuid}/" '
            f'--dest "{local_directory}/" '
            f"--interval {self.config.periodic_sync_interval} "
            f"--controller-rank {controller_rank} "
            f'--script-path "{sync_file}"\n'
        )

    def _generate_final_sync(
        self, executable, python, sync_file, local_dir, local_directory, resources
    ):
        """Generate the script fragment for the final result collection sync
        on the last allocated node.
        """
        controller_rank = self._resolve_controller_rank(resources)
        srun_prefix = self._last_node_srun_prefix()
        return (
            f"\n\n# Collect results from local directory (last node)\n"
            f"{srun_prefix}{python} {sync_file} "
            f'--source "{local_dir}/{executable.uuid}/" '
            f'--dest "{local_directory}/" '
            f"--interval 0 "
            f"--controller-rank {controller_rank} "
            f'--script-path "{sync_file}"\n'
        )

    def _generate_debug_footer(self, executable):
        """Generate trailing comments with debug/provenance information"""
        footer = "\n\n"
        footer += f"# generated at: {arrow.now()}\n"
        footer += f"# {executable.module} <{executable.id}>\n"
        footer += f"# {self._path(executable.local_directory())}\n\n"
        footer += "# " + yaml.dump(executable.version()).replace("\n", "\n# ")
        footer += "\n"
        return footer

    def _build_script(
        self, executable, run_record, source_code, project_subdir, resources
    ):
        script = "#!/usr/bin/env bash\n"

        mpi = executable.config.get("mpi", self.config.mpi)
        mpi_args = self.config.mpi_args
        ranks = self._resolve_ranks(executable)
        if ranks is not None and mpi_args:
            mpi_args = mpi_args.replace("{ranks}", str(ranks))
        python = self._python()
        self._requeue_resources(resources)

        if "--job-name" not in resources:
            resources["--job-name"] = f"{executable.id}"
        if "--output" not in resources:
            # the run's own output.log is written by the payload's tee; sbatch
            # captures the raw job stream (incl. failures before Python starts)
            # to a sibling job.out on the same run-record.
            resources["--output"] = self._path(run_record.local_directory("job.out"))
        if "--open-mode" not in resources:
            resources["--open-mode"] = "append"

        # --- SBATCH header ---
        sbatch_arguments = self._generate_sbatch_header(resources)
        script += "\n".join(sbatch_arguments) + "\n\n"

        # --- preamble (env exports, module loads, etc.) ---
        if self.config.preamble:
            script += self.config.preamble
            if not self.config.preamble.endswith("\n"):
                script += "\n"

        # --- node-local setup (optional) ---
        local_dir = None
        if self.config.node_local:
            (
                node_local_fragment,
                source_code,
                python,
                local_dir,
            ) = self._generate_node_local_setup(
                executable,
                source_code,
                resources,
                self.config.copy_project_source,
            )
            script += node_local_fragment

        # --- periodic sync start (optional, requires node_local) ---
        sync_file = None
        local_directory = self._path(executable.local_directory())
        if self.config.periodic_sync and self.config.node_local:
            # written here, but read by the job: the script embeds the path
            sync_file = self._path(
                chmodx(run_record.save_file("sync.py", periodic_sync_script))
            )
            script += self._generate_periodic_sync_start(
                executable, python, sync_file, local_dir, local_directory, resources
            )

        mpi_prefix = self._build_mpi_prefix(mpi, mpi_args)
        if self.config.wrap:
            mpi_prefix = " ".join(self.config.wrap) + " " + mpi_prefix

        # --- dispatch ---
        project_directory = os.path.join(source_code, project_subdir)
        if self.config.node_local:
            interface_shared = self._path(executable.local_directory())
            interface_scratch = posixpath.join(local_dir, executable.uuid)
            rr_shared = self._path(run_record.local_directory())
            rr_scratch = posixpath.join(
                interface_scratch, posixpath.relpath(rr_shared, interface_shared)
            )
            program = self.dispatch_code(
                executable,
                python=python,
                project_directory=project_directory,
                interface_directory=interface_scratch,
                run_record_directory=rr_scratch,
                inline=False,
            )
            run_record.save_file("_dispatch.py", program + "\n")
            dispatch = f"'{python}' {posixpath.join(rr_scratch, '_dispatch.py')}"
            run_directory = rr_scratch
        else:
            program = self.dispatch_code(
                executable,
                project_directory=project_directory,
                python=python,
                interface_directory=self._path(executable.local_directory()),
                run_record_directory=self._path(run_record.local_directory()),
                inline=False,
            )
            dispatch_path = self._path(
                run_record.save_file("_dispatch.py", program + "\n")
            )
            dispatch = f"'{python}' {dispatch_path}"
            run_directory = self._path(run_record.local_directory())
        script += self._launch(mpi_prefix + dispatch, run_directory, python)

        # --- final sync (optional, requires node_local) ---
        if self.config.periodic_sync and self.config.node_local and sync_file:
            # re-derive the un-mpi'd python for sync invocation
            venv_tar_value = self.config.venv_tar or os.environ.get(
                "MACHINABLE_SLURM_VENV_TAR"
            )
            venv_name = "venv"
            if venv_tar_value and ":" in venv_tar_value:
                _, venv_name = venv_tar_value.rsplit(":", 1)
            sync_python = self.config.python or (
                f"{local_dir}/{venv_name}/bin/python3"
                if venv_tar_value
                else sys.executable
            )
            script += self._generate_final_sync(
                executable,
                sync_python,
                sync_file,
                local_dir,
                local_directory,
                resources,
            )

        script += self._generate_debug_footer(executable)

        print(f"Submitting job {executable} with resources: ")
        print(yaml.dump(resources))

        return script, sbatch_arguments

    def canonicalize_resources(self, resources):
        if resources is None:
            return {}

        shorthands = {
            "A": "account",
            "B": "extra-node-info",
            "C": "constraint",
            "c": "cpus-per-task",
            "d": "dependency",
            "D": "workdir",
            "e": "error",
            "F": "nodefile",
            "H": "hold",
            "h": "help",
            "I": "immediate",
            "i": "input",
            "J": "job-name",
            "k": "no-kill",
            "L": "licenses",
            "M": "clusters",
            "m": "distribution",
            "N": "nodes",
            "n": "ntasks",
            "O": "overcommit",
            "o": "output",
            "p": "partition",
            "Q": "quiet",
            "s": "share",
            "t": "time",
            "u": "usage",
            "V": "version",
            "v": "verbose",
            "w": "nodelist",
            "x": "exclude",
            "g": "geometry",
            "R": "no-rotate",
        }

        canonicalized = {}
        for k, v in resources.items():
            prefix = ""
            if k.startswith("#"):
                prefix = "#"
                k = k[1:]

            if k.startswith("--"):
                canonicalized[prefix + k] = str(v)
                continue
            if k.startswith("-"):
                try:
                    if len(k) != 2:
                        raise KeyError("Invalid length")
                    canonicalized[prefix + "--" + shorthands[k[1]]] = str(v)
                    continue
                except KeyError as _ex:
                    raise ValueError(f"Invalid short option: {k}") from _ex
            if len(k) == 1:
                try:
                    canonicalized[prefix + "--" + shorthands[k]] = str(v)
                    continue
                except KeyError as _ex:
                    raise ValueError(f"Invalid short option: -{k}") from _ex
            else:
                canonicalized[prefix + "--" + k] = str(v)

        return canonicalized


def yes_or_no() -> bool:
    choice = input().lower()
    return {"": True, "yes": True, "y": True, "no": False, "n": False}[choice]


def _interactive() -> bool:
    """Whether standard input is a terminal someone can answer the prompt on."""
    stdin = sys.stdin
    if stdin is None:
        return False
    try:
        return stdin.isatty()
    except (AttributeError, ValueError):  # replaced or closed
        return False


def confirm(execution: Execution) -> bool:
    sys.stdout.write("\n".join(execution.pending_executables.map(lambda x: x.module)))
    sys.stdout.write(
        f"\nSubmitting {len(execution.pending_executables)} jobs "
        f"({len(execution.interfaces)} total). Proceed? [Y/n]: "
    )
    if yes_or_no():
        sys.stdout.write("yes\n")
        return True
    else:
        sys.stdout.write("no\n")
        return False


def local_runner(cmd, **kwargs):
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(cmd, **kwargs)


class Job:
    """A submitted job, queried through whichever transport submitted it."""

    def __init__(self, job_id: str, runner=None):
        self.job_id = job_id
        self.runner = runner or local_runner
        self.details = self._fetch_details()

    def _fetch_details(self) -> dict:
        cmd = ["scontrol", "show", "job", str(self.job_id)]
        result = self._invoke(cmd)
        if result is None or result.returncode != 0:
            return None

        details = {}
        raw_info = result.stdout.split()
        for item in raw_info:
            if "=" in item:
                key, value = item.split("=", 1)
                details[key] = value
        return details

    def _invoke(self, cmd):
        """Run one Slurm command, or ``None`` when Slurm is not reachable."""
        try:
            return self.runner(cmd)
        except (OSError, subprocess.SubprocessError):
            return None

    @classmethod
    def find_by_name(cls, job_name: str, runner=None) -> Optional["Job"]:
        cmd = ["squeue", "--name", job_name, "--noheader", "--format=%i"]
        try:
            result = (runner or local_runner)(cmd)
        except (OSError, subprocess.SubprocessError):
            return None  # no Slurm on this host (e.g. a dry run)
        if result.returncode == 0 and result.stdout.strip():
            return cls(result.stdout.strip(), runner=runner)
        return None

    @property
    def status(
        self,
    ) -> Literal[
        "",
        "PENDING",
        "RUNNING",
        "SUSPENDED",
        "CANCELLED",
        "COMPLETED",
        "FAILED",
        "TIMEOUT",
        "PREEMPTED",
    ]:
        return self.details.get("JobState", "")

    @property
    def info(self) -> dict:
        return self.details

    def cancel(self) -> bool:
        result = self._invoke(["scancel", str(self.job_id)])
        return result is not None and result.returncode == 0


# -- reading the queue -------------------------------------------------------

# a job in one of these has not ended (it may run again)
ACTIVE_STATES = {
    "PENDING",
    "RUNNING",
    "SUSPENDED",
    "COMPLETING",
    "CONFIGURING",
    "REQUEUE_HOLD",
    "REQUEUE_FED",
    "RESIZING",
    "SIGNALING",
    "STAGE_OUT",
    "STOPPED",
    "SPECIAL_EXIT",
    "RESV_DEL_HOLD",
}

# how a job's end reads as the run's failure (anything else is an error)
FAILURE_OF_STATE = {
    "TIMEOUT": "timeout",
    "DEADLINE": "timeout",
    "OUT_OF_MEMORY": "out_of_memory",
    "PREEMPTED": "preempted",
    # requeued by someone other than the job itself (whose requeue at the time
    # limit writes its own failure first)
    "REQUEUED": "preempted",
    "CANCELLED": "cancelled",
}

TIME_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def job_ref(submission) -> str | None:
    """The id Slurm knows a run's job by: ``123``, or ``123_4`` for an array task."""
    if not isinstance(submission, dict) or not submission.get("job_id"):
        return None
    task = submission.get("array_task_id")
    if task is not None:
        return f"{submission['job_id']}_{task}"
    return str(submission["job_id"])


def _queued_ref(interface, queue: dict) -> str | None:
    """The queued job of ``interface``: by its name, or its latest run's job."""
    ref = queue["names"].get(interface.id)
    if ref is not None:
        return ref
    if not queue["refs"]:
        return None
    try:
        latest = interface.executions
        latest = latest[-1] if len(latest) else None
        ref = job_ref(latest.load_file("slurm.json", None)) if latest else None
    except Exception:  # noqa: BLE001 - an unknown run waits for nothing
        return None
    return ref if ref in queue["refs"] else None


def status_query(refs: list[str], started: list[str], outputs: dict) -> str:
    """The shell script asking Slurm about ``refs``; see :func:`parse_status`.

    One ``squeue`` for all of them; ``sacct`` for those that left the queue and
    for ``started`` ones back in it (requeued), or ``scontrol show job`` where
    the cluster keeps no accounting. Ends by itself; nothing stays running.
    """
    ids = ",".join(refs)
    lines = [
        f"export SLURM_TIME_FORMAT='{TIME_FORMAT}'",
        "nl='",
        "'",
        f"q=$(squeue -h -r -j {shlex.quote(ids)} -o 'q|%i|%T|%r|%S' 2>&1); rc=$?",
        'case "$q" in *"Invalid job id"*) q=""; rc=0 ;; esac',
        "printf '%s\\n' \"$q\"",
        'echo "rc|squeue|$rc"',
        '[ "$rc" = 0 ] || exit 0',
        'ask=""',
        f"for j in {' '.join(shlex.quote(r) for r in refs)}; do",
        '  case "$nl$q$nl" in *"${nl}q|$j|"*) ;; *) ask="$ask,$j" ;; esac',
        "done",
    ]
    if started:
        lines += [
            f"for j in {' '.join(shlex.quote(r) for r in started)}; do",
            '  case "$nl$q$nl" in *"${nl}q|$j|PENDING|"*) ask="$ask,$j" ;; esac',
            "done",
        ]
    lines += [
        '[ -n "$ask" ] || exit 0',
        'ask="${ask#,}"',
        'if a=$(sacct -n -P -X -D -j "$ask" '
        "-o JobID,State,ExitCode,Start,End,Reason 2>/dev/null); then",
        "  printf '%s\\n' \"$a\" | sed 's/^/a|/'",
        "  echo 'rc|sacct|0'",
        "else",
        "  echo 'rc|sacct|1'",
        "  for j in $(echo \"$ask\" | tr ',' ' '); do",
        '    scontrol -o show job "$j" 2>/dev/null | sed "s/^/s|$j|/"',
        "  done",
        "fi",
    ]
    for ref in refs:
        output = outputs.get(ref)
        if output:
            lines.append(
                f'case ",$ask," in *",{ref},"*) '
                f"grep -qi 'exceeded .*memory limit' {shlex.quote(output)} 2>/dev/null"
                f" && echo 'm|{ref}' ;; esac"
            )
    return "\n".join(lines)


def parse_status(output: str) -> dict:
    """Read :func:`status_query`'s answer.

    ``squeue``: whether squeue answered; ``queue``: ref -> ``state``,
    ``reason``, ``start``; ``accounting``: ref -> its attempts in order
    (``state``, ``exit_code``, ``start``, ``end``, ``reason``); ``oom``: refs
    whose output says Slurm killed them for exceeding their memory.
    """
    answer = {"squeue": False, "queue": {}, "accounting": {}, "oom": set()}
    for line in (output or "").splitlines():
        kind, _, rest = line.partition("|")
        if kind == "rc":
            command, _, code = rest.partition("|")
            if command == "squeue":
                answer["squeue"] = code.strip() == "0"
        elif kind == "q":
            parts = rest.split("|")
            if len(parts) >= 4:
                answer["queue"][parts[0]] = {
                    "state": _state(parts[1]),
                    "reason": parts[2],
                    "start": parts[3],
                }
        elif kind == "a":
            parts = rest.split("|")
            if len(parts) >= 6 and parts[0]:
                answer["accounting"].setdefault(parts[0], []).append(
                    {
                        "state": _state(parts[1]),
                        "exit_code": parts[2],
                        "start": parts[3],
                        "end": parts[4],
                        "reason": parts[5],
                    }
                )
        elif kind == "s":
            ref, _, fields = rest.partition("|")
            details = dict(item.split("=", 1) for item in fields.split() if "=" in item)
            if ref and "JobState" in details:
                answer["accounting"].setdefault(ref, []).append(
                    {
                        "state": _state(details["JobState"]),
                        "exit_code": details.get("ExitCode", ""),
                        "start": details.get("StartTime", ""),
                        "end": details.get("EndTime", ""),
                        "reason": details.get("Reason", ""),
                    }
                )
        elif kind == "m":
            answer["oom"].add(rest.strip())
    return answer


def outcome(attempt: dict, oom: bool = False) -> str:
    """``finished``, or the failure reason of how a job's attempt ended."""
    state = attempt["state"]
    if state == "COMPLETED":
        return "finished"
    if oom and state in ("FAILED", "CANCELLED", "OUT_OF_MEMORY"):
        return "out_of_memory"
    if state == "CANCELLED" and "Dependency" in (attempt.get("reason") or ""):
        return "error"  # what it waited for failed
    return FAILURE_OF_STATE.get(state, "error")


def describe(ref: str, attempt: dict) -> str:
    """``failure.json``'s message for a job's end."""
    message = f"Slurm job {ref} ended {attempt['state']}"
    if attempt.get("exit_code") and attempt["exit_code"] != "0:0":
        message += f" (exit code {attempt['exit_code']})"
    reason = pending_reason(attempt.get("reason"))
    if reason:
        message += f": {reason}"
    return message


def pending_reason(reason: str | None) -> str | None:
    """Slurm's reason, unless it says only that the job waits its turn."""
    if not reason or reason.strip("()") in ("None", "Priority", "null", ""):
        return None
    return reason


def _state(state: str) -> str:
    """``CANCELLED by 0`` -> ``CANCELLED``."""
    return state.strip().split(" ")[0].rstrip("+")


def _arrow(value: str | None):
    if not value or value in ("Unknown", "None", "N/A"):
        return None
    try:
        return arrow.get(value)
    except (arrow.ParserError, ValueError, TypeError):
        return None


def _timestamp(value: str | None) -> str | None:
    at = _arrow(value)
    return str(at) if at is not None else None


periodic_sync_script = """#!/usr/bin/env python3
import argparse
import os
import subprocess
import sys
import time


def rsync_once(source: str, dest: str) -> int:
    expanded_source = os.path.expandvars(source)
    if os.path.exists(expanded_source):
        cmd = ["rsync", "-a", "--update", expanded_source, dest]
        try:
            result = subprocess.run(cmd, check=False, capture_output=True, text=True)
            return result.returncode
        except Exception:
            return 1
    return 0


def rsync_loop(source: str, dest: str, interval: int) -> None:
    while True:
        rsync_once(source, dest)
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--dest", required=True)
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--controller-rank", type=int, default=0)
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--script-path", required=False)
    args = parser.parse_args()

    if args.daemon:
        rsync_loop(args.source, args.dest, args.interval)
        return

    from mpi4py import MPI

    comm = MPI.COMM_WORLD
    rank = comm.Get_rank()

    if rank == args.controller_rank:
        if args.interval == 0:
            # Single sync and exit
            rsync_once(args.source, args.dest)
        else:
            # Start daemon process for periodic sync
            script_path = args.script_path if args.script_path else __file__

            proc = subprocess.Popen(
                [
                    sys.executable,
                    script_path,
                    "--daemon",
                    "--source",
                    args.source,
                    "--dest",
                    args.dest,
                    "--interval",
                    str(args.interval),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    comm.Barrier()


if __name__ == "__main__":
    main()
"""


def make_relative_if_subpath(path, root):
    path_abs = Path(path).resolve()
    root_abs = Path(root).resolve()
    try:
        return str(path_abs.relative_to(root_abs))
    except ValueError:
        return str(path)
