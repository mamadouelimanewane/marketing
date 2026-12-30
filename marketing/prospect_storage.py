import json
from uuid import uuid4

from .launch_catalogue import LAUNCHES
from .source_catalogue import PROFILES, source_records
from .source_directory import url_key


DIRECTORY_SCHEMA = """CREATE TABLE IF NOT EXISTS prospect_source_directory (
    source_id INTEGER PRIMARY KEY REFERENCES prospect_sources(id),
    sector TEXT NOT NULL,
    acronym TEXT NOT NULL,
    directory_url TEXT NOT NULL,
    directory_status TEXT NOT NULL,
    origin TEXT NOT NULL
)"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS prospect_sources (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    country TEXT NOT NULL,
    category TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    terms_url TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('import', 'reference')),
    usage TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS client_profiles (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    slug TEXT NOT NULL,
    country TEXT NOT NULL,
    name TEXT NOT NULL,
    priority TEXT NOT NULL,
    organizations TEXT NOT NULL,
    user_role TEXT NOT NULL,
    decision_role TEXT NOT NULL,
    signal TEXT NOT NULL,
    question TEXT NOT NULL,
    sources TEXT NOT NULL,
    UNIQUE(product_id, slug)
);
CREATE UNIQUE INDEX IF NOT EXISTS client_profiles_name ON client_profiles(product_id, country, name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS prospects (
    id INTEGER PRIMARY KEY,
    country TEXT NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    sector TEXT NOT NULL,
    website TEXT NOT NULL,
    domain TEXT NOT NULL,
    registry_id TEXT NOT NULL,
    registry_key TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS prospects_name ON prospects(country, name_key);
CREATE INDEX IF NOT EXISTS prospects_domain ON prospects(country, domain) WHERE domain <> '';
CREATE UNIQUE INDEX IF NOT EXISTS prospects_registry ON prospects(country, registry_key) WHERE registry_key <> '';
CREATE TABLE IF NOT EXISTS prospect_observations (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id),
    source_id INTEGER NOT NULL REFERENCES prospect_sources(id),
    url TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    signal TEXT NOT NULL,
    fact TEXT NOT NULL,
    confidence TEXT NOT NULL,
    reference TEXT NOT NULL,
    publication_year TEXT NOT NULL,
    upstream TEXT NOT NULL,
    reported_name TEXT NOT NULL,
    UNIQUE(prospect_id, source_id, url, signal, fact, reference, publication_year)
);
CREATE INDEX IF NOT EXISTS observations_source ON prospect_observations(source_id, prospect_id);
CREATE TABLE IF NOT EXISTS prospect_imports (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES prospect_sources(id),
    format TEXT NOT NULL,
    payload TEXT NOT NULL,
    issues TEXT NOT NULL,
    rejected_count INTEGER NOT NULL,
    total INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    committed_at TEXT,
    result TEXT
);
"""


SOURCE_INSERT = """
    INSERT OR IGNORE INTO prospect_sources(slug, name, country, category, url, terms_url, mode, usage, checked_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def initialize_prospecting(db):
    db.executescript(SCHEMA)
    db.execute(DIRECTORY_SCHEMA)
    db.executemany(SOURCE_INSERT, source_records())
    pilot = db.execute("SELECT id FROM products WHERE name = 'Appeldoffres'").fetchone()
    if pilot:
        db.executemany("""
            INSERT OR IGNORE INTO client_profiles(product_id, country, slug, name, priority, organizations,
                user_role, decision_role, signal, question, sources) VALUES (?, 'SN', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, [(pilot["id"], *profile[:-1], json.dumps(profile[-1])) for profile in PROFILES])
    purge_expired(db)


def purge_expired(db):
    db.execute("""
        DELETE FROM prospect_imports WHERE committed_at IS NULL AND created_at < datetime('now', '-1 hour')
    """)


