import json
import os
import shutil
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from machinable import Execution, Index, Interface, Project, Storage


class SlurmInterface(Interface):
    """Dummy slurm payload."""

    class Config(BaseModel):
        ranks: int = 1
        nodes: int = 1

    def __call__(self):
        """stdout + fileout."""
        print("Hello world from Slurm")
        self.save_file("test_run.json", {"success": True})


def test_slurm_dry_run(tmp_path):
    """The submission path runs without a Slurm environment when dry."""
    with (
        Storage(str(tmp_path)),
        Index({"database": str(tmp_path / "index.sqlite")}),
    ):
        with Project(os.path.dirname(__file__)):
            component = SlurmInterface()
            execution = Execution.make("slurm", {"confirm": False, "dry": True})
            execution.add(component)
            execution.dispatch()
            assert not component.cached()
            script = component.execution.load_file("slurm.sh")
            assert "#SBATCH" in (script or "")


@pytest.mark.skipif(
    not shutil.which("sbatch") or "MACHINABLE_SLURM_TEST_RESOURCES" not in os.environ,
    reason="Test requires Slurm environment",
)
def test_slurm_execution(tmp_path):
    """Test slurm execution."""
    component = SlurmInterface()
    directory = os.environ.get("MACHINABLE_SLURM_TEST_DIRECTORY", None)
    if directory is not None:
        tmp_path = Path(directory) / component.uuid
    with (
        Storage(str(tmp_path)),
        Index({"database": str(tmp_path / "index.sqlite")}),
    ):
        with Project(os.path.dirname(__file__)):
            # standard submission
            with Execution.get(
                "slurm",
                {"confirm": False},
                resources=json.loads(
                    os.environ.get("MACHINABLE_SLURM_TEST_RESOURCES", "{}")
                ),
            ):
                component = SlurmInterface().launch()

            status = False
            for _ in range(60):
                if component.execution.is_finished():
                    assert "Hello world from Slurm" in component.execution.output()
                    assert component.load_file("test_run.json")["success"] is True
                    status = True
                    break

                time.sleep(1)

            assert status, f"Timeout for {component.local_directory()}"

            # usage
            with Execution.get(
                "slurm",
                {"confirm": False},
                resources=json.loads(
                    os.environ.get("MACHINABLE_SLURM_TEST_RESOURCES", "{}")
                ),
            ):
                A = SlurmInterface(uses=component).launch()
                A.save_file("name", "A")
                B = SlurmInterface().launch()
                B.save_file("name", "B")
                C = SlurmInterface(uses=[A, B]).launch()
                C.save_file("name", "C")

            status = False
            for _ in range(60):
                if C.execution.is_finished():
                    assert "Hello world from Slurm" in C.execution.output()
                    assert C.load_file("test_run.json")["success"] is True
                    status = True
                    break

                time.sleep(1)

            assert status, f"Timeout for {C.local_directory()}"


class SweepInterface(SlurmInterface):
    """One point of a sweep."""

    class Config(BaseModel):
        ranks: int = 1
        nodes: int = 1
        seed_of_sweep: int = 0


def _payload(execution) -> str:
    program = execution.load_file("_dispatch.py")
    assert program is not None
    return program


