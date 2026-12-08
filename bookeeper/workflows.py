from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import qrcode
import qrcode.image.svg
from flask import Blueprint, Flask, Response, abort, current_app, flash, g, redirect, render_template, request, url_for

from .catalog import LookupUnavailable, author_sort_key, find_duplicate, fold, lookup_isbn, normalize_isbn, positive_number
from .dashboard import activity
from .places import slot_labels
from .storage import BookCopy, Library, Loan, Reading, Store


READING_STATUSES = ("unread", "reading", "finished", "abandoned")
# Book details beyond title, author and ISBN that a wish keeps from an ISBN lookup, with their length limits.
WISH_TEXT_FIELDS = {"summary": 5000, "genre": 80, "format": 80, "publisher": 250, "publication_date": 80, "language": 80}


def user_reading(library: Library, user: str) -> dict[str, Reading]:
    """One member's reading history; every member keeps their own."""
    return library.get("reading", {}).get(user, {})


def reading_for(library: Library, user: str, copy_id: str) -> Reading:
    return user_reading(library, user).get(copy_id, {"status": "unread", "dates": []})


def currently_reading(library: Library, user: str) -> list[BookCopy]:
    """Copies the member marked Reading, most recently started first; copies without a start time come last."""
    records = [
        (record.get("status_since", ""), library["copies"][key])
        for key, record in user_reading(library, user).items()
        if record["status"] == "reading" and key in library["copies"]
    ]
    return [book for _since, book in sorted(records, key=lambda item: item[0], reverse=True)]


def book_genres(book: BookCopy) -> dict[str, str]:
    """A copy's comma-separated genres, keyed by their folded form so case and spacing don't matter."""
    genres = {}
    for label in book.get("genre", "").split(","):
        if name := fold(label):
            genres.setdefault(name, label.strip())
    return genres


def retag_genre(book: BookCopy, key: str, new_label: str) -> bool:
    """Rename (or with an empty label, remove) one genre on a copy. Returns whether the copy had it.

    Renaming onto a genre the copy already has merges the two, and that genre takes the new spelling.
    """
    labels = [label.strip() for label in book.get("genre", "").split(",") if fold(label)]
    if not any(fold(label) == key for label in labels):
        return False
    merged: dict[str, str] = {}
    for label in labels:
        if fold(label) in (key, fold(new_label)):
            label = new_label
        if label:
            merged.setdefault(fold(label), label)
    book["genre"] = ", ".join(merged.values())
    return True


def iso_date(value: str) -> str:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Use YYYY-MM-DD for dates.")
    return value


