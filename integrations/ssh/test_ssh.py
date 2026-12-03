"""Ssh transport: addressing and command construction, without a network."""

import os
import subprocess

import pytest

from machinable import Index, Project, Storage

from ssh import Ssh


@pytest.fixture()
def connected(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with (
        Storage(str(tmp_path / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(str(project)),
    ):
        yield tmp_path


def _transport():
    return Ssh(
        {
            "host": "gpu.lan",
            "storage": "/scratch/me/storage",
            "directory": "/home/me/project",
        }
    )


def test_path_swaps_roots(connected):
    transport = _transport()

    record = os.path.join(str(connected / "storage"), "abc", "def")
    assert transport.path(record) == "/scratch/me/storage/abc/def"
    assert transport.path(str(connected / "storage")) == "/scratch/me/storage"
    assert transport.path(str(connected / "project" / "a.py")) == "/home/me/project/a.py"


def test_unmapped_paths_raise_rather_than_pass_through(connected):
    transport = _transport()

    with pytest.raises(ValueError, match="not under any directory"):
        transport.path("/somewhere/else")

    bare = Ssh({"host": "gpu.lan"})
    with pytest.raises(ValueError, match="none configured"):
        bare.path(str(connected / "storage"))


def test_a_longer_root_wins(tmp_path):
    project = tmp_path / "project"
    (project / "storage").mkdir(parents=True)
    with (
        Storage(str(project / "storage")),
        Index({"database": str(tmp_path / "index.sqlite")}),
        Project(str(project)),
    ):
        transport = Ssh(
            {
                "host": "gpu.lan",
                "storage": "/scratch/me/storage",
                "directory": "/home/me/project",
            }
        )
        assert transport.path(str(project / "storage" / "abc")) == (
            "/scratch/me/storage/abc"
        )
        assert transport.path(str(project / "run.py")) == "/home/me/project/run.py"


def test_run_sends_one_quoted_remote_command(connected, monkeypatch):
    from machinable import transport as transport_module

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(transport_module.subprocess, "run", fake_run)

    _transport().run(["squeue", "--name", "a name", "--format=%i"])

    assert seen[0][0] == "ssh"
    assert "BatchMode=yes" in seen[0]
    assert seen[0][-2] == "gpu.lan"
    assert seen[0][-1] == "squeue --name 'a name' --format=%i"


def test_push_creates_the_destination_then_mirrors(connected, monkeypatch):
    from machinable import transport as transport_module

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(transport_module.subprocess, "run", fake_run)

    local = str(connected / "storage" / "abc")
    remote = _transport().push(local)
    assert remote == "/scratch/me/storage/abc"

    assert seen[0][-1] == "mkdir -p /scratch/me/storage/abc"
    rsync = seen[1]
    assert rsync[0] == "rsync"
    assert "--update" in rsync
    assert "--delete" not in rsync
    assert rsync[-2] == local + "/"
    assert rsync[-1] == "gpu.lan:/scratch/me/storage/abc/"
    assert rsync[rsync.index("-e") + 1].startswith("ssh ")


def test_pull_narrows_to_the_status_files(connected, monkeypatch):
    from machinable import transport as transport_module
    from machinable.transport import STATUS_FILES

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(transport_module.subprocess, "run", fake_run)

    local = str(connected / "storage" / "abc")
    assert _transport().pull("/scratch/me/storage/abc", local, include=STATUS_FILES)

    rsync = seen[0]
    assert rsync[rsync.index("--include") + 1] == "*/"
    assert rsync[rsync.index("--exclude") + 1] == "*"
    for pattern in STATUS_FILES:
        assert pattern in rsync
    assert "--update" not in rsync
    assert "--delete" not in rsync
    assert rsync[-2] == "gpu.lan:/scratch/me/storage/abc/"
    assert rsync[-1] == local + "/"


def test_push_keeps_update_so_a_repush_cannot_roll_markers_back(connected, monkeypatch):
    from machinable import transport as transport_module

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(transport_module.subprocess, "run", fake_run)

    _transport().push(str(connected / "storage" / "abc"))

    rsync = next(cmd for cmd in seen if cmd[0] == "rsync")
    assert "--update" in rsync
    assert "--delete" not in rsync


def test_status_brings_markers_and_an_answer_in_one_connection(connected, monkeypatch):
    import base64
    import io
    import re
    import tarfile

    from machinable import transport as transport_module

    seen = []

    def packed(files):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = 1_700_000_000
                archive.addfile(info, io.BytesIO(data))
        return base64.encodebytes(buffer.getvalue()).decode()

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        separator = re.search(r"@@machinable-markers-\w+", cmd[-1]).group(0)
        stdout = "q|1|RUNNING\n" + separator + "\n"
        stdout += packed(
            {
                "scratch/me/storage/abc/started_at": b"2026-12-02T10:00:00+00:00",
                "scratch/me/storage/abc/failure.json": b'{"reason": "error"}',
                "scratch/me/storage/abc/failed_at": b"2026-12-02T10:01:00+00:00",
                "scratch/me/storage/xyz/started_at": b"not asked for",
            }
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(transport_module.subprocess, "run", fake_run)

    local = connected / "storage" / "abc"
    local.mkdir(parents=True)
    output = _transport().status([str(local)], "squeue -h")

    assert len(seen) == 1, "one connection"
    assert seen[0][0] == "ssh"
    remote = seen[0][-1]
    assert "squeue -h" in remote
    assert "/scratch/me/storage/abc" in remote
    assert "base64" in remote
    assert output.strip() == "q|1|RUNNING"
    assert (local / "started_at").read_text() == "2026-12-02T10:00:00+00:00"
    assert (local / "failed_at").read_text() == "2026-12-02T10:01:00+00:00"
    assert os.path.getmtime(local / "failed_at") == 1_700_000_000
    assert not (connected / "storage" / "xyz").exists()


def test_push_many_is_one_transfer_that_makes_its_destination(connected, monkeypatch):
    from machinable import transport as transport_module

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append((list(cmd), kwargs.get("input")))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(transport_module.subprocess, "run", fake_run)

    storage = connected / "storage"
    remotes = _transport().push_many(
        [str(storage / "a" / "b"), str(storage / "c")], exclude=["slurm.json"]
    )

    assert remotes == ["/scratch/me/storage/a/b", "/scratch/me/storage/c"]
    assert len(seen) == 1
    rsync, listed = seen[0]
    assert rsync[0] == "rsync"
    assert "--update" in rsync
    assert "--exclude=slurm.json" in rsync
    assert "--files-from=-" in rsync
    assert "--rsync-path=mkdir -p /scratch/me/storage && rsync" in rsync
    assert rsync[-2:] == [str(storage) + "/", "gpu.lan:/scratch/me/storage/"]
    assert listed.split() == ["a/b", "c"]
