import ipaddress
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from random import Random
from threading import Lock, Thread
from uuid import uuid4

import click
from filelock import Timeout
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.wrappers import Response

from .catalog import (
    LookupUnavailable,
    fill_book_metadata,
    find_duplicate,
    lookup_isbn,
    normalize_isbn,
    positive_number,
    search_copies,
)
from .places import UNPLACED, filter_options, mini_map, parse_slot, slot_label, slot_labels, slot_options, valid_filter
from .shelves import register_shelves
from .workflows import READING_STATUSES, currently_reading, reading_for, register_workflows, user_reading
from .backup import MAX_BACKUP, register_backups
from .todo import register_todo
from .settings import register_settings
from .accounts import (
    DEFAULT_HOUSEHOLD, ROLES, AccountError, AccountStore, CurrentStore, Households, add_account, check_password,
    forget_member, members, migrate_single_library, remove_account, set_password_hash, set_role, valid_name,
)
from .dashboard import activity
from .quotes import needs_refresh, quote_for_display, refresh_quote
from .version import build_version
from .storage import BookCopy
from .throttle import Throttle

LOGIN_LIMIT = 10
LOGIN_WINDOW = 15 * 60
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "img-src 'self' data: blob: https://covers.openlibrary.org https://archive.org https://*.archive.org",
    "style-src 'self' 'unsafe-inline'",
    "script-src 'self' 'wasm-unsafe-eval'",
    "worker-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
))
SHARED_ASSETS = {"static", "scanner_wasm_js", "scanner_wasm_binary", "ocr_asset"}
# Served locally so OCR works offline and within the same-origin CSP.
OCR_ASSETS = {
    "tesseract.min.js": ("tesseract.js/dist", "text/javascript"),
    "worker.min.js": ("tesseract.js/dist", "text/javascript"),
    "tesseract-core-lstm.wasm.js": ("tesseract.js-core", "text/javascript"),
    "tesseract-core-simd-lstm.wasm.js": ("tesseract.js-core", "text/javascript"),
    "tesseract-core-relaxedsimd-lstm.wasm.js": ("tesseract.js-core", "text/javascript"),
    "eng.traineddata.gz": ("@tesseract.js-data/eng/4.0.0_best_int", "application/octet-stream"),
}


