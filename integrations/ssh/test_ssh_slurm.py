"""The `ssh` transport against a real Slurm, in a container.

The unit tests assert what the submission *builds*; this one submits it. A
single-node Slurm reachable over SSH stands in for the cluster, so the
generated script is actually accepted by `sbatch`, the payload actually
imports on the far side, and the run's markers and results actually come back.

Requires docker. Skipped when it is unavailable; the image is built on first
use, and again when `integrations/ssh/docker` changes:

    docker build -t machinable-slurm:test integrations/ssh/docker

The cluster keeps accounting (slurmdbd), so `sacct` says how a job ended; a job
in partition `urgent` preempts and requeues one in `development`; and, with no
cgroups in a container, memory is enforced by the accounting poll
(`OverMemoryKill`), which Slurm records as FAILED rather than OUT_OF_MEMORY.

Connections to the cluster over a run are bounded: a dispatch of any number of
runs is one `squeue`, one `rsync` and one `sbatch` per job (an array is one
job; the environment job one more); a status sync of any number of runs is one
`ssh`; a cancel is a `scancel` and the marker's push (`mkdir`, `rsync`).
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import redirect_stdout

import pytest

from machinable import Execution, Index, Interface, Project, Storage
from machinable import transport as transport_module

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "slurm"))
from ssh import Ssh  # noqa: E402

IMAGE = "machinable-slurm:test"
CONTAINER = "machinable-slurm-test"
DOCKER_DIR = os.path.join(os.path.dirname(__file__), "docker")
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode
    != 0,
    reason="requires a usable docker",
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(*args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, **kwargs)


def _docker_digest() -> str:
    """The image's recipe, so a changed one is built again."""
    digest = hashlib.sha256()
    for name in sorted(os.listdir(DOCKER_DIR)):
        digest.update(name.encode())
        with open(os.path.join(DOCKER_DIR, name), "rb") as f:
            digest.update(f.read())
    return digest.hexdigest()[:16]


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    """A single-node Slurm reachable over SSH, and a transport pointed at it."""
    keys = tmp_path_factory.mktemp("ssh")
    key = str(keys / "id_ed25519")
    _run("ssh-keygen", "-t", "ed25519", "-N", "", "-f", key, "-q", check=True)

    digest = _docker_digest()
    label = _run(
        "docker",
        "image",
        "inspect",
        "-f",
        '{{ index .Config.Labels "machinable.docker" }}',
        IMAGE,
    )
    if label.returncode != 0 or label.stdout.strip() != digest:
        build = _run(
            "docker",
            "build",
            "-t",
            IMAGE,
            "--label",
            f"machinable.docker={digest}",
            DOCKER_DIR,
            timeout=1800,
        )
        if build.returncode != 0:
            pytest.skip(f"could not build {IMAGE}: {build.stderr[-500:]}")

    port = _free_port()
    _run("docker", "rm", "-f", CONTAINER)
    started = _run(
        "docker",
        "run",
        "-d",
        "--name",
        CONTAINER,
        "--hostname",
        "machinable-slurm",
        "-p",
        f"{port}:22",
        "-e",
        f"SSH_PUBKEY={open(key + '.pub').read().strip()}",
        "-v",
        f"{REPO}:/machinable:ro",
        IMAGE,
    )
    if started.returncode != 0:
        pytest.skip(f"could not start {CONTAINER}: {started.stderr[-500:]}")

    transport = Ssh(
        {
            "host": "root@127.0.0.1",
            "directory": "/root/project",
            "storage": "/root/storage",
            "options": [
                "-p",
                str(port),
                "-i",
                key,
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "BatchMode=yes",
                "-o",
                "LogLevel=ERROR",
            ],
        }
    )

    try:
        deadline = time.time() + 120
        while time.time() < deadline:
            probe = transport.run(["sinfo", "-h", "-o", "%T"], check=False)
            if probe.returncode == 0 and set(probe.stdout.split()) == {"idle"}:
                break
            time.sleep(2)
        else:
            logs = _run("docker", "logs", CONTAINER)
            pytest.skip(f"cluster did not come up: {logs.stdout[-500:]}")
        yield transport
    finally:
        _run("docker", "rm", "-f", CONTAINER)


