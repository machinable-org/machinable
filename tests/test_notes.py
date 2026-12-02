"""Notes: an append-only log any machine or implementation may add to."""

import json
import os
import shutil

import pytest

from machinable import Index, Interface, Project, Transport, get
from machinable.format import read_updated_at_ns
from machinable.notes import NOTES_FILE, merge, note_line, parse
from tests.memory_storage import BUCKETS, MemoryStorage


class Subject(Interface):
    pass


def encode(note: dict) -> bytes:
    return (json.dumps(note, sort_keys=True) + "\n").encode()


def test_notes_are_appended_and_read_by_time(tmp_storage):
    subject = get(Subject).materialize()
    before = read_updated_at_ns(subject.local_directory())

    first = subject.note("Try a larger rate.", "direction", to="agent:lab")
    assert first["author"] == Project.get().username
    assert first["to"] == "agent:lab"
    assert read_updated_at_ns(subject.local_directory()) > before
    subject.note("Holds.", "decision", author="ada")
    # appended by hand, as any implementation may, dated earlier
    with open(subject.local_directory(NOTES_FILE), "ab") as f:
        f.write(
            encode(note_line("Earlier.", author="bea", at="2020-01-01T00:00:00+00:00"))
        )
        f.write(b'{"torn')

    assert [n["text"] for n in subject.notes()] == [
        "Earlier.",
        "Try a larger rate.",
        "Holds.",
    ]
    assert [n["author"] for n in subject.notes("decision")] == ["ada"]
    # found again from the record
    again = Interface.find_by_id(subject.uuid)
    assert len(again.notes()) == 3


def test_a_note_is_validated(tmp_storage):
    subject = get(Subject)
    with pytest.raises(RuntimeError):
        subject.note("not materialized")
    assert subject.notes() == []
    subject.materialize()
    with pytest.raises(ValueError):
        subject.note("x", "verdict")
    with pytest.raises(ValueError):
        subject.note("")
    with pytest.raises(ValueError):
        subject.note("x", to="")
    assert subject.notes() == []


def test_a_note_carries_the_writers_own_fields(tmp_storage):
    subject = get(Subject).materialize()
    written = subject.note("Holds.", "decision", outcome="holds", basis=["r1"])
    assert written["outcome"] == "holds" and written["basis"] == ["r1"]
    (read,) = subject.notes("decision")
    assert read["outcome"] == "holds" and read["basis"] == ["r1"]
    with pytest.raises(ValueError, match="own fields"):
        subject.note("x", at="2020-01-01T00:00:00+00:00")
    with pytest.raises(ValueError, match="JSON"):
        subject.note("x", basis=object())
    assert len(subject.notes()) == 1


def test_merge_is_a_union_that_keeps_lines():
    a = encode(note_line("a", author="x", at="2026-01-01T00:00:00+00:00"))
    b = encode(note_line("b", author="y", at="2026-01-01T00:00:01+00:00"))
    foreign = b'{"text":"c","kind":"note","author":"z","at":"2026-01-01T00:00:02Z"}\n'
    merged = merge(a + foreign, b + a)
    assert merged == a + foreign + b
    # nothing new: unchanged, byte for byte
    assert merge(merged, a) == merged
    assert [n["text"] for n in parse(merge(b, merged))] == ["b", "a", "c"]


@pytest.fixture()
def bucket(tmp_path, request):
    url = f"mem://{request.node.name}/lab"
    BUCKETS.pop(url, None)
    project = tmp_path / "project"
    shutil.copytree(
        "tests/samples/project", project, ignore=shutil.ignore_patterns("storage")
    )

    def machine(name: str):
        import contextlib

        stack = contextlib.ExitStack()
        stack.enter_context(Project(str(project)))
        storage = stack.enter_context(
            MemoryStorage({"url": url, "directory": str(tmp_path / name)})
        )
        stack.enter_context(Index({"database": str(tmp_path / f"{name}.sqlite")}))
        return stack, storage

    yield machine
    BUCKETS.pop(url, None)


def test_notes_from_two_machines_meet_in_the_home(bucket):
    stack, _ = bucket("a")
    with stack:
        subject = get(Subject).materialize()
        uuid = subject.uuid
        subject.note("From a.", author="ada")

    stack, storage = bucket("b")
    with stack:
        storage.sync()
        on_b = Interface.find_by_id(uuid)
        assert [n["text"] for n in on_b.notes()] == ["From a."]
        on_b.note("From b.", author="bea")

    stack, storage = bucket("a")
    with stack:
        on_a = Interface.find_by_id(uuid)
        # a's next note is merged into the home, which already has b's
        on_a.note("Again from a.", author="ada")
        assert [n["text"] for n in on_a.notes()] == [
            "From a.",
            "From b.",
            "Again from a.",
        ]

    stack, storage = bucket("b")
    with stack:
        storage.sync()
        on_b = Interface.find_by_id(uuid)
        assert [n["text"] for n in on_b.notes()] == [
            "From a.",
            "From b.",
            "Again from a.",
        ]


class Mirror(Transport):
    """A far side that is another folder: a pull copies it over the record."""

    far: str = ""

    def path(self, local):
        return os.path.join(Mirror.far, os.path.basename(local))

    def pull(self, remote, local, include=None):
        shutil.copytree(remote, local, dirs_exist_ok=True)
        return True


def test_a_transport_bringing_a_record_home_keeps_its_notes(tmp_storage, tmp_path):
    subject = get(Subject).materialize()
    Mirror.far = str(tmp_path / "far")
    far = Mirror().path(subject.local_directory())
    shutil.copytree(subject.local_directory(), far)
    # each side notes the record on its own
    subject.note("Here.", author="ada")
    with open(os.path.join(far, NOTES_FILE), "ab") as f:
        f.write(encode(note_line("There.", author="agent:cluster")))

    assert Mirror().sync(subject)
    assert sorted(n["text"] for n in subject.notes()) == ["Here.", "There."]
    # a status-only sync keeps them too, however the transport copies
    assert Mirror().sync(subject, status_only=True)
    assert len(subject.notes()) == 2
