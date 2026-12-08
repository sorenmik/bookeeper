"""Sign-ins and households.

Every household has its own folder with its own library file, so nothing is shared between households.
The accounts file only records who may sign in, which household they belong to, and their role.
"""
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal, TypedDict

from flask import g

from .storage import JsonFile, Library, Store, write_json

Role = Literal["admin", "user"]
ROLES: tuple[Role, ...] = ("admin", "user")
MIN_PASSWORD = 12
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
DEFAULT_HOUSEHOLD = "home"


class Account(TypedDict):
    password: str
    household: str
    role: Role


class Household(TypedDict):
    name: str


class Accounts(TypedDict):
    session_key: str
    households: dict[str, Household]
    users: dict[str, Account]
    sessions: dict[str, str]


class AccountError(ValueError):
    pass


class AccountStore(JsonFile[Accounts]):
    name = "accounts"

    def empty(self) -> Accounts:
        return {"session_key": "", "households": {}, "users": {}, "sessions": {}}

    def upgrade(self, data: Accounts) -> Accounts:
        for key, value in self.empty().items():
            data.setdefault(key, value)  # type: ignore[misc]
        return data


def valid_name(value: str, what: str = "username") -> str:
    value = value.strip().lower()
    if not NAME.fullmatch(value):
        raise AccountError(f"Use 1 to 40 letters, digits, dots, dashes or underscores for the {what}.")
    return value


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"Use a password of at least {MIN_PASSWORD} characters.")


def members(data: Accounts, household: str) -> dict[str, Account]:
    return {name: account for name, account in data["users"].items() if account["household"] == household}


def add_account(data: Accounts, username: str, password_hash: str, household: str, role: Role) -> None:
    if household not in data["households"]:
        raise AccountError("That household does not exist.")
    if role not in ROLES:
        raise AccountError("Choose admin or user.")
    # Usernames are unique across all households because signing in only asks for a username.
    if username in data["users"]:
        raise AccountError("That username is already taken.")
    data["users"][username] = {"password": password_hash, "household": household, "role": role}


def existing(data: Accounts, username: str) -> Account:
    account = data["users"].get(username)
    if account is None:
        raise AccountError("That username does not exist.")
    return account


def set_role(data: Accounts, username: str, role: Role) -> None:
    account = existing(data, username)
    if role not in ROLES:
        raise AccountError("Choose admin or user.")
    if account["role"] == "admin" and role != "admin" and _last_admin(data, username):
        raise AccountError("A household needs at least one admin. Make someone else an admin first.")
    account["role"] = role


def set_password_hash(data: Accounts, username: str, password_hash: str) -> None:
    existing(data, username)["password"] = password_hash
    data["sessions"].pop(username, None)


def remove_account(data: Accounts, username: str) -> str:
    """Delete a sign-in and return its household. The last admin can only go when nobody else is left."""
    account = existing(data, username)
    others = [name for name in members(data, account["household"]) if name != username]
    if others and account["role"] == "admin" and _last_admin(data, username):
        raise AccountError("A household needs at least one admin. Make someone else an admin first.")
    del data["users"][username]
    data["sessions"].pop(username, None)
    return account["household"]


def _last_admin(data: Accounts, username: str) -> bool:
    household = data["users"][username]["household"]
    return not any(
        account["role"] == "admin" and name != username for name, account in members(data, household).items()
    )


def forget_member(library: Library, username: str) -> None:
    """Remove a former member's personal lists from their household library."""
    for table in ("wishlists", "notes", "reading"):
        library.get(table, {}).pop(username, None)  # type: ignore[attr-defined]


class Households:
    """Finds each household's own library store."""

    def __init__(self, data_dir: Path):
        self.root = data_dir / "households"
        self.removed = data_dir / "removed-households"
        self._stores: dict[str, Store] = {}
        self._lock = Lock()

    def store(self, household: str) -> Store:
        if not NAME.fullmatch(household):
            raise AccountError("Invalid household.")
        with self._lock:
            if household not in self._stores:
                self._stores[household] = Store(self.root / household)
            return self._stores[household]

    def retire(self, household: str) -> Path | None:
        """Move a removed household's folder aside instead of deleting it, so a mistake can be undone by hand."""
        folder = self.root / valid_name(household, "household")
        with self._lock:
            self._stores.pop(household, None)
        if not folder.exists():
            return None
        self.removed.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self.removed / f"{household}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}"
        folder.replace(target)
        return target


class CurrentStore(Store):
    """The signed-in member's household library. Every request only ever sees its own household's file."""

    def __init__(self, households: Households):  # noqa: super().__init__ is deliberately not called
        self.households = households

    def current(self) -> Store:
        household = g.get("household")
        if not household:
            raise RuntimeError("No household is signed in for this request.")
        return self.households.store(household)

    @property  # type: ignore[override]
    def path(self) -> Path:
        return self.current().path

    @property  # type: ignore[override]
    def lock(self):  # type: ignore[no-untyped-def]
        return self.current().lock

    def read(self) -> Library:
        return self.current().read()

    @contextmanager
    def edit(self) -> Iterator[Library]:
        with self.current().edit() as library:
            yield library


def migrate_single_library(data_dir: Path, accounts: AccountStore, households: Households) -> None:
    """Turn a library.json from before households into the default household plus the accounts file.

    The first account becomes the household admin and keeps the previously shared reading history.
    The old file is kept as library.json.migrated.
    """
    legacy = data_dir / "library.json"
    with accounts.lock:
        if accounts.path.exists() or not legacy.exists():
            return
        with legacy.open(encoding="utf-8") as file:
            old = json.load(file)
        users: dict[str, str] = old.pop("users", {})
        sessions: dict[str, str] = old.pop("sessions", {})
        session_key: str = old.pop("session_key", "")
        names = list(users)
        reading = old.pop("reading", {})
        if reading and names:
            old["reading"] = {names[0]: reading}
        data: Accounts = {"session_key": session_key, "households": {}, "users": {}, "sessions": sessions}
        if names or old.get("copies"):
            store = households.store(DEFAULT_HOUSEHOLD)
            with store.lock:
                write_json(store.path, old)
            snapshots = data_dir / "snapshots"
            if snapshots.is_dir():
                snapshots.replace(store.path.parent / "snapshots")
            data["households"][DEFAULT_HOUSEHOLD] = {"name": "Home"}
            for index, name in enumerate(names):
                data["users"][name] = {
                    "password": users[name], "household": DEFAULT_HOUSEHOLD, "role": "admin" if index == 0 else "user",
                }
        write_json(accounts.path, data)
        legacy.replace(legacy.with_name("library.json.migrated"))