def test_submits_through_a_connected_transport(tmp_path, monkeypatch):
    import subprocess
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ssh"))
    from ssh import Ssh

    from machinable import Transport

    sent = []

    class StubbedSsh(Ssh):
        """Real addressing, no network."""

        def run(self, cmd, **kwargs):
            sent.append(("ssh", list(cmd)))
            stdout = "Submitted batch job 55" if cmd[0] == "sbatch" else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        def _rsync(self, source, destination, **kwargs):
            sent.append(("rsync", source, destination))
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    project = os.path.dirname(__file__)
    monkeypatch.chdir(project)
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(project),
    ):
        transport = StubbedSsh(
            {
                "host": "gpu.lan",
                "storage": "/scratch/me/storage",
                "directory": "/home/me/project",
            }
        )
        with transport:
            assert Transport.get() is transport
            component = SlurmInterface()
            execution = Execution.make(
                "slurm", {"confirm": False, "python": "/scratch/venv/bin/python"}
            )
            execution.add(component)
            execution.dispatch()
            script = component.execution.load_file("slurm.sh")
            submission = component.execution.load_file("slurm.json")
            dispatcher = component.execution.load_file("dispatcher.json")
            payload = _payload(component.execution)

    # the job is addressed entirely in the cluster's coordinates ...
    assert "#SBATCH --output=/scratch/me/storage/" in script
    assert "/scratch/venv/bin/python" in script
    assert "Interface.from_directory('/scratch/me/storage/" in payload
    assert "Execution.from_directory('/scratch/me/storage/" in payload
    assert "Project('/home/me/project" in payload
    # ... and nothing names this machine
    assert str(tmp_path) not in script
    assert str(tmp_path) not in payload

    # the whole conversation with the far side, in order: check for a duplicate
    # submission, hand over the record directories in one transfer that makes
    # its destination (the run-record and its scripts nest inside), submit
    assert [item[0] for item in sent] == ["ssh", "rsync", "ssh"]
    assert sent[0][1][0] == "squeue"
    assert sent[1][2] == "gpu.lan:/scratch/me/storage/"
    assert sent[2][1][0] == "sbatch"
    assert sent[2][1][-1].endswith("/slurm.sh")
    assert submission["job_id"] == 55
    # ... and a later process can follow the run through the same transport
    assert dispatcher["execution"][0] == "slurm"
    assert dispatcher["transport"][0] == StubbedSsh.__module__


def test_submits_locally_when_no_transport_is_connected(tmp_path, monkeypatch):
    monkeypatch.chdir(os.path.dirname(__file__))
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(os.path.dirname(__file__)),
    ):
        component = SlurmInterface()
        execution = Execution.make("slurm", {"confirm": False, "dry": True})
        execution.add(component)
        execution.dispatch()
        script = component.execution.load_file("slurm.sh")
        payload = _payload(component.execution)

    assert f"#SBATCH --output={tmp_path}" in script
    assert str(tmp_path) in payload


def test_node_local_staging_composes_with_a_transport(tmp_path, monkeypatch):
    import re
    import subprocess
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ssh"))
    from ssh import Ssh

    class StubbedSsh(Ssh):
        def run(self, cmd, **kwargs):
            stdout = "Submitted batch job 7" if cmd[0] == "sbatch" else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        def _rsync(self, source, destination, **kwargs):
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    project = os.path.dirname(__file__)
    monkeypatch.chdir(project)
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(project),
    ):
        with StubbedSsh(
            {
                "host": "gpu.lan",
                "storage": "/scratch/me/storage",
                "directory": "/home/me/project",
            }
        ):
            component = SlurmInterface()
            execution = Execution.make(
                "slurm",
                {
                    "confirm": False,
                    "node_local": True,
                    "periodic_sync": True,
                    "local_dir": "/nodelocal",
                    "venv_tar": "/sw/venvs/env.tar:venv",
                    # no `python`: the broadcast venv supplies it, which is the
                    # point of node-local when the main venv never leaves home
                },
            )
            execution.add(component)
            execution.dispatch()
            script = component.execution.load_file("slurm.sh")
            payload = _payload(component.execution)
            uuid = component.uuid

    scratch = f"/nodelocal/{uuid}"

    # the venv is broadcast from the cluster's own filesystem: `venv_tar` is
    # already a far-side path and must not be remapped like a record directory
    assert "sbcast --force /sw/venvs/env.tar /nodelocal/venv.tar" in script
    assert ". /nodelocal/venv/bin/activate" in script
    # ... and it, not this machine's interpreter, runs the job
    assert "/nodelocal/venv/bin/python3" in script
    assert sys.executable not in script

    # staging copies the cluster's copy of the record into node scratch
    staged = re.search(r"mkdir -p (\S+) && cp -fr (\S+)/\. (\S+)/", script)
    assert staged is not None, script
    shared = staged.group(2)
    assert shared.startswith("/scratch/me/storage/")
    assert staged.group(1) == staged.group(3) == scratch

    # the payload runs against scratch, and the run-record keeps its position
    # inside the interface directory across the remapping
    assert f"Interface.from_directory('{scratch}')" in payload
    assert "Project('/home/me/project" in payload

    run_directory = re.search(r"Execution\.from_directory\('([^']+)'\)", payload)
    assert run_directory is not None, payload
    run_directory = run_directory.group(1)
    # a `..` chain would still *start* with the scratch prefix while pointing
    # anywhere at all, which is exactly how a half-remapped relpath fails
    assert ".." not in run_directory
    tail = run_directory[len(scratch) + 1 :]
    assert run_directory == f"{scratch}/{tail}"

    # the same run-record, at the same position, on the cluster's shared copy:
    # sbatch's capture and the sync script both address it there, so a failure
    # before the payload starts is still readable after the node is gone
    output = re.search(r"#SBATCH --output=(\S+)", script)
    assert output is not None, script
    assert output.group(1) == f"{shared}/{tail}/job.out"
    assert f'--script-path "{shared}/{tail}/sync.py"' in script

    # results flow back the other way: scratch -> the cluster's shared copy,
    # which is what a later pull to this machine would read
    assert f'--source "{scratch}/"' in script
    assert f'--dest "{shared}/"' in script

    # nothing anywhere names the submitting machine
    assert str(tmp_path) not in script
    assert str(tmp_path) not in payload


