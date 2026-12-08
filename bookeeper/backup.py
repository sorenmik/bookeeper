import csv
import io
import json
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from flask import Blueprint, Flask, Response, abort, flash, g, redirect, render_template, request, send_file, url_for

from .accounts import NAME
from .catalog import positive_number
from .places import MAX_SIDE, UNIT_KINDS, fit_size, parse_slot, slot_label
from .storage import Library, Store
from .workflows import READING_STATUSES, iso_date

MAX_BACKUP = 16 * 1024 * 1024
SNAPSHOT = re.compile(r"bookeeper-\d{8}T\d{6}-[a-f0-9]{8}\.json")
CATALOG_FIELDS = (
    "title", "author", "series", "isbn", "genre", "format", "summary", "publisher", "publication_date",
    "language", "pages", "cover_id", "added_on",
)


def validate_backup(data: bytes, restoring_user: str) -> dict:
    """Check a snapshot and return it in the current format.

    Snapshots before version 3 kept one shared reading history; it is given to the member restoring it.
    """
    def need(condition: bool) -> None:
        if not condition:
            raise ValueError("The file is not a valid Bookeeper shared-library snapshot.")

    def records(key: str) -> dict:
        table = payload.get(key)
        if not isinstance(table, dict):
            raise ValueError("A backup table is missing.")
        for identifier, record in table.items():
            need(bool(re.fullmatch(r"[0-9a-f]{32}", identifier)) and isinstance(record, dict))
        return table

    def strings(item: dict, *keys: str) -> bool:
        return all(isinstance(item.get(key), str) for key in keys)

    if len(data) > MAX_BACKUP:
        raise ValueError("The snapshot is larger than 16 MiB.")
    payload = json.loads(data)
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] not in (1, 2, 3):
        raise ValueError("Unsupported backup version.")
    legacy = payload["version"] == 1
    need(set(payload) == {"version", "copies", "locations" if legacy else "storages", *(() if legacy else ("units",)), "reading", "loans"})
    copies, loans = (records(key) for key in ("copies", "loans"))
    if payload["version"] == 3:
        need(isinstance(payload["reading"], dict) and all(
            isinstance(name, str) and NAME.fullmatch(name) and isinstance(history, dict)
            for name, history in payload["reading"].items()
        ))
        readers = payload["reading"]
    else:
        readers = {restoring_user: records("reading")}
    if legacy:
        # Room/bookcase/shelf floor plans are no longer supported; books come back unplaced.
        records("locations")
        payload = {"storages": {}, "units": {}, "copies": {
            key: {**book, "location_id": ""} if isinstance(book, dict) else book for key, book in copies.items()
        }, "loans": loans}
        copies = payload["copies"]
    payload = {**payload, "version": 3, "reading": readers}
    storages, units = records("storages"), records("units")
    for key, item in storages.items():
        need(set(item) == {"id", "name"} and strings(item, "id", "name") and item["id"] == key and bool(item["name"].strip()))
    for key, item in units.items():
        need(set(item) - {"color"} == {"id", "storage_id", "kind", "name", "cols", "rows", "x", "y", "slot_names"})
        need(item.get("color", "") == "" or (isinstance(item["color"], str) and re.fullmatch(r"#[0-9a-f]{6}", item["color"])))
        need(strings(item, "id", "storage_id", "kind", "name") and item["id"] == key and bool(item["name"].strip()))
        need(item["storage_id"] in storages and item["kind"] in UNIT_KINDS)
        need(all(type(item[axis]) is int and 1 <= item[axis] <= MAX_SIDE for axis in ("cols", "rows")))
        need(fit_size(item["kind"], item["cols"], item["rows"]) == (item["cols"], item["rows"]))
        need(all(type(item[axis]) is int and 0 <= item[axis] <= 100 for axis in ("x", "y")))
        names = item["slot_names"]
        need(isinstance(names, dict) and all(
            isinstance(name, str) and isinstance(label, str) and re.fullmatch(r"[0-9]{1,2}:[0-9]{1,2}", name)
            and 1 <= int(name.split(":")[0]) <= item["rows"] and 1 <= int(name.split(":")[1]) <= item["cols"]
            for name, label in names.items()
        ))
    for key, book in copies.items():
        need(set(book) <= {"id", "location_id", "tags", *CATALOG_FIELDS})
        need(strings(book, "id", "title", "author", "series", "isbn", "location_id") and book["id"] == key)
        need(bool(book["title"].strip()) and isinstance(book.get("tags"), list))
        need(all(isinstance(tag, str) for tag in book["tags"]))
        for field in ("summary", "genre", "format", "publisher", "publication_date", "language"):
            need(field not in book or isinstance(book[field], str))
        for field in ("pages", "cover_id"):
            value = book.get(field)
            need(value is None or (type(value) is int and positive_number(value) is not None))
        if "added_on" in book:
            need(strings(book, "added_on"))
            iso_date(book["added_on"])
        need(not book["location_id"] or parse_slot(book["location_id"], units) is not None)
    for key, item in (entry for history in readers.values() for entry in history.items()):
        need(isinstance(item, dict) and set(item) in ({"status", "dates"}, {"status", "dates", "status_since"}))
        need(key in copies and item.get("status") in READING_STATUSES and isinstance(item.get("dates"), list))
        need(all(isinstance(value, str) and bool(iso_date(value)) for value in item["dates"]))
        if "status_since" in item:
            need(strings(item, "status_since"))
            datetime.fromisoformat(item["status_since"])
    outstanding = set()
    for item in loans.values():
        need(set(item) == {"direction", "copy_id", "title", "person", "started", "due", "returned"})
        need(strings(item, "direction", "copy_id", "title", "person", "started", "due", "returned"))
        need(item["direction"] in {"lent", "borrowed"})
        copy_id = item["copy_id"]
        if item["direction"] == "borrowed":
            need(not copy_id)
        else:
            need(copy_id in copies or (not copy_id and bool(item["returned"])))
            if not item["returned"]:
                need(copy_id not in outstanding)
                outstanding.add(copy_id)
        iso_date(item["started"])
        for field in ("due", "returned"):
            if item[field]:
                need(iso_date(item[field]) >= item["started"])
    return payload


