import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Generic, Literal, NotRequired, TypedDict, TypeVar

from filelock import FileLock


T = TypeVar("T")
UnitKind = Literal["cabinet", "shelf", "box", "pile"]


class Storage(TypedDict):
    id: str
    name: str


class UnitRequired(TypedDict):
    id: str
    storage_id: str
    kind: UnitKind
    name: str
    cols: int
    rows: int
    x: int
    y: int
    slot_names: dict[str, str]


class Unit(UnitRequired, total=False):
    color: str


class LastMove(TypedDict):
    description: str
    previous: dict[str, str]


class BookCopyRequired(TypedDict):
    id: str
    title: str
    author: str
    series: str
    isbn: str
    tags: list[str]
    location_id: str


class BookCopy(BookCopyRequired, total=False):
    summary: str
    genre: str
    format: str
    publisher: str
    publication_date: str
    language: str
    pages: int | None
    cover_id: int | None
    added_on: str


class Reading(TypedDict):
    status: str
    dates: list[str]
    status_since: NotRequired[str]


class Loan(TypedDict):
    direction: Literal["lent", "borrowed"]
    copy_id: str
    title: str
    person: str
    started: str
    due: str
    returned: str


class LibraryRequired(TypedDict):
    copies: dict[str, BookCopy]
    storages: dict[str, Storage]
    units: dict[str, Unit]


class Library(LibraryRequired, total=False):
    slot_capacity: int
    last_move: LastMove
    # Reading history is personal: username -> copy id -> record.
    reading: dict[str, dict[str, Reading]]
    loans: dict[str, Loan]
    wishlists: dict[str, dict[str, BookCopy]]
    notes: dict[str, dict[str, str]]
    quote: dict[str, str]
    quote_state: dict[str, Any]
    todos: dict[str, dict[str, str]]


def upgrade(library: Library) -> Library:
    """Bring older files up to date. Floor-plan locations are discarded and their books become unplaced."""
    if "locations" in library:
        del library["locations"]  # type: ignore[typeddict-item]
        for copy in library["copies"].values():
            copy["location_id"] = ""
    library.setdefault("storages", {})
    library.setdefault("units", {})
    return library


def write_json(path: Path, data: object) -> None:
    """Replace a JSON file atomically so a crash never leaves it half-written."""
    pending = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            pending = Path(file.name)
            json.dump(data, file, indent=2, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


class JsonFile(Generic[T]):
    """A JSON document guarded by a file lock; edits are written atomically when the block ends without error."""

    name = ""

    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / f"{self.name}.json"
        self.lock = FileLock(directory / f"{self.name}.lock", timeout=10)

    def empty(self) -> T:
        raise NotImplementedError

    def upgrade(self, data: T) -> T:
        return data

    def _read(self) -> T:
        try:
            with self.path.open(encoding="utf-8") as file:
                return self.upgrade(json.load(file))
        except FileNotFoundError:
            return self.empty()

    def read(self) -> T:
        with self.lock:
            return self._read()

    @contextmanager
    def edit(self) -> Iterator[T]:
        with self.lock:
            data = self._read()
            yield data
            write_json(self.path, data)


class Store(JsonFile[Library]):
    """One household's library: books, places, loans and each member's personal lists."""

    name = "library"

    def empty(self) -> Library:
        return {"copies": {}, "storages": {}, "units": {}}

    def upgrade(self, data: Library) -> Library:
        return upgrade(data)
