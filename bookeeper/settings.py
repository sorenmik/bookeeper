"""Household settings for admins: members and their roles, library preferences, and backups."""
from flask import Blueprint, Flask, Response, abort, flash, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from .accounts import (
    MIN_PASSWORD, ROLES, AccountError, AccountStore, add_account, check_password, forget_member, members,
    remove_account, set_password_hash, set_role, valid_name,
)
from .places import DEFAULT_CAPACITY
from .shelves import whole
from .storage import Store


def register_settings(app: Flask, store: Store, accounts: AccountStore) -> None:
    pages = Blueprint("settings", __name__, url_prefix="/settings")

    @pages.before_request
    def admin_only() -> None:
        # Everyone has the page for their own account; the household sections are for admins.
        if request.endpoint != "settings.index" and not g.admin:
            abort(403, "Only household admins can change settings.")

    def done(message: str) -> Response:
        flash(message, "success")
        return redirect(url_for("settings.index"))

    def member(username: str) -> str:
        """A username from this household. Members of other households look the same as unknown names."""
        name = username.lower()
        if name not in members(accounts.read(), g.household):
            abort(404, "That member does not exist.")
        return name

    def account_action(action) -> None:  # type: ignore[no-untyped-def]
        try:
            action()
        except AccountError as exc:
            abort(409, str(exc))

    @pages.get("")
    def index() -> str:
        if not g.admin:
            return render_template("settings.html")
        data = accounts.read()
        return render_template(
            "settings.html",
            # Admins first, then everyone else alphabetically.
            members=sorted(members(data, g.household).items(), key=lambda item: (item[1]["role"] != "admin", item[0])),
            roles=ROLES,
            min_password=MIN_PASSWORD,
            capacity=store.read().get("slot_capacity", DEFAULT_CAPACITY),
        )

    @pages.post("/users")
    def add_user() -> Response:
        role = request.form.get("role", "user")
        password = request.form.get("password", "")

        def work() -> None:
            name = valid_name(request.form.get("username", "")[:40])
            check_password(password)
            password_hash = generate_password_hash(password)
            with accounts.edit() as data:
                add_account(data, name, password_hash, g.household, role)  # type: ignore[arg-type]
        account_action(work)
        return done("Member added. They can sign in now.")

    @pages.post("/users/<username>/role")
    def change_role(username: str) -> Response:
        name = member(username)
        role = request.form.get("role", "")

        def work() -> None:
            with accounts.edit() as data:
                set_role(data, name, role)  # type: ignore[arg-type]
        account_action(work)
        return done(f"{name} is now {'an admin' if role == 'admin' else 'a regular member'}.")

    @pages.post("/users/<username>/password")
    def change_password(username: str) -> Response:
        name = member(username)
        password = request.form.get("password", "")

        def work() -> None:
            check_password(password)
            password_hash = generate_password_hash(password)
            with accounts.edit() as data:
                set_password_hash(data, name, password_hash)
        account_action(work)
        if name == g.user:
            flash("Password changed. Sign in again with the new password.", "success")
            return redirect(url_for("login"))
        return done(f"Password changed for {name}. They have been signed out everywhere.")

    @pages.post("/users/<username>/remove")
    def remove_user(username: str) -> Response:
        name = member(username)
        if name == g.user:
            abort(409, "You cannot remove your own sign-in. Ask another admin.")
        if request.form.get("confirm") != "yes":
            abort(400, "Confirm that you want to remove this member.")

        def work() -> None:
            with accounts.edit() as data:
                remove_account(data, name)
        account_action(work)
        with store.edit() as library:
            forget_member(library, name)
        return done(f"{name} was removed together with their wishlist, notes and reading history.")

    @pages.post("/household")
    def rename_household() -> Response:
        title = request.form.get("name", "").strip()
        if not title or len(title) > 80:
            abort(400, "Household names must be between 1 and 80 characters.")
        with accounts.edit() as data:
            data["households"][g.household]["name"] = title
        return done("Household renamed.")

    @pages.post("/capacity")
    def capacity() -> Response:
        value = whole(request.form.get("capacity", ""), 1, 9999, "Capacity")
        with store.edit() as library:
            library["slot_capacity"] = value
        return done(f"Slots now look full at {value} books.")

    app.register_blueprint(pages)