def test_confirm_asks_only_on_a_terminal(tmp_path, monkeypatch):
    import builtins
    import io
    import sys

    class Tty(io.StringIO):
        def isatty(self):
            return True

    with (
        Storage(str(tmp_path)),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(os.path.dirname(__file__)),
    ):
        execution = Execution.make("slurm", {"confirm": True})
        execution.add(SlurmInterface())

        def no_input(*args):
            raise AssertionError("asked without a terminal")

        # no terminal: piped, closed, or none at all
        monkeypatch.setattr(builtins, "input", no_input)
        for stdin in (io.StringIO(""), None):
            monkeypatch.setattr(sys, "stdin", stdin)
            assert execution.on_before_dispatch() is None
        closed = io.StringIO("")
        closed.close()
        monkeypatch.setattr(sys, "stdin", closed)
        assert execution.on_before_dispatch() is None

        # a terminal: it asks, and the answer decides
        monkeypatch.setattr(sys, "stdin", Tty())
        monkeypatch.setattr(builtins, "input", lambda *args: "n")
        assert execution.on_before_dispatch() is False
        monkeypatch.setattr(builtins, "input", lambda *args: "")
        assert execution.on_before_dispatch() is True


# -- following what was submitted ---------------------------------------------

SQUEUE_OK = "rc|squeue|0"


def _runs(tmp_path, n=1, **config):
    """Runs submitted (dry) by a Slurm execution, as a sync finds them."""
    import arrow

    interfaces = [SlurmInterface({"ranks": 1, "nodes": i + 1}) for i in range(n)]
    execution = Execution.make("slurm", {"confirm": False, "dry": True, **config})
    for interface in interfaces:
        execution.add(interface)
    execution.dispatch()
    runs = [interface.execution for interface in interfaces]
    for i, run in enumerate(runs):
        # submitted before the fixed times the tests' queue answers name
        run.update_status("dispatched", timestamp=arrow.get("2026-12-02T19:00:00Z"))
        submission = run.load_file("slurm.json")
        submission["job_id"] = 100 + i
        run.save_file("slurm.json", submission)
    return execution, runs


@pytest.fixture()
def submitted(tmp_path, monkeypatch):
    monkeypatch.chdir(os.path.dirname(__file__))
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(os.path.dirname(__file__)),
    ):
        yield tmp_path