def register_workflows(app: Flask, store: Store) -> None:
    pages = Blueprint("household", __name__)

    @pages.post("/copies/<copy_id>/reading")
    def record_reading(copy_id: str) -> Response:
        status = request.form.get("status", "")
        finished = request.form.get("finished", "")
        if status not in READING_STATUSES:
            abort(400, "Choose a reading status.")
        if finished:
            try:
                iso_date(finished)
            except ValueError:
                abort(400, "Enter a valid finish date.")
            if status != "finished" or finished > date.today().isoformat():
                abort(400, "A finish date requires Finished status and cannot be in the future.")
        with store.edit() as library:
            if copy_id not in library["copies"]:
                abort(404)
            record = reading_for(library, g.user, copy_id)
            if record["status"] != status:
                record["status_since"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            record["status"] = status
            if finished:
                record["dates"].append(finished)
                record["dates"].sort(reverse=True)
            library.setdefault("reading", {}).setdefault(g.user, {})[copy_id] = record
        flash("Reading history updated.", "success")
        return redirect(url_for("edit_copy", copy_id=copy_id))

    @pages.post("/copies/<copy_id>/note")
    def save_note(copy_id: str) -> Response:
        note = request.form.get("note", "").strip()
        if len(note) > 5000:
            abort(400, "Keep personal notes under 5,000 characters.")
        with store.edit() as library:
            if copy_id not in library["copies"]:
                abort(404)
            notes = library.setdefault("notes", {}).setdefault(g.user, {})
            if note:
                notes[copy_id] = note
            else:
                notes.pop(copy_id, None)
        flash("Personal note saved.", "success")
        return redirect(url_for("edit_copy", copy_id=copy_id))

    @pages.route("/wishlist", methods=["GET", "POST"])
    def wishlist() -> Response | str:
        if request.method == "GET":
            library = store.read()
            books = library.get("wishlists", {}).get(g.user, {})
            duplicates = {key for key, book in books.items() if find_duplicate(book, library["copies"].values())}
            return render_template("wishlist.html", books=books.values(), duplicates=duplicates)
        title = request.form.get("title", "").strip()
        author = request.form.get("author", "").strip()
        isbn = request.form.get("isbn", "").strip()
        if request.form.get("action") == "lookup":
            return wishlist_lookup(title, author, isbn)
        if not title or max(len(title), len(author)) > 250:
            abort(400, "Enter a title. Title and author can use up to 250 characters each.")
        if isbn:
            try:
                isbn = normalize_isbn(isbn)
            except ValueError as exc:
                abort(400, str(exc))
        key = uuid4().hex
        with store.edit() as library:
            book = BookCopy(
                id=key, title=title, author=author, isbn=isbn, series="", tags=[], location_id="", **wish_details(request.form),
            )
            library.setdefault("wishlists", {}).setdefault(g.user, {})[key] = book
        flash("Book added to your wishlist.", "success")
        return redirect(url_for("household.wishlist"))

    def wish_details(form: Mapping[str, str]) -> dict[str, object]:
        """Looked-up details carried in hidden fields; kept on the wish and moved to the catalog when bought."""
        details: dict[str, object] = {}
        for field, limit in WISH_TEXT_FIELDS.items():
            if value := form.get(field, "").strip():
                if len(value) > limit:
                    abort(400, f"The {field.replace('_', ' ')} is limited to {limit:,} characters.")
                details[field] = value
        for field in ("pages", "cover_id"):
            if (value := positive_number(form.get(field, ""))) is not None:
                details[field] = value
        return details

    def wishlist_lookup(title: str, author: str, isbn: str) -> tuple[str, int] | str:
        """Fills the wish from the book databases so it can be reviewed before saving."""
        wish: dict[str, object] = {"title": title[:250], "author": author[:250], "isbn": isbn[:32]}
        try:
            wish["isbn"] = normalize_isbn(isbn)
        except ValueError as exc:
            message = "Enter an ISBN before looking up the book." if not isbn else str(exc)
            return render_template("wishlist.html", adding=True, wish=wish, error=message, lookup_result="failed"), 400
        try:
            match = lookup_isbn(wish["isbn"])
        except LookupUnavailable:
            match, notice = None, "No book database could be reached right now. You can still enter the details manually."
        else:
            notice = "ISBN found. Review the details before adding." if match else (
                "No book database found this ISBN. You can enter the details manually."
            )
        if match:
            wish["title"] = wish["title"] or match.title
            wish["author"] = wish["author"] or match.author
            wish.update({field: getattr(match, field) for field in (*WISH_TEXT_FIELDS, "pages", "cover_id")})
        return render_template(
            "wishlist.html", adding=True, wish=wish, notice=notice, lookup_result="found" if match else "failed",
        )

    @pages.post("/wishlist/<key>/<action>")
    def change_wishlist(key: str, action: str) -> Response:
        if action not in {"bought", "remove"}:
            abort(404)
        with store.edit() as library:
            books = library.get("wishlists", {}).get(g.user, {})
            if key not in books:
                abort(404)
            book = books.pop(key)
            if action == "bought":
                copy_id = uuid4().hex
                library["copies"][copy_id] = {**book, "id": copy_id, "added_on": date.today().isoformat()}
        flash("Book moved to the shared catalog." if action == "bought" else "Wishlist entry removed.", "success")
        return redirect(url_for("household.wishlist"))

    @pages.route("/loans", methods=["GET", "POST"])
    def loans() -> Response | str:
        today = date.today().isoformat()
        if request.method == "GET":
            library = store.read()
            entries = library.get("loans", {})
            lent = {loan["copy_id"] for loan in entries.values() if not loan["returned"]}
            return render_template(
                "loans.html", loans=sorted(
                    entries.items(), key=lambda item: (not item[1]["returned"], item[1]["started"]), reverse=True,
                ),
                available=sorted(
                    (copy for copy in library["copies"].values() if copy["id"] not in lent),
                    key=lambda copy: fold(copy["title"]),
                ), today=today, labels=slot_labels(library),
            )
        direction = request.form.get("direction")
        person = request.form.get("person", "").strip()
        started = request.form.get("started", "") or today
        copy_id = request.form.get("copy_id", "")
        title = request.form.get("title", "").strip()
        if direction not in ("lent", "borrowed") or not person or len(person) > 120:
            abort(400, "Choose a loan direction and enter a name up to 120 characters.")
        try:
            iso_date(started)
        except ValueError:
            abort(400, "Enter a valid start date.")
        if started > today:
            abort(400, "The start cannot be in the future.")
        with store.edit() as library:
            entries = library.setdefault("loans", {})
            if direction == "lent":
                if copy_id not in library["copies"]:
                    abort(400, "Choose a copy from the library.")
                if any(entry["copy_id"] == copy_id and not entry["returned"] for entry in entries.values()):
                    abort(409, "This copy is already lent out.")
                title = library["copies"][copy_id]["title"]
            elif not title or len(title) > 250:
                abort(400, "Enter a title up to 250 characters.")
            else:
                copy_id = ""
            entries[uuid4().hex] = Loan(
                direction=direction, copy_id=copy_id, title=title, person=person, started=started, due="", returned=""
            )
        flash("Loan recorded.", "success")
        return redirect(url_for("household.loans"))

    @pages.post("/loans/<key>/return")
    def return_loan(key: str) -> Response:
        with store.edit() as library:
            loan = library.get("loans", {}).get(key)
            if loan is None:
                abort(404)
            if loan["returned"]:
                abort(409, "This loan was already returned.")
            loan["returned"] = date.today().isoformat()
        flash("Book marked returned.", "success")
        return redirect(url_for("household.loans"))

    @pages.get("/stats")
    def stats() -> str:
        library = store.read()
        today = date.today()
        counts = {status: 0 for status in READING_STATUSES}
        genres: Counter[str] = Counter()
        genre_labels: dict[str, str] = {}
        for key, book in library["copies"].items():
            counts[reading_for(library, g.user, key)["status"]] += 1
            subjects = book_genres(book)
            for name, label in subjects.items():
                genre_labels.setdefault(name, label)
            genres.update(subjects.keys())
        return render_template(
            "stats.html", counts=counts, activity=activity(library, g.user, today), year=today.year,
            genres=[(genre_labels[name], count) for name, count in genres.most_common(6)],
        )

    def genre_counts(library: Library) -> list[tuple[str, int]]:
        labels: dict[str, str] = {}
        counts: Counter[str] = Counter()
        for book in library["copies"].values():
            for name, label in book_genres(book).items():
                labels.setdefault(name, label)
                counts[name] += 1
        return [(labels[name], counts[name]) for name in sorted(labels)]

    @pages.get("/genres")
    def genres() -> str:
        return render_template("genres.html", genres=genre_counts(store.read()))

    @pages.post("/genres/change")
    def change_genre() -> Response:
        key = fold(request.form.get("genre", ""))
        action = request.form.get("action")
        new_label = " ".join(request.form.get("name", "").split()) if action == "rename" else ""
        if not key or action not in {"rename", "remove"}:
            abort(400, "Choose a genre to rename or remove.")
        if action == "rename" and (not new_label or "," in new_label or len(new_label) > 80):
            abort(400, "Enter a new genre name of up to 80 characters, without commas.")
        with store.edit() as library:
            changed = 0
            for book in library["copies"].values():
                if retag_genre(book, key, new_label):
                    changed += 1
                    if len(book["genre"]) > 80:
                        # Aborting inside the edit leaves the library file untouched.
                        abort(409, f"The genres of “{book['title']}” would exceed 80 characters. Nothing was changed.")
            if not changed:
                abort(404, "No book has that genre.")
        books = f"{changed} book{'s' if changed != 1 else ''}"
        flash(f"Renamed the genre to {new_label} in {books}." if new_label else f"Removed the genre from {books}.", "success")
        return redirect(url_for("household.genres"))

    @pages.get("/sorting")
    def sorting() -> str:
        library = store.read()
        order = [field for field in request.args.getlist("by") if field] or ["genre", "author"]
        allowed = ("genre", "format", "author", "series", "title")
        if any(key not in allowed for key in order) or len(order) > len(allowed):
            abort(400, "Choose valid sorting fields.")
        def sort_value(copy: BookCopy, field: str) -> str:
            value = copy.get(field, "")
            return author_sort_key(value) if field == "author" else fold(value)

        genre_labels: dict[str, str] = {}
        for book in library["copies"].values():
            for name, label in book_genres(book).items():
                genre_labels.setdefault(name, label)
        genre = fold(request.args.get("genre", ""))
        copies = sorted(
            (copy for copy in library["copies"].values() if not genre or genre in book_genres(copy)),
            key=lambda copy: tuple((not value, value) for value in (sort_value(copy, field) for field in order)),
        )
        return render_template(
            "sorting.html", order=order, allowed=allowed, copies=copies, labels=slot_labels(library),
            genre=genre, genres=sorted(genre_labels.items()),
        )

    def public_url() -> str:
        url = current_app.config["PUBLIC_URL"] or request.url_root
        try:
            parts = urlsplit(url)
            if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and len(url) <= 400:
                # Phone browsers only allow camera access on HTTPS pages.
                return parts._replace(scheme="https").geturl()
        except ValueError:
            pass
        abort(400, "Set BOOKEEPER_PUBLIC_URL to a valid HTTPS address.")

    @pages.get("/connect")
    def connect() -> str:
        return render_template("connect.html", public_url=public_url())

    @pages.get("/connect/qr.svg")
    def qr() -> Response:
        image = qrcode.make(public_url(), image_factory=qrcode.image.svg.SvgPathImage)
        return Response(image.to_string(), mimetype="image/svg+xml")

    app.register_blueprint(pages)
