"""SQLite-compatible storage for the private Vercel deployment."""

from collections.abc import Mapping
from contextlib import contextmanager
import re
import sqlite3
from urllib.parse import urlsplit

import libsql

from .storage import Storage


NAMED_PARAMETER = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


class Row(dict):
    def __init__(self, columns, values):
        super().__init__(zip(columns, values))
        self.values_by_position = values

    def __getitem__(self, key):
        if isinstance(key, int):
            return self.values_by_position[key]
        return super().__getitem__(key)


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor
        self.columns = [item[0] for item in (cursor.description or ())]
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount

    def fetchone(self):
        record = self.cursor.fetchone()
        return None if record is None else Row(self.columns, record)

    def fetchall(self):
        return [Row(self.columns, record) for record in self.cursor.fetchall()]


class Connection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, parameters=()):
        if isinstance(parameters, Mapping):
            names = NAMED_PARAMETER.findall(sql)
            sql = NAMED_PARAMETER.sub("?", sql)
            parameters = tuple(parameters[name] for name in names)
        try:
            return Cursor(self.connection.execute(sql, tuple(parameters)))
        except (ValueError, libsql.Error) as error:
            if "constraint failed" in str(error).lower():
                raise sqlite3.IntegrityError(str(error)) from None
            raise sqlite3.OperationalError("Opération de stockage Turso indisponible.") from None


class TursoStorage(Storage):
    def __init__(self, url, token):
        origin = urlsplit(url)
        if (origin.scheme not in {"libsql", "https"} or not origin.hostname
                or not origin.hostname.endswith(".turso.io") or origin.username or origin.password
                or origin.port is not None or origin.path not in {"", "/"} or origin.query or origin.fragment
                or not token):
            raise ValueError("Configuration Turso invalide.")
        super().__init__(None)
        self.url = url
        self.token = token

    @contextmanager
    def connect(self):
        try:
            raw = libsql.connect(database=self.url, auth_token=self.token)
        except (ValueError, libsql.Error):
            raise sqlite3.OperationalError("Connexion Turso indisponible.") from None
        try:
            with raw:
                connection = Connection(raw)
                connection.execute("PRAGMA foreign_keys = ON")
                yield connection
        finally:
            raw.close()