def list_sources(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'prospect_source_directory'").fetchone():
        return db.execute("""
            SELECT *, NULL AS sector, NULL AS acronym, NULL AS directory_url,
                NULL AS directory_status, NULL AS origin FROM prospect_sources ORDER BY id
        """).fetchall()
    return db.execute("""
        SELECT s.*, d.sector, d.acronym, d.directory_url, d.directory_status, d.origin
        FROM prospect_sources s LEFT JOIN prospect_source_directory d ON d.source_id = s.id
        ORDER BY s.id
    """).fetchall()


class ProspectStorage:
    def __init__(self, store):
        self.store = store

    def sources(self):
        with self.store.connect() as db:
            return list_sources(db)

    def add_directory(self, entries, origin, today):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(DIRECTORY_SCHEMA)
            existing = {url_key(row["url"]): row["id"] for row in db.execute("SELECT id, url FROM prospect_sources").fetchall()}
            for country, sector, name, acronym, url, status in entries:
                source_id = existing.get(url_key(url))
                if source_id is None:
                    source_id = db.execute("""
                        INSERT INTO prospect_sources(slug, name, country, category, url, terms_url, mode, usage, checked_at)
                        VALUES (?, ?, ?, 'association', ?, '', 'reference', ?, ?)
                    """, ("annuaire-" + uuid4().hex, name, country, url,
                          "Repérer les organisations et filières. Vérifier la source et les conditions avant toute réutilisation.",
                          today)).lastrowid
                db.execute("""
                    INSERT INTO prospect_source_directory(source_id, sector, acronym, directory_url, directory_status, origin)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET sector = excluded.sector, acronym = excluded.acronym,
                        directory_url = excluded.directory_url, directory_status = excluded.directory_status,
                        origin = excluded.origin
                """, (source_id, sector, acronym, url, status, origin))

    def add_source(self, name, country, url, usage, today):
        with self.store.connect() as db:
            db.execute("""
                INSERT INTO prospect_sources(slug, name, country, category, url, terms_url, mode, usage, checked_at)
                VALUES (?, ?, ?, 'other', ?, '', 'import', ?, ?)
            """, ("custom:" + url, name, country, url, usage, today))

    def profiles(self, product_id=0, country=""):
        with self.store.connect() as db:
            records = db.execute("""
                SELECT c.*, p.name AS product_name FROM client_profiles c
                JOIN products p ON p.id = c.product_id WHERE (? = 0 OR p.id = ?)
                AND (? = '' OR c.country = ?) ORDER BY p.id, c.id
            """, (product_id, product_id, country, country)).fetchall()
        return [{**dict(record), "sources": json.loads(record["sources"])} for record in records]

    def profile(self, profile_id):
        with self.store.connect() as db:
            record = db.execute("SELECT * FROM client_profiles WHERE id = ?", (profile_id,)).fetchone()
        return {**dict(record), "sources": json.loads(record["sources"])} if record else None

    def save_profile(self, fields, profile_id=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if profile_id is None:
                return db.execute("""
                    INSERT INTO client_profiles(product_id, slug, country, name, priority, organizations,
                        user_role, decision_role, signal, question, sources)
                    VALUES (:product_id, :slug, :country, :name, :priority, :organizations,
                        :user_role, :decision_role, :signal, :question, :sources)
                """, {**fields, "slug": uuid4().hex, "sources": json.dumps(fields["sources"])}).lastrowid
            db.execute("""
                UPDATE client_profiles SET name = :name, priority = :priority, organizations = :organizations,
                    user_role = :user_role, decision_role = :decision_role, signal = :signal, question = :question,
                    sources = :sources WHERE id = :id
            """, {**fields, "id": profile_id, "sources": json.dumps(fields["sources"])})
            return profile_id

    def prepare_launch(self, key):
        return self.prepare_launches((key,))[0]

    def prepare_launches(self, keys):
        launches = [(key, LAUNCHES[key]) for key in keys]
        required = {slug for _, launch in launches for slug in launch.sources}
        installed = []
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            available = {row["slug"] for row in db.execute("SELECT slug FROM prospect_sources").fetchall()}
            aliases = {}
            for source in source_records():
                slug, _, _, _, url, *_ = source
                if slug in required - available:
                    db.execute(SOURCE_INSERT, source)
                    registered = db.execute("SELECT slug, country FROM prospect_sources WHERE url = ?", (url,)).fetchone()
                    if registered and registered["country"] in {"", "SN"}:
                        aliases[slug] = registered["slug"]
            if required - available - aliases.keys():
                raise ValueError("Certaines sources du portefeuille sont introuvables.")
            for key, launch in launches:
                product = db.execute("SELECT id FROM products WHERE name = ?", (launch.name,)).fetchone()
                if product:
                    product_id = product["id"]
                else:
                    product_id = db.execute("""
                        INSERT INTO products(name, markets, audience, value, stage)
                        VALUES (?, 'Sénégal', ?, ?, ?)
                    """, (launch.name, launch.audience, launch.value, launch.stage)).lastrowid
                    self.store.audit(db, product_id, "Fiche de lancement préparée")
                if key != "appel" or not db.execute(
                    "SELECT 1 FROM client_profiles WHERE product_id = ? AND country = 'SN'", (product_id,)
                ).fetchone():
                    linked_sources = tuple(aliases.get(slug, slug) for slug in launch.sources)
                    db.execute("""
                        INSERT OR IGNORE INTO client_profiles(product_id, slug, country, name, priority, organizations,
                            user_role, decision_role, signal, question, sources)
                        VALUES (?, ?, 'SN', ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (product_id, f"launch-{key}", launch.profile, launch.priority, launch.audience, launch.user,
                          launch.buyer, launch.signal, launch.question, json.dumps(linked_sources)))
                installed.append(product_id)
        return installed

    def list_prospects(self, country, source_id, query, page):
        with self.store.connect() as db:
            clauses = """
                FROM prospects p WHERE (? = '' OR country = ?)
                AND (? = 0 OR EXISTS (SELECT 1 FROM prospect_observations so
                                    WHERE so.prospect_id = p.id AND so.source_id = ?))
                AND (? = '' OR instr(p.name_key, ?) > 0)
            """
            args = (country, country, source_id, source_id, query, query)
            total = db.execute("SELECT COUNT(*) " + clauses, args).fetchone()[0]
            records = db.execute("""
                SELECT p.*, (SELECT COUNT(*) FROM prospect_observations o WHERE o.prospect_id = p.id) AS observations
            """ + clauses + " ORDER BY p.name_key, p.id LIMIT 50 OFFSET ?", (*args, (page - 1) * 50)).fetchall()
            return records, total

    def dossier(self, prospect_id):
        with self.store.connect() as db:
            prospect = db.execute("SELECT * FROM prospects WHERE id = ?", (prospect_id,)).fetchone()
            observations = db.execute("""
                SELECT o.*, s.name AS source_name FROM prospect_observations o
                JOIN prospect_sources s ON s.id = o.source_id
                WHERE o.prospect_id = ? ORDER BY o.last_seen DESC, o.id DESC
            """, (prospect_id,)).fetchall()
            return prospect, observations

    def stage(self, source_id, kind, rows, issues, rejected_count, total):
        with self.store.connect() as db:
            purge_expired(db)
            return db.execute("""
                INSERT INTO prospect_imports(source_id, format, payload, issues, rejected_count, total)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (source_id, kind, json.dumps(rows), json.dumps(issues), rejected_count, total)).lastrowid

    def batch(self, batch_id):
        with self.store.connect() as db:
            purge_expired(db)
            record = batch_record(db, batch_id)
            if record is None or record["committed_at"]:
                return record, [], json.loads(record["result"]) if record else None
            prepared = json.loads(record["payload"])
            db.execute("SAVEPOINT preview")
            stats, outcomes, _ = apply_rows(db, record["source_id"], prepared)
            db.execute("ROLLBACK TO preview")
            db.execute("RELEASE preview")
            return record, outcomes, stats

    def commit(self, batch_id):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            purge_expired(db)
            record = batch_record(db, batch_id)
            if record is None:
                return False
            if record["committed_at"]:
                return True
            if record["mode"] != "import":
                return False
            stats, _, conflicts = apply_rows(db, record["source_id"], json.loads(record["payload"]))
            db.execute("""
                UPDATE prospect_imports SET committed_at = CURRENT_TIMESTAMP, payload = '[]',
                    result = ? WHERE id = ?
            """, (json.dumps({**stats, "conflicts": conflicts}), batch_id))
            return True

    def discard(self, batch_id):
        with self.store.connect() as db:
            db.execute("DELETE FROM prospect_imports WHERE id = ? AND committed_at IS NULL", (batch_id,))


def batch_record(db, batch_id):
    return db.execute("""
        SELECT b.*, s.name AS source_name, s.mode FROM prospect_imports b
        JOIN prospect_sources s ON s.id = b.source_id WHERE b.id = ?
    """, (batch_id,)).fetchone()


def reconcile(db, row):
    candidates = db.execute("""
        SELECT * FROM prospects WHERE country = :country AND (name_key = :name_key
            OR (registry_key <> '' AND registry_key = :registry_key)
            OR (domain <> '' AND domain = :domain))
    """, row).fetchall()
    if not candidates:
        return None, ""
    if len(candidates) > 1:
        return None, "Plusieurs fiches correspondent à ce nom, identifiant ou domaine."
    match = candidates[0]
    if match["registry_key"] and row["registry_key"]:
        if match["registry_key"] == row["registry_key"]:
            return match, ""
        return None, "Identifiants différents pour une fiche proche."
    if match["name_key"] != row["name_key"]:
        return None, "Domaine partagé par deux noms différents. Confirmez l’identifiant."
    if match["domain"] and row["domain"] and match["domain"] != row["domain"]:
        return None, "Deux domaines différents pour un même nom. Confirmez l’identifiant."
    return match, ""


def apply_rows(db, source_id, rows):
    stats = {"created": 0, "linked": 0, "duplicates": 0, "ambiguous": 0}
    outcomes, conflicts = [], []
    for row in rows:
        match, conflict = reconcile(db, row)
        if conflict:
            stats["ambiguous"] += 1
            conflicts.append({"number": row["number"], "name": row["name"], "message": conflict})
            outcomes.append({**row, "outcome": "Conflit", "conflict": conflict})
            continue
        if match:
            prospect_id = match["id"]
            db.execute("""
                UPDATE prospects SET
                    sector = COALESCE(NULLIF(sector, ''), :sector),
                    website = COALESCE(NULLIF(website, ''), :website),
                    domain = COALESCE(NULLIF(domain, ''), :domain),
                    registry_id = COALESCE(NULLIF(registry_id, ''), :registry_id),
                    registry_key = COALESCE(NULLIF(registry_key, ''), :registry_key)
                WHERE id = :prospect_id
            """, {**row, "prospect_id": prospect_id})
        else:
            prospect_id = db.execute("""
                INSERT INTO prospects(country, name, name_key, sector, website, domain, registry_id, registry_key)
                VALUES (:country, :name, :name_key, :sector, :website, :domain, :registry_id, :registry_key)
            """, row).lastrowid
        cursor = db.execute("""
            INSERT INTO prospect_observations(prospect_id, source_id, url, observed_at, last_seen, signal, fact,
                confidence, reference, publication_year, upstream, reported_name)
            VALUES (:prospect_id, :source_id, :url, :observed_at, :observed_at, :signal, :fact,
                :confidence, :reference, :publication_year, :upstream, :name)
            ON CONFLICT(prospect_id, source_id, url, signal, fact, reference, publication_year)
            DO NOTHING
        """, {**row, "source_id": source_id, "prospect_id": prospect_id})
        if not cursor.rowcount:
            db.execute("""
                UPDATE prospect_observations SET last_seen = MAX(last_seen, :observed_at),
                    observed_at = MIN(observed_at, :observed_at)
                WHERE prospect_id = :prospect_id AND source_id = :source_id AND url = :url
                    AND signal = :signal AND fact = :fact AND reference = :reference
                    AND publication_year = :publication_year
            """, {**row, "source_id": source_id, "prospect_id": prospect_id})
            stats["duplicates"] += 1
            outcome = "Preuve déjà enregistrée"
        elif match:
            stats["linked"] += 1
            outcome = "Preuve ajoutée à une fiche"
        else:
            stats["created"] += 1
            outcome = "Nouvelle fiche"
        outcomes.append({**row, "outcome": outcome})
    return stats, outcomes, conflicts