def snapshot_bytes(library: Library) -> bytes:
    return json.dumps({
        "version": 3, "copies": library["copies"], "storages": library["storages"], "units": library["units"],
        "reading": library.get("reading", {}), "loans": library.get("loans", {}),
    }, ensure_ascii=False, indent=2).encode("utf-8")


def csv_cell(value: str) -> str:
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value


def register_backups(app: Flask, store: Store, members: Callable[[], Iterable[str]]) -> None:
    pages = Blueprint("backups", __name__, url_prefix="/backup")

    @pages.before_request
    def admin_only() -> None:
        if not g.admin:
            abort(403, "Only household admins can manage library backups.")
        # Each household keeps its snapshots in its own folder.
        g.snapshots = store.path.parent / "snapshots"

    def save_snapshot(library: Library) -> str:
        directory = g.snapshots
        data = snapshot_bytes(library)
        if len(data) > MAX_BACKUP:
            abort(409, "The shared library is too large for a 16 MiB snapshot.")
        directory.mkdir(exist_ok=True)
        name = f"bookeeper-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid4().hex[:8]}.json"
        pending = None
        try:
            with NamedTemporaryFile(dir=directory, delete=False) as file:
                pending = Path(file.name)
                file.write(data)
            pending.replace(directory / name)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        return name

    @pages.get("")
    def index() -> str:
        directory = g.snapshots
        snapshots = sorted((path.name for path in directory.glob("*.json") if SNAPSHOT.fullmatch(path.name)), reverse=True)
        return render_template("backup.html", snapshots=snapshots)

    @pages.post("/snapshot")
    def snapshot() -> Response:
        save_snapshot(store.read())
        flash("Shared library snapshot saved.", "success")
        return redirect(url_for("backups.index"))

    @pages.get("/snapshot/<name>")
    def download(name: str) -> Response:
        directory = g.snapshots
        if not SNAPSHOT.fullmatch(name) or not (directory / name).is_file():
            abort(404)
        response = send_file(directory / name, mimetype="application/json", as_attachment=True, max_age=0)
        response.cache_control.no_store = True
        return response

    @pages.post("/restore")
    def restore() -> Response:
        if request.form.get("confirm") != "yes":
            abort(400, "Confirm that you want to replace the current shared library.")
        directory = g.snapshots
        upload = request.files.get("snapshot")
        name = request.form.get("saved", "")
        if upload and not name:
            data = upload.stream.read(MAX_BACKUP + 1)
        elif name and not upload and SNAPSHOT.fullmatch(name) and (directory / name).is_file():
            with (directory / name).open("rb") as file:
                data = file.read(MAX_BACKUP + 1)
        else:
            abort(400, "Choose one saved snapshot or upload one snapshot file.")
        try:
            restored = validate_backup(data, g.user)
        except (ValueError, RecursionError) as exc:
            abort(400, f"Could not restore the snapshot: {exc}")
        with store.edit() as library:
            save_snapshot(library)
            library["copies"] = restored["copies"]
            library["storages"] = restored["storages"]
            library["units"] = restored["units"]
            library.pop("last_move", None)
            current = set(members())
            # Reading history of people who are no longer in the household is left out.
            library["reading"] = {name: history for name, history in restored["reading"].items() if name in current}
            library["loans"] = restored["loans"]
        flash("Shared library restored. A snapshot of the previous catalog was saved.", "success")
        return redirect(url_for("backups.index"))

    @pages.get("/catalog.csv")
    def export() -> Response:
        library = store.read()
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow([*CATALOG_FIELDS, "tags", "location"])
        for book in library["copies"].values():
            writer.writerow([csv_cell(str(book.get(field) or "")) for field in CATALOG_FIELDS] + [
                csv_cell(", ".join(book["tags"])),
                csv_cell(slot_label(book["location_id"], library)),
            ])
        return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         as_attachment=True, download_name="bookeeper-catalog.csv", max_age=0)

    app.register_blueprint(pages)