def test_dispatch_runs_on_the_cluster_and_the_results_come_back(
    cluster, tmp_path, monkeypatch
):
    """Submit from here, run there, read the record here."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "payload.py").write_text(
        "from machinable import Interface\n\n\n"
        "class Payload(Interface):\n"
        "    def __call__(self):\n"
        "        import socket\n"
        '        print("running on", socket.gethostname())\n'
        '        self.save_file("result.json", {"host": socket.gethostname()})\n'
    )
    monkeypatch.chdir(project)

    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(str(project)),
        cluster,
    ):
        cluster.push(str(project), "/root/project")

        interface = Interface.make("payload")
        execution = Execution.make(
            "slurm",
            {
                "confirm": False,
                "python": "/opt/venv/bin/python3",
                "mpi": None,
            },
        )
        execution.add(interface)
        execution.dispatch()

        run = interface.execution

        assert run.status_snapshot().is_pending
        assert run.load_file("slurm.json")["job_id"] > 0

        status = cluster.wait(interface, interval=2, timeout=180)
        assert status.is_finished, (
            f"run did not finish; job.out: {run.load_file('job.out', '')!r}"
        )
        assert status.is_started and not status.is_pending

        assert "running on machinable-slurm" in (run.output() or "")
        assert interface.load_file("result.json") is None

        cluster.sync(interface)
        assert interface.load_file("result.json") == {"host": "machinable-slurm"}


def test_cancel_reaches_a_run_on_the_cluster(cluster, tmp_path, monkeypatch):
    """The cancel marker has to land where the payload reads it, not here."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "slow.py").write_text(
        "from machinable import Interface\n\n\n"
        "class Slow(Interface):\n"
        "    def __call__(self):\n"
        "        import time\n"
        '        print("started", flush=True)\n'
        "        for _ in range(1800):\n"
        "            time.sleep(0.1)\n"
        '        self.save_file("finished.json", {"ok": True})\n'
    )
    monkeypatch.chdir(project)

    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(str(project)),
        cluster,
    ):
        cluster.push(str(project), "/root/project")

        interface = Interface.make("slow")
        execution = Execution.make(
            "slurm",
            {"confirm": False, "python": "/opt/venv/bin/python3", "mpi": None},
        )
        execution.add(interface)
        execution.dispatch()
        run = interface.execution

        deadline = time.time() + 120
        while time.time() < deadline:
            cluster.sync(interface, status_only=True)
            if run.status_snapshot().is_started:
                break
            time.sleep(2)
        assert run.status_snapshot().is_started, "payload never started"

        run.cancel()

        listing = cluster.run(["ls", cluster.path(run.local_directory())], check=False)
        assert "cancelled" in listing.stdout, listing.stdout

        status = cluster.wait(interface, interval=2, timeout=120)
        assert status.is_finished or status.is_incomplete, status
        assert interface.load_file("finished.json") is None


# -- following what was submitted ---------------------------------------------


@contextlib.contextmanager
def _connections(monkeypatch):
    """Every ssh and rsync the transport starts, in order."""
    started = []
    run = transport_module.subprocess.run

    def counting(cmd, *args, **kwargs):
        if cmd and cmd[0] in ("ssh", "rsync"):
            started.append(cmd[0])
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(transport_module.subprocess, "run", counting)
    try:
        yield started
    finally:
        monkeypatch.setattr(transport_module.subprocess, "run", run)


@contextlib.contextmanager
def _project(cluster, tmp_path, monkeypatch, modules):
    project = tmp_path / "project"
    project.mkdir()
    for name, source in modules.items():
        (project / f"{name}.py").write_text(source)
    monkeypatch.chdir(project)
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(str(project)),
        cluster,
    ):
        cluster.push(str(project), "/root/project")
        yield project


def _slurm(**config):
    return Execution.make(
        "slurm",
        {"confirm": False, "python": "/opt/venv/bin/python3", "mpi": None, **config},
    )