def create_app(config: dict[str, object] | None = None) -> Flask:
    app = Flask(__name__)
    secure = os.environ.get("BOOKEEPER_SECURE_COOKIES") == "1"
    app.config.from_mapping(
        DATA_DIR=os.environ.get("BOOKEEPER_DATA_DIR") or app.instance_path,
        PUBLIC_URL=os.environ.get("BOOKEEPER_PUBLIC_URL", ""),
        CLIENT_IP_HEADER=os.environ.get("BOOKEEPER_CLIENT_IP_HEADER", ""),
        MAX_CONTENT_LENGTH=32 * 1024,
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        SESSION_COOKIE_NAME="__Host-session" if secure else "session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure,
    )
    if config is not None:
        app.config.update(config)
    data_dir = Path(app.config["DATA_DIR"]).resolve()
    accounts = AccountStore(data_dir)
    households = Households(data_dir)
    migrate_single_library(data_dir, accounts, households)
    store = CurrentStore(households)
    if not app.secret_key:
        key = accounts.read()["session_key"]
        if not key:
            with accounts.edit() as data:
                if not data["session_key"]:
                    data["session_key"] = secrets.token_hex(32)
                key = data["session_key"]
        app.secret_key = key

    fallback_hash = generate_password_hash(secrets.token_hex(24))
    attempts_by_name = Throttle(LOGIN_LIMIT, LOGIN_WINDOW)
    attempts_by_address = Throttle(LOGIN_LIMIT, LOGIN_WINDOW)
    version = build_version()

    @app.context_processor
    def inject_version() -> dict[str, str]:
        return {"build_version": version}

    quotes_enabled = bool(app.config.get("QUOTES", os.environ.get("BOOKEEPER_QUOTES") != "0" and not app.testing))
    quote_lookup = Lock()

    def start_quote_refresh(today: date) -> None:
        if not quote_lookup.acquire(blocking=False):
            return
        household_store = store.current()

        def work() -> None:
            try:
                refresh_quote(household_store, today)
            except Exception:
                app.logger.exception("Quote of the day lookup failed")
            finally:
                quote_lookup.release()

        Thread(target=work, daemon=True).start()

    def cli_errors(action):  # type: ignore[no-untyped-def]
        try:
            return action()
        except AccountError as exc:
            raise click.ClickException(str(exc)) from exc

    def save_user(username: str, password: str, household: str | None, role: str | None) -> None:
        """Create a sign-in. Without households yet, the first account creates the default household as its admin."""
        def work() -> None:
            name = valid_name(username)
            check_password(password)
            password_hash = generate_password_hash(password)
            with accounts.edit() as data:
                target = household
                if target is None:
                    if len(data["households"]) > 1:
                        raise AccountError("There are several households. Choose one with --household.")
                    if not data["households"]:
                        data["households"][DEFAULT_HOUSEHOLD] = {"name": "Home"}
                    target = next(iter(data["households"]))
                first = not members(data, valid_name(target, "household"))
                add_account(data, name, password_hash, valid_name(target, "household"), role or ("admin" if first else "user"))
                saved = data["users"][name]
            click.echo(f"Created account: {name} ({saved['role']} in household {saved['household']})")
        cli_errors(work)

    @app.cli.command("add-user")
    @click.argument("username")
    @click.option("--household", help="Household to join. Needed when there is more than one.")
    @click.option("--admin", "role", flag_value="admin", help="Make the account a household admin.")
    @click.password_option()
    def add_user(username: str, household: str | None, role: str | None, password: str) -> None:
        """Create a household sign-in from the host computer."""
        save_user(username, password, household, role)

    @app.cli.command("set-password")
    @click.argument("username")
    @click.password_option()
    def set_password(username: str, password: str) -> None:
        """Change a sign-in's password and sign it out on every device."""
        def work() -> None:
            name = username.lower()
            check_password(password)
            password_hash = generate_password_hash(password)
            with accounts.edit() as data:
                set_password_hash(data, name, password_hash)
            click.echo(f"Changed the password for {name} and signed it out everywhere.")
        cli_errors(work)

    @app.cli.command("set-role")
    @click.argument("username")
    @click.argument("role", type=click.Choice(ROLES))
    def change_role(username: str, role: str) -> None:
        """Make a sign-in a household admin or a regular user."""
        def work() -> None:
            with accounts.edit() as data:
                set_role(data, username.lower(), role)  # type: ignore[arg-type]
            click.echo(f"{username.lower()} is now {role}.")
        cli_errors(work)

    @app.cli.command("remove-user")
    @click.argument("username")
    @click.confirmation_option(prompt="Remove this sign-in together with its wishlist, notes and reading history?")
    def remove_user(username: str) -> None:
        """Remove a sign-in and its personal lists."""
        def work() -> None:
            name = username.lower()
            with accounts.edit() as data:
                household = remove_account(data, name)
            with households.store(household).edit() as library:
                forget_member(library, name)
            click.echo(f"Removed {name} from household {household}.")
        cli_errors(work)

    @app.cli.command("add-household")
    @click.argument("household")
    @click.argument("admin")
    @click.option("--name", "title", help="Display name, for example 'The Smiths'.")
    @click.password_option(help="Password for the household's first admin.")
    def add_household(household: str, admin: str, title: str | None, password: str) -> None:
        """Create a separate household with its first admin. Households share nothing."""
        def work() -> None:
            key = valid_name(household, "household")
            name = valid_name(admin)
            check_password(password)
            password_hash = generate_password_hash(password)
            with accounts.edit() as data:
                if key in data["households"]:
                    raise AccountError("That household already exists.")
                if name in data["users"]:
                    raise AccountError("That username is already taken.")
                if (households.root / key).exists():
                    raise AccountError(f"The folder for {key} already exists. Move it away first.")
                data["households"][key] = {"name": (title or key).strip()[:80] or key}
                add_account(data, name, password_hash, key, "admin")
            households.store(key)
            click.echo(f"Created household {key} with admin {name}.")
        cli_errors(work)

    @app.cli.command("list-households")
    def list_households() -> None:
        """Show every household and its sign-ins."""
        data = accounts.read()
        if not data["households"]:
            click.echo("No households yet. Run add-household or create-first-user.")
        for key, household in data["households"].items():
            click.echo(f"{key} ({household['name']})")
            for name, account in sorted(members(data, key).items()):
                click.echo(f"  {name}  {account['role']}")

    @app.cli.command("remove-household")
    @click.argument("household")
    @click.confirmation_option(prompt="Remove this household and all of its sign-ins?")
    def remove_household(household: str) -> None:
        """Remove a household's sign-ins and move its library folder aside."""
        def work() -> None:
            key = valid_name(household, "household")
            with accounts.edit() as data:
                if data["households"].pop(key, None) is None:
                    raise AccountError("That household does not exist.")
                for name in members(data, key):
                    del data["users"][name]
                    data["sessions"].pop(name, None)
            moved = households.retire(key)
            click.echo(f"Removed household {key}." + (f" Its files were moved to {moved}." if moved else ""))
        cli_errors(work)

    @app.cli.command("create-first-user")
    def create_first_user() -> None:
        """Set up the first household admin from the host computer."""
        if accounts.read()["users"]:
            raise click.ClickException("An account already exists. Use add-user or add-household for more sign-ins.")
        username = click.prompt("Username")
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
        save_user(username, password, None, "admin")

    @app.cli.command("seed-demo")
    @click.option("--household", default=DEFAULT_HOUSEHOLD, show_default=True)
    def seed_demo(household: str) -> None:
        """Add 200 synthetic copies to an empty, separate test library."""
        if data_dir == Path(app.instance_path).resolve():
            raise click.ClickException("Set BOOKEEPER_DATA_DIR to a separate test directory first.")
        if household not in accounts.read()["households"]:
            raise click.ClickException("That household does not exist.")
        genres = ("Fantasy", "Mystery", "History", "Science Fiction", "Travel")
        rng = Random(200)
        with households.store(household).edit() as library:
            if library["copies"]:
                raise click.ClickException("The test catalog must be empty.")
            for index, (adjective, subject) in enumerate((
                (adjective, subject)
                for adjective in ("Amber", "Brass", "Distant", "Hidden", "Lunar", "Quiet", "Silver", "Winter", "Glass", "Velvet")
                for subject in ("Archive", "Atlas", "Beacon", "Cabinet", "Clock", "Compass", "Crossing", "Garden", "Harbor", "Island",
                                "Lantern", "Map", "Orchard", "Observatory", "River", "Shore", "Station", "Valley", "Voyage", "Wood")
            )):
                key = uuid4().hex
                library["copies"][key] = BookCopy(
                    id=key, title=f"The {adjective} {subject}", author=f"Sample Author {index % 27 + 1}",
                    series="", isbn="", tags=["test-book"], location_id="",
                    genre=rng.choice(genres), format=rng.choice(("Paperback", "Hardcover")),
                    added_on=date.today().isoformat(),
                )
        click.echo("Added 200 sample books.")

    @app.before_request
    def load_user() -> Response | None:
        session.setdefault("csrf", secrets.token_urlsafe(32))
        g.user = session.get("user")
        data = accounts.read() if g.user else None
        account = data["users"].get(g.user) if data else None
        if data and (
            account is None or account["household"] not in data["households"]
            or session.get("token") != data["sessions"].get(g.user)
        ):
            session.clear()
            session["csrf"] = secrets.token_urlsafe(32)
            g.user = account = None
        g.household = account["household"] if account else None
        g.household_name = data["households"][account["household"]]["name"] if data and account else ""
        g.admin = bool(account and account["role"] == "admin")
        if request.method == "POST":
            if request.endpoint == "backups.restore" and g.admin:
                request.max_content_length = MAX_BACKUP + 64 * 1024
            token = request.form.get("csrf", "").encode()
            if not secrets.compare_digest(token, session["csrf"].encode()):
                abort(400, "This form expired or is invalid. Go back, reload the page and try again.")
        if not g.user and request.endpoint not in {None, "login", "static"}:
            return redirect(url_for("login"))
        return None

    @app.after_request
    def secure_response(response: Response) -> Response:
        if request.endpoint not in SHARED_ASSETS:
            response.cache_control.no_store = True
            response.cache_control.private = True
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
        if app.config["SESSION_COOKIE_SECURE"]:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    @app.errorhandler(Timeout)
    def library_busy(_error: Timeout) -> tuple[str, int]:
        return render_template("error.html", message="The library is busy. Please try again."), 503

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    def form_error(error: HTTPException) -> tuple[str, int]:
        return render_template("error.html", message=error.description), error.code or 500

    def client_address() -> str:
        header = app.config["CLIENT_IP_HEADER"]
        forwarded = request.headers.get(header, "") if header else ""
        return forwarded.split(",")[-1].strip() or request.remote_addr or ""

    def is_loopback(address: str) -> bool:
        try:
            return ipaddress.ip_address(address).is_loopback
        except ValueError:
            return False

    def start_session(username: str) -> None:
        token = accounts.read()["sessions"].get(username)
        if not token:
            with accounts.edit() as data:
                token = data["sessions"].setdefault(username, secrets.token_urlsafe(32))
        session.clear()
        session.permanent = True
        session["user"] = username
        session["token"] = token

    @app.route("/login", methods=["GET", "POST"])
    def login() -> Response | str | tuple[str, int]:
        if g.user:
            return redirect(url_for("home"))
        users = accounts.read()["users"]
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()[:40]
            password = request.form.get("password", "")
            address = client_address()
            # Without a configured client-IP header, a loopback address is the reverse proxy, shared by every visitor.
            limit_address = not is_loopback(address)
            wait = max(attempts_by_name.wait(username), attempts_by_address.wait(address) if limit_address else 0)
            if wait:
                minutes = ceil(wait / 60)
                flash(f"Too many sign-in attempts. Try again in {minutes} minute{'s' if minutes != 1 else ''}.", "error")
                return render_template("login.html", has_users=bool(users)), 429
            attempts_by_name.record(username)
            if limit_address:
                attempts_by_address.record(address)
            password_hash = users[username]["password"] if username in users else None
            if check_password_hash(password_hash or fallback_hash, password):
                if password_hash:
                    attempts_by_name.clear(username)
                    start_session(username)
                    return redirect(url_for("home"))
            flash("Username or password is incorrect.", "error")
        return render_template("login.html", has_users=bool(users))

    @app.post("/logout")
    def logout() -> Response:
        if g.user:
            with accounts.edit() as data:
                data["sessions"].pop(g.user, None)
        session.clear()
        return redirect(url_for("login"))

    @app.get("/scanner-wasm.js")
    def scanner_wasm_js() -> Response:
        return send_from_directory(
            Path(app.root_path).parent / "node_modules" / "zxing-wasm" / "dist" / "iife" / "reader",
            "index.js",
        )

    @app.get("/scanner-wasm.wasm")
    def scanner_wasm_binary() -> Response:
        return send_from_directory(
            Path(app.root_path).parent / "node_modules" / "zxing-wasm" / "dist" / "reader",
            "zxing_reader.wasm",
        )

    @app.get("/ocr/<name>")
    def ocr_asset(name: str) -> Response:
        if name not in OCR_ASSETS:
            abort(404)
        folder, mimetype = OCR_ASSETS[name]
        response = send_from_directory(Path(app.root_path).parent / "node_modules" / folder, name, mimetype=mimetype)
        # Tesseract gunzips the language data itself, so the browser must not decode it.
        response.headers.pop("Content-Encoding", None)
        return response

    @app.get("/")
    def home() -> str:
        if any(field in request.args for field in ("q", "location", "reading", "loan")):
            return catalog()
        library = store.read()
        today = date.today()
        if quotes_enabled and needs_refresh(library, today, datetime.now(timezone.utc)):
            start_quote_refresh(today)
        books = list(reversed(library["copies"].values()))
        wishlist = list(reversed(library.get("wishlists", {}).get(g.user, {}).values()))
        return render_template(
            "home.html",
            featured=next((book for book in books if book.get("cover_id")), books[0] if books else None),
            quote=quote_for_display(library) if quotes_enabled else None,
            recent=books[:8],
            wishlist=wishlist[:4],
            wishlist_count=len(wishlist),
            reading_now=currently_reading(library, g.user),
            activity=activity(library, g.user, date.today()),
        )

    @app.get("/catalog")
    def catalog() -> str:
        library = store.read()
        query = request.args.get("q", "")
        selected = request.args.get("location", "")
        reading_status = request.args.get("reading", "")
        loan_status = request.args.get("loan", "")
        lent = {loan["copy_id"] for loan in library.get("loans", {}).values() if not loan["returned"]}
        if selected and not valid_filter(selected, library):
            abort(404, "That location does not exist.")
        return render_template(
            "catalog.html",
            copies=search_copies(
                (
                    copy for copy in library["copies"].values()
                    if (not reading_status or reading_for(library, g.user, copy["id"])["status"] == reading_status)
                    and (not loan_status or loan_status == ("lent" if copy["id"] in lent else "available"))
                ), library["units"], query, selected
            ),
            labels=slot_labels(library),
            location_options=filter_options(library),
            unplaced=UNPLACED,
            query=query,
            selected=selected,
            reading=user_reading(library, g.user),
            reading_status=reading_status,
            reading_statuses=READING_STATUSES,
            loan_status=loan_status,
        )

    class CopyFormError(ValueError):
        pass

    @app.route("/copies/new", defaults={"copy_id": None}, methods=["GET", "POST"])
    @app.route("/copies/<copy_id>/edit", methods=["GET", "POST"])
    def edit_copy(copy_id: str | None) -> Response | str | tuple[str, int]:
        library = store.read()
        if copy_id is not None and copy_id not in library["copies"]:
            abort(404)
        existing = library["copies"].get(copy_id) if copy_id is not None else None
        book = existing or BookCopy(id="", title="", author="", series="", isbn="", tags=[], location_id="")
        error = ""
        duplicate = False
        notice = ""
        lookup_result = ""
        if request.method == "POST":
            book = BookCopy(
                id=copy_id or uuid4().hex,
                title=request.form.get("title", "").strip(),
                author=request.form.get("author", "").strip(),
                series=request.form.get("series", "").strip(),
                isbn=request.form.get("isbn", "").strip(),
                tags=list(dict.fromkeys(tag.strip() for tag in request.form.get("tags", "").split(",") if tag.strip())),
                location_id=request.form.get("location_id", ""),
                summary=request.form.get("summary", "").strip(),
                genre=request.form.get("genre", "").strip(),
                format=request.form.get("format", "").strip(),
                publisher=request.form.get("publisher", "").strip(),
                publication_date=request.form.get("publication_date", "").strip(),
                language=request.form.get("language", "").strip(),
                pages=positive_number(request.form.get("pages", "")),
                cover_id=positive_number(request.form.get("cover_id", "")),
            )
            action = request.form.get("action", "save")
            try:
                if action == "lookup":
                    if not book["isbn"]:
                        raise CopyFormError("Enter an ISBN before looking up the book.")
                elif not book["title"]:
                    raise CopyFormError("Enter a title.")
                if any(len(field) > 250 for field in (book["title"], book["author"], book["series"], book["publisher"])):
                    raise CopyFormError("Title, author, series and publisher must each be at most 250 characters.")
                if len(book["summary"]) > 5000:
                    raise CopyFormError("Summary is limited to 5,000 characters.")
                if any(len(field) > 80 for field in (book["genre"], book["format"], book["publication_date"], book["language"])):
                    raise CopyFormError("Genre, format, publication date and language are limited to 80 characters each.")
                if request.form.get("pages", "").strip() and book["pages"] is None:
                    raise CopyFormError("Enter a positive whole number for pages, or leave it blank.")
                if request.form.get("cover_id", "").strip() and book["cover_id"] is None:
                    raise CopyFormError("Enter a positive Open Library cover ID, or leave it blank.")
                if len(book["tags"]) > 30 or any(len(tag) > 60 for tag in book["tags"]):
                    raise CopyFormError("Use at most 30 tags, each at most 60 characters.")
                if book["isbn"]:
                    try:
                        book["isbn"] = normalize_isbn(book["isbn"])
                    except ValueError as exc:
                        raise CopyFormError(str(exc)) from exc
                if action == "lookup":
                    try:
                        match = lookup_isbn(book["isbn"])
                    except LookupUnavailable:
                        notice = "No book database could be reached right now. You can still enter the details manually."
                    else:
                        if match is None:
                            notice = "No book database found this ISBN. You can enter the details manually."
                        else:
                            book = fill_book_metadata(book, match)
                            lookup_result = "found"
                            notice = "ISBN found. Review the details and fill in anything left blank before saving."
                else:
                    with store.edit() as latest:
                        if copy_id is not None and copy_id not in latest["copies"]:
                            abort(404)
                        if book["location_id"] and parse_slot(book["location_id"], latest["units"]) is None:
                            raise CopyFormError("Choose a slot from the list, or leave the copy unplaced.")
                        if copy_id is None and request.form.get("allow_duplicate") != "yes":
                            if find_duplicate(book, latest["copies"].values()):
                                duplicate = True
                                raise CopyFormError("A matching book is already in the library.")
                        if copy_id is None:
                            book["added_on"] = date.today().isoformat()
                        elif added_on := latest["copies"][copy_id].get("added_on"):
                            book["added_on"] = added_on
                        latest["copies"][book["id"]] = book
            except CopyFormError as exc:
                error = str(exc)
                library = store.read()
            else:
                if action != "lookup":
                    flash("Copy updated." if copy_id is not None else "Copy added.", "success")
                    return redirect(url_for("catalog"))
        page = render_template(
            "copy.html",
            book=book,
            editing=copy_id is not None,
            error=error,
            duplicate=duplicate,
            notice=notice,
            lookup_result=lookup_result or ("failed" if request.form.get("action") == "lookup" else ""),
            reading=reading_for(library, g.user, copy_id or ""),
            reading_statuses=READING_STATUSES,
            note=library.get("notes", {}).get(g.user, {}).get(copy_id or "", ""),
            matches=(
                [
                    (item["id"], slot_label(item["location_id"], library) or "Unplaced")
                    for item in library["copies"].values() if item["isbn"] == book["isbn"]
                ] if book["isbn"] and request.form.get("action") == "lookup" else []
            ),
            slot_groups=slot_options(library),
            location_path=slot_label(book["location_id"], library),
            mini_map=mini_map(book["location_id"], library),
        )
        if error:
            return page, 409 if duplicate else 400
        return page

    @app.get("/copies/bulk")
    def bulk_add() -> str:
        library = store.read()
        slot = request.args.get("slot", "")
        if slot and parse_slot(slot, library["units"]) is None:
            abort(404, "That slot does not exist.")
        return render_template("bulk.html", slot=slot, location_path=slot_label(slot, library))

    @app.post("/copies/bulk/add")
    def bulk_add_copy() -> Response:
        slot = request.form.get("location_id", "")
        try:
            isbn = normalize_isbn(request.form.get("isbn", ""))
        except ValueError:
            return jsonify(status="failed", message="That is not a valid ISBN.")
        try:
            match = lookup_isbn(isbn)
        except LookupUnavailable:
            return jsonify(status="failed", isbn=isbn, message="No book database could be reached.")
        if match is None:
            return jsonify(status="failed", isbn=isbn, message="No book database found this ISBN.")
        book = fill_book_metadata(
            BookCopy(id=uuid4().hex, title="", author="", series="", isbn=isbn, tags=[], location_id=slot), match
        )
        with store.edit() as latest:
            if slot and parse_slot(slot, latest["units"]) is None:
                abort(404, "That slot does not exist.")
            book["added_on"] = date.today().isoformat()
            latest["copies"][book["id"]] = book
        return jsonify(status="added", isbn=isbn, title=book["title"], author=book["author"])

    @app.post("/copies/<copy_id>/delete")
    def delete_copy(copy_id: str) -> Response:
        with store.edit() as library:
            if copy_id not in library["copies"]:
                abort(404)
            if any(
                loan["copy_id"] == copy_id and not loan["returned"]
                for loan in library.get("loans", {}).values()
            ):
                abort(409, "Mark this copy returned before removing it.")
            del library["copies"][copy_id]
            for personal in (*library.get("reading", {}).values(), *library.get("notes", {}).values()):
                personal.pop(copy_id, None)
            for loan in library.get("loans", {}).values():
                if loan["copy_id"] == copy_id:
                    loan["copy_id"] = ""
        flash("Copy removed.", "success")
        return redirect(url_for("catalog"))

    register_shelves(app, store)
    register_workflows(app, store)
    register_backups(app, store, lambda: members(accounts.read(), g.household))
    register_todo(app, store)
    register_settings(app, store, accounts)
    return app
