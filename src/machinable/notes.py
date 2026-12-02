"""``notes.jsonl`` beside a record, one JSON object per line."""

from __future__ import annotations

import json
import os
from typing import Any

import arrow

NOTES_FILE = "notes.jsonl"
NOTE_KINDS = ("note", "decision", "direction")
NOTE_FIELDS = ("at", "author", "kind", "text", "to")


def note_line(
    text: str,
    *,
    author: str,
    kind: str = "note",
    to: str | None = None,
    at: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A note as it is written: validated, with ``at`` now unless given."""
    if kind not in NOTE_KINDS:
        raise ValueError(f"Invalid note kind '{kind}'; must be one of {NOTE_KINDS}")
    if not isinstance(text, str) or not text:
        raise ValueError("A note needs a non-empty text")
    if not isinstance(author, str) or not author:
        raise ValueError("A note needs an author")
    if to is not None and (not isinstance(to, str) or not to):
        raise ValueError("A note's addressee must be a non-empty string")
    fields = dict(fields or {})
    taken = sorted(set(fields) & set(NOTE_FIELDS))
    if taken:
        raise ValueError(f"A note's own fields cannot be set as extra fields: {taken}")
    try:
        json.dumps(fields, allow_nan=False)
    except (TypeError, ValueError) as ex:
        raise ValueError(f"A note's extra fields must be JSON values: {ex}") from ex
    note: dict[str, Any] = {
        **fields,
        "at": at if at is not None else str(arrow.now()),
        "author": author,
        "kind": kind,
        "text": text,
    }
    if to is not None:
        note["to"] = to
    return note


def _key(note: dict[str, Any]) -> tuple[str, str, str]:
    return (str(note.get("at")), str(note.get("author")), str(note.get("text")))


def _is_note(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(value.get(field), str) for field in ("at", "author", "kind", "text")
    )


def _lines(data: bytes | str | None) -> list[tuple[dict[str, Any], str]]:
    """Each note in ``data`` once, in file order, with its line as written."""
    if not data:
        return []
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    out, seen = [], set()
    for line in data.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not _is_note(value) or _key(value) in seen:
            continue
        seen.add(_key(value))
        out.append((value, line))
    return out


def parse(data: bytes | str | None) -> list[dict[str, Any]]:
    """The notes in ``data`` in file order, each once."""
    return [note for note, _ in _lines(data)]


def ordered(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``notes`` by time (``at``), ties kept in file order."""

    def when(note: dict[str, Any]) -> float:
        try:
            return arrow.get(note["at"]).float_timestamp
        except (arrow.ParserError, ValueError, TypeError):
            return float("inf")

    return sorted(notes, key=when)


def merge(*copies: bytes | None) -> bytes:
    """The union of the copies' notes, as file contents."""
    out, seen = [], set()
    for copy in copies:
        for note, line in _lines(copy):
            if _key(note) in seen:
                continue
            seen.add(_key(note))
            out.append(line + "\n")
    return "".join(out).encode("utf-8")


def read(directory: str) -> list[dict[str, Any]]:
    """The notes of the record in ``directory``, by time."""
    try:
        with open(os.path.join(directory, NOTES_FILE), "rb") as f:
            return ordered(parse(f.read()))
    except (FileNotFoundError, NotADirectoryError):
        return []
