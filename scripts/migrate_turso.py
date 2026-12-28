"""Copy a consistent local CRM snapshot into an empty Torodo database."""

import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from marketing.gmail_transport import OAUTH_SCHEMA
from marketing.turso_storage import TursoStorage


LOCAL_CREDENTIAL_TABLES = {"gmail_connection", "gmail_oauth_pending"}


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def write_table(target, source, name):
    if name in LOCAL_CREDENTIAL_TABLES:
        return 0
    table = identifier(name)
    cursor = source.execute(f"SELECT * FROM {table}")
    width = len(cursor.description)
    values = "(" + ", ".join("?" for _ in range(width)) + ")"
    count = 0
    while rows := cursor.fetchmany(min(20, 480 // width)):
        slots = ", ".join([values] * len(rows))
        target.execute(f"INSERT INTO {table} VALUES {slots}", tuple(item for row in rows for item in row))
        count += len(rows)
    return count


def verify(target, source, tables):
    counts = {}
    for name, _ in tables:
        table = identifier(name)
        sql = f"SELECT * FROM {table} ORDER BY rowid"
        expected = [] if name in LOCAL_CREDENTIAL_TABLES else source.execute(sql).fetchall()
        received = [row.values_by_position for row in target.execute(sql).fetchall()]
        if list(map(tuple, received)) != expected:
            raise RuntimeError(f"Le contrôle de la table {name} a échoué.")
        counts[name] = len(expected)
    return counts


def migrate(database, remote):
    # SQLite backs up a consistent snapshot even while the local agents run.
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as live, \
            closing(sqlite3.connect(":memory:")) as snapshot:
        live.backup(snapshot)
        if snapshot.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("La base locale contient des références invalides.")
        if snapshot.execute("SELECT 1 FROM gmail_attempts WHERE state = 'pending'").fetchone():
            raise RuntimeError("Un envoi Gmail est encore en cours. Attendez son état définitif.")
        tables = snapshot.execute("""
            SELECT name, sql FROM sqlite_schema
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid
        """).fetchall()
        indexes = snapshot.execute("SELECT sql FROM sqlite_schema WHERE type = 'index' AND sql IS NOT NULL").fetchall()
        with remote.connect() as target:
            target.execute("BEGIN IMMEDIATE")
            current = target.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type = 'table'").fetchone()[0]
            if current:
                raise RuntimeError("La destination contient déjà des tables. La copie est interrompue.")
            target.execute("PRAGMA defer_foreign_keys = ON")
            for _, ddl in tables:
                target.execute(ddl)
            for name, _ in tables:
                write_table(target, snapshot, name)
            for (ddl,) in indexes:
                target.execute(ddl)
            target.execute(OAUTH_SCHEMA)
            if target.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("La copie contient des références invalides.")
        with remote.connect() as target:
            return verify(target, snapshot, tables)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    options = parser.parse_args()
    store = TursoStorage(os.environ["TURSO_DATABASE_URL"], os.environ["TURSO_AUTH_TOKEN"])
    counts = migrate(options.database, store)
    print(f"{len(counts)} tables vérifiées, {sum(counts.values())} lignes transférées.")
    for name in ("products", "prospects", "opportunities", "outreach_drafts", "gmail_attempts", "demo_spaces"):
        print(f"{name}: {counts[name]}")


if __name__ == "__main__":
    main()