def _follow(cluster, runs, until, timeout=240, interval=2, each=None):
    """Status syncs, one connection each, until ``until(statuses)``."""
    deadline = time.time() + timeout
    while True:
        statuses = cluster.sync_status(runs)
        if each is not None:
            each(statuses)
        if until(statuses) or time.time() > deadline:
            return statuses
        time.sleep(interval)


def _speed_up_requeue(cluster, run):
    """A requeued job waits about two minutes to begin again; not here."""
    submission = run.load_file("slurm.json") or {}
    if submission.get("state") == "PENDING" and submission.get("reason") == "BeginTime":
        cluster.run(
            ["scontrol", "update", f"JobId={submission['job_id']}", "StartTime=now"],
            check=False,
        )


def _job_out(run):
    return run.load_file("job.out", "") or ""


COUNTER = """from machinable import Interface
from pydantic import BaseModel


class Counter(Interface):
    class Config(BaseModel):
        steps: int = 3
        pause: float = 0.2
        memory: int = 0
        fail: bool = False

    def __call__(self):
        import time

        if self.config.memory:
            hog = b"x" * (self.config.memory * 1024 * 1024)  # noqa: F841
            time.sleep(10)
        if self.config.fail:
            raise ValueError("as asked")
        state = self.load_file(
            "checkpoint.json", {"step": 0, "starts": [], "resumed": []}
        )
        state["starts"].append(state["step"])
        # the payload sees its own run-record, here on the far side without an index
        state["resumed"].append(self.execution.is_resumed())
        self.save_file("checkpoint.json", state, atomic=True)
        print("starting at", state["step"], flush=True)
        while state["step"] < self.config.steps:
            time.sleep(self.config.pause)
            state["step"] += 1
            self.save_file("checkpoint.json", state, atomic=True)
            self.progress(state["step"] / self.config.steps, "count")
        self.save_file("result.json", state)
"""


def test_a_run_is_followed_to_done_in_one_connection_per_sync(
    cluster, tmp_path, monkeypatch
):
    from machinable.cli import main

    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        interface = Interface.make("counter", {"steps": 3})
        execution = _slurm()
        execution.add(interface)
        with _connections(monkeypatch) as started:
            execution.dispatch()
        assert started == ["ssh", "rsync", "ssh"]  # squeue, stage, sbatch
        run = interface.execution
        assert run.load_file("dispatcher.json")["execution"][0] == "slurm"

        syncs = []

        def one_connection_each(_):
            syncs.append(1)

        with _connections(monkeypatch) as started:
            statuses = _follow(
                cluster,
                [run],
                lambda statuses: (
                    statuses[0].is_finished
                    and (run.load_file("slurm.json") or {}).get("ended")
                ),
                each=one_connection_each,
            )
            assert started == ["ssh"] * len(syncs)
        assert statuses[0].is_finished, _job_out(run)
        submission = run.load_file("slurm.json")
        assert submission["ended"]["state"] == "COMPLETED"
        assert submission["state"] == "COMPLETED"
        assert run.load_progress()["fraction"] == 1.0

        # the one-shot command does the same, and ends by itself
        printed = io.StringIO()
        with _connections(monkeypatch) as started, redirect_stdout(printed):
            assert main(["sync", "--status", interface.uuid]) == 0
        assert started == ["ssh"]
        answer = json.loads(printed.getvalue().splitlines()[-1])
        assert answer == {"id": run.uuid, "record": interface.uuid, "state": "finished"}


def test_a_job_cancelled_while_waiting_reads_cancelled(cluster, tmp_path, monkeypatch):
    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        interface = Interface.make("counter")
        execution = Execution.make(
            "slurm",
            {"confirm": False, "python": "/opt/venv/bin/python3", "mpi": None},
            resources={"--begin": "now+1hour"},
        )
        execution.add(interface)
        execution.dispatch()
        run = interface.execution

        (status,) = cluster.sync_status([run])
        assert status.is_pending
        submission = run.load_file("slurm.json")
        assert submission["state"] == "PENDING"
        assert submission["reason"] == "BeginTime"
        assert submission["expected_start"] is not None

        with _connections(monkeypatch) as started:
            run.cancel()
        assert started == ["ssh", "ssh", "rsync"]  # scancel, the marker's push
        assert run.failure()["reason"] == "cancelled"
        assert not run.status_snapshot().is_pending

        queue = cluster.run(["squeue", "-h", "-j", str(submission["job_id"])])
        assert queue.stdout.strip() == ""

        _follow(
            cluster,
            [run],
            lambda _: (run.load_file("slurm.json") or {}).get("ended"),
            timeout=60,
        )
        assert run.load_file("slurm.json")["ended"]["state"] == "CANCELLED"
        assert run.status_snapshot().state == "failed"


