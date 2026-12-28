from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .crm_storage import SCHEMA as CRM_SCHEMA
from .demo_storage import SCHEMA as DEMO_SCHEMA
from .directory import SCHEMA as DIRECTORY_SCHEMA
from .gmail_transport import SCHEMA as PROVIDER_SCHEMA
from .gmail_transport import OAUTH_SCHEMA
from .outreach_storage import SCHEMA as OUTREACH_SCHEMA
from .prospect_storage import initialize_prospecting
from .strategy import SCHEMA as STRATEGY_SCHEMA
from .worker import SCHEMA as WORKER_SCHEMA


SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    stage TEXT NOT NULL DEFAULT 'À vérifier',
    value TEXT NOT NULL DEFAULT '',
    audience TEXT NOT NULL DEFAULT '',
    markets TEXT NOT NULL DEFAULT '',
    pricing TEXT NOT NULL DEFAULT '',
    demo_url TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    root TEXT NOT NULL,
    scanned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    path TEXT NOT NULL,
    status TEXT NOT NULL,
    digest TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    line INTEGER NOT NULL,
    excerpt TEXT NOT NULL,
    claim TEXT,
    approved_at TEXT
);
CREATE INDEX IF NOT EXISTS scans_product ON scans(product_id, id);
CREATE INDEX IF NOT EXISTS files_scan ON files(scan_id);
CREATE INDEX IF NOT EXISTS evidence_file ON evidence(file_id);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    action TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class Storage:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)
            db.execute("""
                INSERT INTO products(name, markets)
                SELECT 'Appeldoffres', 'Sénégal' WHERE NOT EXISTS (SELECT 1 FROM products)
            """)
            initialize_prospecting(db)
            db.executescript(CRM_SCHEMA)
            db.executescript(DEMO_SCHEMA)
            db.executescript(STRATEGY_SCHEMA)
            db.executescript(OUTREACH_SCHEMA)
            db.executescript(DIRECTORY_SCHEMA)
            db.executescript(PROVIDER_SCHEMA)
            db.executescript(OAUTH_SCHEMA)
            db.executescript(WORKER_SCHEMA)

    def catalogue(self):
        with self.connect() as db:
            return db.execute("""
                SELECT p.*, s.scanned_at,
                    (SELECT COUNT(*) FROM evidence e JOIN files f ON e.file_id = f.id
                     WHERE f.scan_id = s.id AND e.approved_at IS NOT NULL) AS approved,
                    (SELECT COUNT(*) FROM evidence e JOIN files f ON e.file_id = f.id
                     WHERE f.scan_id = s.id AND e.approved_at IS NULL) AS pending
                FROM products p
                LEFT JOIN scans s ON s.id = (SELECT MAX(id) FROM scans WHERE product_id = p.id)
                ORDER BY p.id
            """).fetchall()

    def add_product(self, name):
        with self.connect() as db:
            product_id = db.execute("INSERT INTO products(name) VALUES (?)", (name,)).lastrowid
            self.audit(db, product_id, "Produit ajouté")
            return product_id

    def update_product(self, product_id, profile):
        with self.connect() as db:
            db.execute("""
                UPDATE products SET name = :name, stage = :stage, value = :value,
                    audience = :audience, markets = :markets, pricing = :pricing, demo_url = :demo_url
                WHERE id = :product_id
            """, {**profile, "product_id": product_id})
            self.audit(db, product_id, "Fiche mise à jour")

    def dossier(self, product_id, requested_scan=None):
        with self.connect() as db:
            product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            scans = db.execute(
                "SELECT * FROM scans WHERE product_id = ? ORDER BY id DESC", (product_id,)
            ).fetchall()
            current = scans[0] if scans else None
            selected = next((row for row in scans if row["id"] == requested_scan), None)
            if requested_scan is None:
                selected = current
            files = {}
            previous = ()
            if selected:
                rows = db.execute("SELECT * FROM files WHERE scan_id = ? ORDER BY id", (selected["id"],))
                files = {row["id"]: {**dict(row), "excerpts": []} for row in rows}
                excerpts = db.execute("""
                    SELECT e.* FROM evidence e JOIN files f ON e.file_id = f.id
                    WHERE f.scan_id = ? ORDER BY e.id
                """, (selected["id"],))
                for excerpt in excerpts:
                    files[excerpt["file_id"]]["excerpts"].append(excerpt)
                earlier = next((row for row in scans if row["id"] < selected["id"]), None)
                if earlier and earlier["root"] == selected["root"]:
                    previous = db.execute(
                        "SELECT path, digest FROM files WHERE scan_id = ? AND digest IS NOT NULL",
                        (earlier["id"],),
                    ).fetchall()
            return product, scans, current, selected, list(files.values()), previous

    def save_scan(self, product_id, root, findings):
        with self.connect() as db:
            scan_id = db.execute(
                "INSERT INTO scans(product_id, root) VALUES (?, ?)", (product_id, str(root))
            ).lastrowid
            for finding in findings:
                file_id = db.execute("""
                    INSERT INTO files(scan_id, path, status, digest) VALUES (?, ?, ?, ?)
                """, (scan_id, finding.path, finding.status, finding.digest)).lastrowid
                db.executemany("""
                    INSERT INTO evidence(file_id, line, excerpt) VALUES (?, ?, ?)
                """, [(file_id, item.line, item.text) for item in finding.excerpts])
            self.audit(db, product_id, "Analyse enregistrée")

    def review(self, product_id, evidence_id, claim):
        with self.connect() as db:
            result = db.execute("""
                UPDATE evidence SET claim = ?, approved_at = CASE WHEN ? IS NULL THEN NULL
                    ELSE CURRENT_TIMESTAMP END
                WHERE id = ? AND file_id IN (
                    SELECT id FROM files WHERE scan_id = (SELECT MAX(id) FROM scans WHERE product_id = ?)
                )
            """, (claim, claim, evidence_id, product_id))
            if result.rowcount:
                self.audit(db, product_id, "Capacité validée" if claim else "Validation retirée")
            return bool(result.rowcount)

    @staticmethod
    def audit(db, product_id, action):
        db.execute("INSERT INTO audit(product_id, action) VALUES (?, ?)", (product_id, action))