def test_parse_status_reads_queue_accounting_and_fallback():
    from slurm import outcome, parse_status

    answer = parse_status(
        "\n".join(
            [
                "q|7|PENDING|Resources|2026-12-02T22:00:00+0000",
                "q|8_1|RUNNING|None|2026-12-02T21:00:00+0000",
                "",
                SQUEUE_OK,
                "a|9|COMPLETED|0:0|2026-12-02T20:00:00+0000|2026-12-02T20:05:00+0000|None",
                "a|10|CANCELLED by 0|0:0|None|2026-12-02T20:00:00+0000|None",
                "a|11|PREEMPTED|0:0|2026-12-02T20:00:00+0000|2026-12-02T20:01:00+0000|None",
                "a|11|PENDING|0:0|Unknown|Unknown|None",
                "a|",
                "rc|sacct|0",
                "s|12|JobId=12 JobState=TIMEOUT Reason=TimeLimit ExitCode=0:15 "
                "StartTime=2026-12-02T19:00:00 EndTime=2026-12-02T19:01:00",
                "m|13",
            ]
        )
    )
    assert answer["squeue"] is True
    assert answer["queue"]["7"] == {
        "state": "PENDING",
        "reason": "Resources",
        "start": "2026-12-02T22:00:00+0000",
    }
    assert answer["queue"]["8_1"]["state"] == "RUNNING"
    assert answer["accounting"]["10"][0]["state"] == "CANCELLED"
    assert [a["state"] for a in answer["accounting"]["11"]] == ["PREEMPTED", "PENDING"]
    assert answer["accounting"]["12"][0]["state"] == "TIMEOUT"
    assert answer["accounting"]["12"][0]["exit_code"] == "0:15"
    assert answer["oom"] == {"13"}

    assert parse_status("q|7|PENDING|None|N/A\nrc|squeue|1")["squeue"] is False
    assert parse_status("")["squeue"] is False

    def attempt(state, reason="None"):
        return {"state": state, "reason": reason, "exit_code": "0:0"}

    assert outcome(attempt("COMPLETED")) == "finished"
    assert outcome(attempt("TIMEOUT")) == "timeout"
    assert outcome(attempt("OUT_OF_MEMORY")) == "out_of_memory"
    assert outcome(attempt("PREEMPTED")) == "preempted"
    assert outcome(attempt("CANCELLED")) == "cancelled"
    assert outcome(attempt("FAILED")) == "error"
    assert outcome(attempt("NODE_FAIL")) == "error"
    # killed for its memory where Slurm enforces it by polling, not cgroups
    assert outcome(attempt("FAILED"), oom=True) == "out_of_memory"
    # what it waited for failed, so Slurm removed it
    assert outcome(attempt("CANCELLED", "DependencyNeverSatisfied")) == "error"


def test_pending_reason_drops_waiting_its_turn():
    from slurm import pending_reason

    assert pending_reason("Priority") is None
    assert pending_reason("None") is None
    assert pending_reason("") is None
    assert pending_reason("Resources") == "Resources"
    assert pending_reason("QOSMaxJobsPerUserLimit") == "QOSMaxJobsPerUserLimit"