def test_a_run_killed_at_its_time_limit_requeues_and_resumes_from_its_checkpoint(
    cluster, tmp_path, monkeypatch
):
    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        interface = Interface.make("counter", {"steps": 25, "pause": 1.0})
        execution = Execution.make(
            "slurm",
            {
                "confirm": False,
                "python": "/opt/venv/bin/python3",
                "mpi": None,
                "requeue": True,
                # Slurm may signal up to a minute early: the first attempt is
                # cut within seconds of its start, the second runs it out
                "requeue_signal": 50,
                "max_requeues": 1,
            },
            resources={"--time": "1"},
        )
        execution.add(interface)
        execution.dispatch()
        run = interface.execution

        seen = set()

        def watch(statuses):
            if statuses[0].is_started:
                seen.add(statuses[0].state)
            if run.failure():
                seen.add(run.failure()["reason"])
            _speed_up_requeue(cluster, run)

        statuses = _follow(
            cluster, [run], lambda s: s[0].is_finished, timeout=300, each=watch
        )
        assert statuses[0].is_finished, _job_out(run)
        cluster.sync(interface)
        result = interface.load_file("result.json")
        assert result["step"] == 25
        assert len(result["starts"]) == 2 and result["starts"][1] > 0, result
        assert result["resumed"] == [False, True], result
        assert run.is_resumed()
        # the attempt cut at the time limit ended `timeout`, then the run waited
        # to resume as pending (dispatched again), never as died
        assert "timeout" in seen and "pending" in seen, seen
        assert "died" not in seen, seen
        assert run.failure()["reason"] == "timeout"  # the attempt's, superseded
        assert not run.is_failed()


def test_a_preempted_run_requeues_and_resumes(cluster, tmp_path, monkeypatch):
    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        interface = Interface.make("counter", {"steps": 20, "pause": 1.0})
        execution = Execution.make(
            "slurm",
            {"confirm": False, "python": "/opt/venv/bin/python3", "mpi": None},
            resources={"--cpus-per-task": "2"},
        )
        execution.add(interface)
        execution.dispatch()
        run = interface.execution

        _follow(cluster, [run], lambda s: s[0].is_started and run.load_progress())
        cluster.run(
            ["sbatch", "-p", "urgent", "-c", "2", "--wrap", "sleep 3"], check=True
        )

        seen = set()

        def watch(statuses):
            seen.add(statuses[0].state)
            if run.failure():
                seen.add(run.failure()["reason"])
            _speed_up_requeue(cluster, run)

        statuses = _follow(
            cluster, [run], lambda s: s[0].is_finished, timeout=300, each=watch
        )
        assert statuses[0].is_finished, _job_out(run)
        assert "preempted" in seen and "pending" in seen, seen
        assert run.is_resumed()
        assert run.load_file("slurm.json")["requeues"] >= 1
        cluster.sync(interface)
        result = interface.load_file("result.json")
        assert len(result["starts"]) == 2 and result["resumed"] == [False, True], result


