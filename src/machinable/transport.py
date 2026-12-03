"""Transports: where an execution's work happens."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
from typing import TYPE_CHECKING, cast

from machinable import notes
from machinable.interface import Interface
from machinable.notes import NOTES_FILE
from machinable.utils import random_str

if TYPE_CHECKING:
    from collections.abc import Sequence

    from machinable.execution import Execution, ExecutionStatus

STATUS_FILES = ("*_at", "failure.json", "progress.json", "output.log", "job.out")
# what a status sync of many runs brings home: no logs
MARKER_FILES = ("*_at", "failure.json", "progress.json")


class Transport(Interface):
    """Transports an interface execution."""

    kind = "Transport"
    default = None

    def path(self, local: str) -> str:
        """A local path as the far side will see it."""
        return os.path.abspath(local)

    def run(self, cmd: Sequence[str], **kwargs):
        """Run a command on the far side, returning a ``CompletedProcess``."""
        kwargs.setdefault("capture_output", True)
        kwargs.setdefault("text", True)
        return subprocess.run(cmd, **kwargs)  # noqa: S603

    def push(
        self,
        local: str,
        remote: str | None = None,
        include: Sequence[str] | None = None,
    ) -> str:
        """Copy a local directory to where the far side expects it."""
        return remote or self.path(local)

    def pull(
        self, remote: str, local: str, include: Sequence[str] | None = None
    ) -> bool:
        """Copy a directory back from the far side; ``True`` when it arrived."""
        return os.path.abspath(remote) == os.path.abspath(local)

    def push_many(
        self, directories: Sequence[str], exclude: Sequence[str] = ()
    ) -> list[str]:
        """Copy several local directories to the far side, at once if it can.

        Files named in ``exclude`` stay on this side.
        """
        return [self.push(local) for local in directories]

    def status(
        self, directories: Sequence[str], command: str | None = None
    ) -> str | None:
        """Bring home the marker files of ``directories`` and run ``command``.

        ``command`` is a POSIX shell script run on the far side; its standard
        output is returned (``None`` without one). A transport that reaches
        another machine does both in one connection.
        """
        output = None
        if command:
            output = self.run(["sh", "-c", command], check=False).stdout
        for local in directories:
            remote = self.path(local)
            if os.path.abspath(remote) != os.path.abspath(local):
                self.pull(remote, local, include=MARKER_FILES)
        return output

    def sync_status(self, runs: Sequence[Execution]) -> list[ExecutionStatus]:
        """Bring home the status of many runs on the far side in one go.

        The marker files of every run (``*_at``, ``failure.json``,
        ``progress.json``) arrive together, and each run's dispatching
        execution (``dispatcher.json``, a scheduler that follows its jobs) asks
        its queue in the same round trip: its
        :meth:`~machinable.Execution.on_status_query` runs there and
        :meth:`~machinable.Execution.on_status` reads the answer here, to write
        what the queue says into the working copies. Returns the runs'
        statuses, in order.
        """
        runs = list(runs)
        followers: dict[str, tuple[Execution, list[Execution]]] = {}
        for run in runs:
            dispatcher = run.dispatcher()
            if dispatcher is None:
                continue
            key = json.dumps([dispatcher.module, dispatcher.version()], default=str)
            followers.setdefault(key, (dispatcher, []))[1].append(run)

        separator = f"@@machinable-status-{random_str(12)}"
        queries = []
        with contextlib.ExitStack() as stack:
            if Transport.get() is not self:
                stack.enter_context(self)
            for dispatcher, followed in followers.values():
                query = dispatcher.on_status_query(followed)
                if query:
                    queries.append((dispatcher, followed, query))
            command = "\n".join(
                f"echo '{separator} {i}'\n(\n{query}\n)"
                for i, (_, _, query) in enumerate(queries)
            )
            output = self.status(
                [run.local_directory() for run in runs], command or None
            )
            answers = _split(output or "", separator)
            for i, (dispatcher, followed, _) in enumerate(queries):
                if i in answers:
                    dispatcher.on_status(followed, answers[i])
        statuses = []
        for run in runs:
            _write_through_updated_at(run)
            statuses.append(run.status_snapshot())
        return statuses

    def sync(self, record: Interface, *, status_only: bool = False) -> bool:
        """Bring the far side's copy of ``record``'s directory home."""
        local = record.local_directory()
        remote = self.path(local)
        if os.path.abspath(remote) == os.path.abspath(local):
            return True
        # a pull may copy the far side's notes over these: keep the union
        mine = _read(os.path.join(local, NOTES_FILE))
        arrived = self.pull(
            remote, local, include=STATUS_FILES if status_only else None
        )
        if mine is not None:
            path = os.path.join(local, NOTES_FILE)
            theirs = _read(path)
            merged = notes.merge(mine, theirs)
            if merged != theirs:
                _write(path, merged)
        if arrived:
            _write_through_updated_at(record)
        return arrived

    def wait(
        self,
        record: Interface,
        *,
        interval: float | None = None,
        timeout: float | None = None,
        status_only: bool = True,
    ):
        """Sync until ``record``'s latest run reaches a terminal state."""
        from machinable.execution import HEARTBEAT_INTERVAL, ExecutionStatus

        if interval is None:
            interval = HEARTBEAT_INTERVAL
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self.sync(record, status_only=status_only)
            run = record.execution if record.is_mounted() else None
            status = run.status_snapshot() if run is not None else ExecutionStatus()
            if status.is_finished or status.is_incomplete:
                return status
            if deadline is not None and time.monotonic() >= deadline:
                return status
            time.sleep(interval)


def _split(output: str, separator: str) -> dict[int, str]:
    """The answers of each query in ``output``, by their position."""
    answers: dict[int, list[str]] = {}
    current = None
    for line in output.splitlines():
        if line.startswith(separator + " "):
            try:
                current = int(line[len(separator) + 1 :])
            except ValueError:
                current = None
                continue
            answers[current] = []
        elif current is not None:
            answers[current].append(line)
    return {i: "\n".join(lines) for i, lines in answers.items()}


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _write(path: str, data: bytes) -> None:
    """Write ``path`` whole: a reader sees the old file or the new one."""
    temporary = os.path.join(os.path.dirname(path), f".tmp-{random_str(12)}")
    with open(temporary, "wb") as f:
        f.write(data)
    os.replace(temporary, path)


def _write_through_updated_at(record: Interface) -> None:
    """Point the index at the ``updated_at`` the far side wrote."""
    from machinable.format import read_updated_at_ns
    from machinable.index import Index

    index = Index.get()
    records = [record]
    with contextlib.suppress(Exception):
        records += [run for run in record.executions if run.uuid is not None]
    for item in records:
        with contextlib.suppress(Exception):
            updated_at_ns = read_updated_at_ns(item.local_directory())
            if updated_at_ns is not None:
                index.set_updated_at(cast(str, item.uuid), updated_at_ns)