def test_status_query_asks_squeue_once_and_sacct_for_what_left(tmp_path):
    """The shell script, run against a fake Slurm."""
    import subprocess

    from slurm import parse_status, status_query

    bin = tmp_path / "bin"
    bin.mkdir()
    calls = tmp_path / "calls"
    (bin / "squeue").write_text(
        "#!/bin/sh\n"
        f'echo "squeue $*" >> {calls}\n'
        "echo 'q|1|PENDING|Resources|2026-12-02T22:00:00+0000'\n"
        "echo 'q|3|PENDING|BeginTime|2026-12-02T22:00:00+0000'\n"
    )
    (bin / "sacct").write_text(
        "#!/bin/sh\n"
        f'echo "sacct $*" >> {calls}\n'
        "echo '2|TIMEOUT|0:15|2026-12-02T20:00:00+0000|2026-12-02T20:01:00+0000|None'\n"
    )
    for name in ("squeue", "sacct"):
        (bin / name).chmod(0o755)
    out = tmp_path / "job.out"
    out.write_text("slurmstepd: error: Exceeded job memory limit\n")

    script = status_query(["1", "2", "3"], started=["3"], outputs={"2": str(out)})
    result = subprocess.run(
        ["sh", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0, result.stderr
    asked = calls.read_text().splitlines()
    assert len(asked) == 2
    assert asked[0].startswith("squeue -h -r -j 1,2,3 ")
    # 2 left the queue; 3 started before and is back in it (requeued)
    assert " -j 2,3 " in asked[1]

    answer = parse_status(result.stdout)
    assert answer["squeue"]
    assert set(answer["queue"]) == {"1", "3"}
    assert answer["accounting"]["2"][0]["state"] == "TIMEOUT"
    assert answer["oom"] == {"2"}

    # a failing squeue concludes nothing and asks nothing more
    (bin / "squeue").write_text("#!/bin/sh\necho 'slurm_load_jobs error: down' >&2\nexit 1\n")
    calls.write_text("")
    result = subprocess.run(
        ["sh", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin}:{os.environ['PATH']}"},
    )
    assert parse_status(result.stdout)["squeue"] is False
    assert "sacct" not in calls.read_text()


def test_a_job_that_left_the_queue_is_written_as_how_it_ended(submitted):
    import arrow

    execution, (timeout, completed, waiting, vanished, memory) = _runs(submitted, 5)
    timeout.update_status("started", timestamp=arrow.get("2026-12-02T20:00:00+00:00"))
    execution.on_status(
        [timeout, completed, waiting, vanished, memory],
        "\n".join(
            [
                "q|102|PENDING|QOSMaxJobsPerUserLimit|2026-12-03T08:00:00+0000",
                SQUEUE_OK,
                "a|100|TIMEOUT|0:15|2026-12-02T20:00:00+0000|2026-12-02T21:00:00+0000|None",
                "a|101|COMPLETED|0:0|2026-12-02T20:00:00+0000|2026-12-02T20:30:00+0000|None",
                "a|104|FAILED|0:9|2026-12-02T20:00:00+0000|2026-12-02T20:00:05+0000|None",
                "rc|sacct|0",
                "m|104",
            ]
        ),
    )

    # killed at its time limit, a run that had started
    assert timeout.is_failed()
    assert timeout.failure()["reason"] == "timeout"
    assert "TIMEOUT" in timeout.failure()["message"]
    assert timeout.failed_at() == arrow.get("2026-12-02T21:00:00+00:00")
    assert timeout.load_file("slurm.json")["ended"]["state"] == "TIMEOUT"

    # done, though its markers never came back
    assert completed.is_finished()

    # still waiting: why, and when Slurm expects to start it
    submission = waiting.load_file("slurm.json")
    assert submission["state"] == "PENDING"
    assert submission["reason"] == "QOSMaxJobsPerUserLimit"
    assert arrow.get(submission["expected_start"]) == arrow.get("2026-12-03T08:00:00Z")
    assert waiting.status_snapshot().is_pending
    assert "ended" not in submission

    # gone without a word: a job that died waiting no longer reads as waiting
    assert vanished.is_failed()
    assert vanished.failure()["reason"] == "error"
    assert not vanished.status_snapshot().is_pending

    assert memory.failure()["reason"] == "out_of_memory"

    # what ended is asked no more
    assert execution.on_status_query([timeout, completed, vanished, memory]) is None
    assert "102" in execution.on_status_query([waiting])


def test_a_run_requeued_by_slurm_reads_its_attempts_end_then_resumes(submitted):
    import arrow

    execution, (run,) = _runs(submitted, 1)
    run.update_status("started", timestamp=arrow.get("2026-12-02T20:00:00+00:00"))
    output = "\n".join(
        [
            "q|100|PENDING|BeginTime|2026-12-02T20:12:00+0000",
            SQUEUE_OK,
            "a|100|PREEMPTED|0:0|2026-12-02T20:00:00+0000|2026-12-02T20:10:00+0000|None",
            "a|100|PENDING|0:0|Unknown|Unknown|None",
            "rc|sacct|0",
        ]
    )
    assert "100" in execution.on_status_query([run])
    execution.on_status([run], output)
    assert run.failure()["reason"] == "preempted"
    assert run.load_file("slurm.json")["requeues"] == 1
    # the attempt's end is past: dispatched again, it waits to resume
    assert run.status_snapshot().state == "pending"
    assert not run.is_failed()
    assert run.is_pending()
    assert execution.on_status_query([run]).count("PENDING") == 0  # no sacct again

    # the next attempt continues the same run-record
    run.update_status("resumed")
    run.update_status("heartbeat")
    assert run.status_snapshot().state == "live"
    running = output.replace("q|100|PENDING|BeginTime", "q|100|RUNNING|None")
    execution.on_status([run], running)
    assert run.status_snapshot().state == "live"


def test_a_sync_without_a_working_squeue_concludes_nothing(submitted):
    execution, (run,) = _runs(submitted, 1)
    execution.on_status([run], "rc|squeue|1")
    assert run.status_snapshot().is_pending
    assert "checked_at" not in run.load_file("slurm.json")


def test_cancel_scancels_the_job_and_a_waiting_run_reads_cancelled(submitted):
    import subprocess

    from machinable import Transport

    sent = []

    class Cluster(Transport):
        def run(self, cmd, **kwargs):
            sent.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    execution, (run,) = _runs(submitted, 1)
    with Cluster():
        run.cancel()
    assert sent == [["scancel", "100"]]
    assert run.failure()["reason"] == "cancelled"
    assert not run.status_snapshot().is_pending
    assert os.path.exists(run.local_directory("cancelled"))


def test_sync_status_follows_the_runs_with_one_query(submitted, tmp_path):
    """`machinable sync --status`, against a fake Slurm on this machine."""
    import io
    import json as jsonlib
    from contextlib import redirect_stdout

    from machinable.cli import main

    bin = tmp_path / "bin"
    bin.mkdir()
    calls = tmp_path / "calls"
    (bin / "squeue").write_text(
        f"#!/bin/sh\necho \"squeue $*\" >> {calls}\n"
        "echo 'q|101|RUNNING|None|2026-12-02T20:00:00+0000'\n"
    )
    (bin / "sacct").write_text(
        f"#!/bin/sh\necho \"sacct $*\" >> {calls}\n"
        "echo '100|OUT_OF_MEMORY|0:125|2026-12-02T20:00:00+0000|"
        "2026-12-02T20:00:09+0000|None'\n"
    )
    for name in ("squeue", "sacct"):
        (bin / name).chmod(0o755)
    path = os.environ["PATH"]
    os.environ["PATH"] = f"{bin}:{path}"
    try:
        _, (memory, running) = _runs(submitted, 2)
        assert memory.load_file("dispatcher.json")["execution"][0] == "slurm"
        printed = io.StringIO()
        with redirect_stdout(printed):
            assert main(["sync", "--status", memory.uuid, running.interface.uuid]) == 0
    finally:
        os.environ["PATH"] = path

    assert len(calls.read_text().splitlines()) == 2  # one squeue, one sacct
    lines = [jsonlib.loads(line) for line in printed.getvalue().splitlines()]
    assert [line["id"] for line in lines] == [memory.uuid, running.uuid]
    assert lines[0]["state"] == "failed"
    assert memory.failure()["reason"] == "out_of_memory"
    assert running.load_file("slurm.json")["state"] == "RUNNING"


def test_a_sweep_is_one_array_job(tmp_path, monkeypatch):
    import subprocess
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ssh"))
    from ssh import Ssh

    sent = []

    class StubbedSsh(Ssh):
        def run(self, cmd, **kwargs):
            sent.append(list(cmd))
            stdout = "Submitted batch job 77" if cmd[0] == "sbatch" else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        def _rsync(self, source, destination, **kwargs):
            sent.append(["rsync", source, destination, *kwargs.get("options", [])])
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    project = os.path.dirname(__file__)
    monkeypatch.chdir(project)
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(project),
        StubbedSsh(
            {
                "host": "gpu.lan",
                "storage": "/scratch/me/storage",
                "directory": "/home/me/project",
            }
        ),
    ):
        execution = Execution.make(
            "slurm",
            {
                "confirm": False,
                "python": "/scratch/venv/bin/python",
                "requeue": True,
                "max_requeues": 2,
                "array_limit": 4,
            },
        )
        sweep = [SweepInterface({"seed_of_sweep": i}) for i in range(3)]
        for interface in sweep:
            execution.add(interface)
        execution.dispatch()
        submissions = [i.execution.load_file("slurm.json") for i in sweep]
        script = sweep[0].execution.load_file("slurm.sh")
        directories = [
            "/scratch/me/storage/"
            + os.path.relpath(i.execution.local_directory(), str(tmp_path / "storage"))
            for i in sweep
        ]

    commands = [cmd[0] for cmd in sent]
    # one look at the queue, one transfer, one submission
    assert commands == ["squeue", "rsync", "sbatch"]
    assert "--exclude=slurm.json" in sent[1]
    assert [s["job_id"] for s in submissions] == [77, 77, 77]
    assert [s["array_task_id"] for s in submissions] == [0, 1, 2]
    assert "#SBATCH --array=0-2%4" in script
    assert "#SBATCH --requeue" in script
    assert "#SBATCH --signal=B:USR1@120" in script
    assert 'case "$SLURM_ARRAY_TASK_ID" in' in script
    for directory in directories:
        assert f"exec >>{directory}/job.out 2>&1" in script
        assert f"{directory}/_dispatch.py" in script
    assert '"${SLURM_RESTART_COUNT:-0}" -lt 2' in script
    assert 'scontrol requeue "$SLURM_JOB_ID"' in script
    assert str(tmp_path) not in script


def test_the_environment_is_built_from_the_lock_in_a_short_job(tmp_path, monkeypatch):
    import subprocess
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ssh"))
    from ssh import Ssh

    sent = []

    class StubbedSsh(Ssh):
        def run(self, cmd, **kwargs):
            sent.append(list(cmd))
            stdout = f"Submitted batch job {len(sent)}" if cmd[0] == "sbatch" else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        def _rsync(self, source, destination, **kwargs):
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    project = os.path.dirname(__file__)
    monkeypatch.chdir(project)
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(project),
        StubbedSsh(
            {
                "host": "gpu.lan",
                "storage": "/scratch/me/storage",
                "directory": "/home/me/project",
            }
        ),
    ):
        component = SlurmInterface()
        execution = Execution.make(
            "slurm",
            {
                "confirm": False,
                "uv_sync": True,
                "preamble": "module load gcc",
                "default_resources": {"-p": "gpu", "-t": "2:00:00"},
            },
        )
        execution.add(component)
        execution.dispatch()
        run = component.execution
        environment = run.load_file("environment.sh")
        script = run.load_file("slurm.sh")
        submission = run.load_file("slurm.json")

    sbatches = [cmd for cmd in sent if cmd[0] == "sbatch"]
    # the environment first, on the cluster, then the run once it built
    assert sbatches[0][-1].endswith("/environment.sh")
    environment_job = submission["environment_job_id"]
    assert f"--dependency=afterok:{environment_job}" in sbatches[1]
    assert "--kill-on-invalid-dep=yes" in sbatches[1]
    assert submission["dependency"] == f"afterok:{environment_job}"

    assert "cd /home/me/project\nuv sync --frozen" in environment
    assert "module load gcc" in environment  # the preamble still applies
    assert "#SBATCH --time=0:20:00" in environment
    assert "#SBATCH --partition=gpu" in environment
    assert "/home/me/project/.venv/bin/python" in script
    assert "module load gcc" in script
    assert str(tmp_path) not in environment + script
    # nothing ran on the login node but Slurm's own commands
    assert {cmd[0] for cmd in sent} == {"squeue", "sbatch"}