def test_a_sweep_is_one_array_job(cluster, tmp_path, monkeypatch):
    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        # records of other tests share the cluster's storage: a sweep of its own
        sweep = [
            Interface.make("counter", {"steps": i + 1, "pause": 0.1}) for i in range(3)
        ]
        execution = _slurm()
        for interface in sweep:
            execution.add(interface)
        with _connections(monkeypatch) as started:
            execution.dispatch()
        assert started == ["ssh", "rsync", "ssh"]  # one sbatch for all three
        runs = [interface.execution for interface in sweep]
        submissions = [run.load_file("slurm.json") for run in runs]
        assert len({s["job_id"] for s in submissions}) == 1
        assert [s["array_task_id"] for s in submissions] == [0, 1, 2]

        statuses = _follow(cluster, runs, lambda s: all(x.is_finished for x in s))
        assert all(status.is_finished for status in statuses), [
            _job_out(run) for run in runs
        ]
        for i, (interface, run) in enumerate(zip(sweep, runs, strict=True)):
            cluster.sync(interface)
            assert "starting at 0" in _job_out(run)  # each task its own job.out
            assert interface.load_file("result.json")["step"] == i + 1


def test_a_job_that_fails_before_its_payload_reads_failed(
    cluster, tmp_path, monkeypatch
):
    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        interface = Interface.make("counter")
        execution = _slurm(python="/nowhere/python3")
        execution.add(interface)
        execution.dispatch()
        run = interface.execution

        _follow(
            cluster,
            [run],
            lambda _: (run.load_file("slurm.json") or {}).get("ended"),
            timeout=120,
        )
        assert run.is_failed()
        failure = run.failure()
        assert failure["reason"] == "error"
        assert "FAILED" in failure["message"]
        assert not run.status_snapshot().is_pending


def test_a_job_killed_for_its_memory_reads_out_of_memory(
    cluster, tmp_path, monkeypatch
):
    with _project(cluster, tmp_path, monkeypatch, {"counter": COUNTER}):
        interface = Interface.make("counter", {"memory": 600})
        execution = Execution.make(
            "slurm",
            {"confirm": False, "python": "/opt/venv/bin/python3", "mpi": None},
            resources={"--mem": "300M"},
        )
        execution.add(interface)
        execution.dispatch()
        run = interface.execution

        _follow(
            cluster,
            [run],
            lambda _: (run.load_file("slurm.json") or {}).get("ended"),
            timeout=120,
        )
        assert run.failure()["reason"] == "out_of_memory", (
            run.failure(),
            _job_out(run),
        )
        assert run.status_snapshot().state == "failed"


def test_the_environment_is_built_from_the_lock_on_the_cluster(
    cluster, tmp_path, monkeypatch
):
    payload = """from machinable import Interface


class Where(Interface):
    def __call__(self):
        import sys

        self.save_file("python.json", {"executable": sys.executable})
"""
    with _project(cluster, tmp_path, monkeypatch, {"where": payload}) as project:
        (project / "pyproject.toml").write_text(
            '[project]\nname = "sweep"\nversion = "0"\n'
            'requires-python = ">=3.11"\ndependencies = []\n'
        )
        locked = _run("uv", "lock", "--offline", cwd=str(project))
        assert locked.returncode == 0, locked.stderr
        cluster.push(str(project), "/root/project")
        before = cluster.run(["test", "-e", "/root/project/.venv"], check=False)
        assert before.returncode != 0

        interface = Interface.make("where")
        execution = Execution.make(
            "slurm",
            {
                "confirm": False,
                "mpi": None,
                "uv_sync": True,
                # machinable's own requirements are the image's, here
                "preamble": "export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never\n"
                "export PYTHONPATH=/machinable/src:"
                "$(echo /opt/venv/lib/python3*/site-packages)",
            },
        )
        execution.add(interface)
        with _connections(monkeypatch) as started:
            execution.dispatch()
        # squeue, stage, the environment's sbatch, the run's sbatch
        assert started == ["ssh", "rsync", "ssh", "ssh"]
        run = interface.execution
        submission = run.load_file("slurm.json")
        assert submission["environment_job_id"]

        statuses = _follow(cluster, [run], lambda s: s[0].is_finished or s[0].is_failed)
        assert statuses[0].is_finished, (
            _job_out(run),
            cluster.run(
                ["cat", cluster.path(run.local_directory("environment.out"))],
                check=False,
            ).stdout,
        )
        cluster.sync(interface)
        assert interface.load_file("python.json")["executable"] == (
            "/root/project/.venv/bin/python"
        )
