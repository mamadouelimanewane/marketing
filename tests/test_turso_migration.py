from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import libsql

from marketing.storage import Storage
from marketing.turso_storage import Connection, TursoStorage
from marketing.whatsapp_storage import initialize as initialize_whatsapp
from scripts.migrate_turso import migrate


class TestDatabase(TursoStorage):
    def __init__(self, filename):
        self.filename = str(filename)

    @contextmanager
    def connect(self):
        raw = libsql.connect(self.filename)
        try:
            with raw:
                db = Connection(raw)
                db.execute("PRAGMA foreign_keys = ON")
                yield db
        finally:
            raw.close()


class TursoMigrationTests(unittest.TestCase):
    def test_copy_preserves_data_and_leaves_google_credential_local(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        source = Storage(directory / "source.db")
        target = TestDatabase(directory / "target.db")
        source.initialize()
        source.add_product("Produit de migration")
        with source.connect() as db:
            db.execute("INSERT INTO gmail_connection(id, email, refresh_secret) VALUES (1, ?, ?)",
                       ("example@example.test", b"windows-only"))

        counts = migrate(source.path, target)
        self.assertEqual(counts["products"], 2)
        self.assertEqual(counts["gmail_connection"], 0)
        with target.connect() as db:
            row = db.execute("SELECT id, name FROM products WHERE name = :name", {"name": "Produit de migration"}).fetchone()
            self.assertEqual(row[0], row["id"])
            self.assertEqual(dict(row)["name"], "Produit de migration")
            self.assertIsNone(db.execute("SELECT email FROM gmail_connection").fetchone())
        with self.assertRaisesRegex(RuntimeError, "contient déjà des tables"):
            migrate(source.path, target)
        initialize_whatsapp(target)
        initialize_whatsapp(target)
        with target.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM whatsapp_versions").fetchone()[0], 0)
        with source.connect() as db:
            self.assertEqual(db.execute("SELECT refresh_secret FROM gmail_connection").fetchone()[0], b"windows-only")
