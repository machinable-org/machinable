"""SSH transport: run an execution on another machine."""

import base64
import io
import os
import posixpath
import shlex
import tarfile

from pydantic import BaseModel, ConfigDict

from machinable import Project, Storage, Transport
from machinable.transport import MARKER_FILES
from machinable.utils import random_str


class Ssh(Transport):
    """Reaches another machine over SSH."""

    class Config(BaseModel):
        model_config = ConfigDict(extra="forbid")

        host: str
        """``[user@]hostname`` as ssh would take it (including an ssh_config alias)."""

        storage: str | None = None
        """Storage root on the far side; mirrors the local one record for record."""

        directory: str | None = None
        """Project directory on the far side."""

        options: list[str] = [
            "-o",
            "BatchMode=yes",
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=60",
        ]
        """Passed to ssh."""

        rsync_options: list[str] = ["-a"]
        """Passed to rsync in both directions."""

    # -- addressing ---------------------------------------------------------

    def roots(self) -> list[tuple[str, str]]:
        """``(local, remote)`` directory pairs, longest local prefix first."""
        pairs = []
        if self.config.storage:
            pairs.append((os.path.abspath(Storage.get().root()), self.config.storage))
        if self.config.directory:
            pairs.append((os.path.abspath(Project.get().path()), self.config.directory))
        return sorted(pairs, key=lambda pair: -len(pair[0]))

    def path(self, local: str) -> str:
        """This machine's path as the far side sees it."""
        local = os.path.abspath(local)
        for base, remote in self.roots():
            if local == base:
                return remote
            if local.startswith(base + os.sep):
                relative = os.path.relpath(local, base).replace(os.sep, "/")
                return posixpath.join(remote, relative)
        raise ValueError(
            f"'{local}' is not under any directory {self} maps to the far side "
            f"({', '.join(base for base, _ in self.roots()) or 'none configured'}); "
            "set the transport's `storage` and `directory`."
        )

    def ssh_command(self) -> list[str]:
        """The ssh invocation prefix, without a remote command."""
        return ["ssh", *self.config.options, self.config.host]

    def run(self, cmd, **kwargs):
        """Run ``cmd`` on the far side."""
        remote = " ".join(shlex.quote(str(argument)) for argument in cmd)
        return super().run([*self.ssh_command(), remote], **kwargs)

    def push(self, local: str, remote: str | None = None, include=None) -> str:
        """Mirror a local directory to the far side."""
        remote = remote or self.path(local)
        self.run(["mkdir", "-p", remote], check=True)
        self._rsync(
            _as_directory(local),
            f"{self.config.host}:{_as_directory(remote)}",
            # a running job's markers are newer than the copies here; a
            # re-push (a resubmission, say) must not roll them back
            options=["--update", *_filter(include)],
        )
        return remote

    def push_many(self, directories, exclude=()) -> list[str]:
        """Mirror several local directories to the far side, one rsync per root.

        Files named in ``exclude`` stay here (a file only this side writes, which
        a later pull must not replace with a stale copy).
        """
        remotes = [self.path(local) for local in directories]
        for base, remote in self.roots():
            under = [
                os.path.relpath(os.path.abspath(local), base).replace(os.sep, "/")
                for local in directories
                if os.path.abspath(local).startswith(base + os.sep)
            ]
            directories = [
                local
                for local in directories
                if not os.path.abspath(local).startswith(base + os.sep)
            ]
            if not under:
                continue
            self._rsync(
                _as_directory(base),
                f"{self.config.host}:{_as_directory(remote)}",
                options=[
                    "--update",
                    *(f"--exclude={pattern}" for pattern in exclude),
                    "-r",
                    "--files-from=-",
                    # the destination root, made in the same connection
                    f"--rsync-path=mkdir -p {shlex.quote(remote)} && rsync",
                ],
                input="\n".join(under) + "\n",
            )
        for local in directories:  # a root itself, or a path no root covers
            self.push(local)
        return remotes

    def pull(self, remote: str, local: str, include=None) -> bool:
        """Mirror a directory back from the far side."""
        os.makedirs(local, exist_ok=True)
        result = self._rsync(
            f"{self.config.host}:{_as_directory(remote)}",
            _as_directory(local),
            options=_filter(include),
            check=False,
        )
        return result.returncode == 0

    def status(self, directories, command=None):
        """The marker files of ``directories`` and ``command``'s output, in one ssh.

        The far side runs ``command``, then packs the run directories' marker
        files (``*_at``, ``failure.json``, ``progress.json``) with ``tar`` as
        base64 after a separator line; nothing but a POSIX shell, ``find``,
        ``tar`` and ``base64`` runs there, and nothing stays running.
        """
        locals_by_remote = {self.path(local): local for local in directories}
        separator = f"@@machinable-markers-{random_str(12)}"
        names = " -o ".join(f"-name {shlex.quote(pattern)}" for pattern in MARKER_FILES)
        script = ""
        if command:
            script += f"(\n{command}\n)\n"
        script += f"echo '{separator}'\n"
        if locals_by_remote:
            quoted = " ".join(shlex.quote(remote) for remote in locals_by_remote)
            script += (
                f"find {quoted} -maxdepth 1 -type f \\( {names} \\) 2>/dev/null"
                " | tar -cf - -T - 2>/dev/null | base64\n"
            )
        result = self.run(["sh", "-c", script], check=False)
        output, _, packed = (result.stdout or "").partition(separator + "\n")
        if packed.strip():
            _unpack(packed, locals_by_remote)
        return output if command else None

    def _rsync(
        self, source: str, destination: str, *, options=None, check=True, **kwargs
    ):
        transport = " ".join(shlex.quote(part) for part in self.ssh_command()[:-1])
        return super().run(
            [
                "rsync",
                *self.config.rsync_options,
                *(options or []),
                "-e",
                transport,
                source,
                destination,
            ],
            check=check,
            **kwargs,
        )


def _unpack(packed: str, locals_by_remote: dict[str, str]) -> None:
    """Write the far side's marker files into their working copies.

    A file is written whole (a reader sees the old or the new one) and keeps
    the far side's time, as a pull would; ``failure.json`` lands before
    ``failed_at``, as the payload writes them.
    """
    try:
        archive = tarfile.open(fileobj=io.BytesIO(base64.b64decode(packed)))
    except (tarfile.TarError, ValueError):
        return
    with archive:
        members = [member for member in archive.getmembers() if member.isfile()]
        members.sort(key=lambda member: member.name.endswith("_at"))
        for member in members:
            remote = "/" + member.name.lstrip("/")
            local = locals_by_remote.get(posixpath.dirname(remote))
            if local is None:
                continue
            path = os.path.join(local, posixpath.basename(remote))
            data = archive.extractfile(member)
            if data is None:
                continue
            temporary = os.path.join(local, f".tmp-{random_str(12)}")
            with open(temporary, "wb") as f:
                f.write(data.read())
            os.utime(temporary, (member.mtime, member.mtime))
            os.replace(temporary, path)


def _filter(include) -> list[str]:
    """rsync arguments selecting only ``include``, or everything when empty."""
    if not include:
        return []
    options = []
    for pattern in include:
        options += ["--include", pattern]
    # recurse everywhere, take only the named files
    return ["--include", "*/", *options, "--exclude", "*"]


def _as_directory(path: str) -> str:
    """Trailing slash: rsync copies a directory's contents, not the directory."""
    return path if path.endswith("/") else path + "/"
