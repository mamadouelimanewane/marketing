from datetime import date

from .qualification import score_factors


PIPELINE = {
    "review": "À qualifier", "qualified": "Qualifié", "contacted": "Contacté",
    "discussion": "En discussion", "demo": "Démo", "offer": "Offre",
    "won": "Gagné", "lost": "Perdu",
}
CLOSED = {"won", "lost"}
REPLY_ACTIVITY = "Réponse du prospect consignée"
TASK_TYPES = {
    "research": "Vérification", "followup": "Relance", "call": "Appel",
    "email": "Courriel", "meeting": "Rendez-vous", "demo": "Démo", "other": "Autre",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    prospect_id INTEGER NOT NULL REFERENCES prospects(id),
    profile_id INTEGER NOT NULL REFERENCES client_profiles(id),
    stage TEXT NOT NULL DEFAULT 'review',
    stage_revision INTEGER NOT NULL DEFAULT 0,
    closure_note TEXT NOT NULL DEFAULT '',
    closed_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(product_id, prospect_id)
);
CREATE TABLE IF NOT EXISTS qualifications (
    opportunity_id INTEGER PRIMARY KEY REFERENCES opportunities(id),
    fit_level TEXT NOT NULL,
    fit_observation INTEGER REFERENCES prospect_observations(id),
    fit_reason TEXT NOT NULL,
    signal_observation INTEGER REFERENCES prospect_observations(id),
    signal_reason TEXT NOT NULL,
    capacity_evidence INTEGER REFERENCES evidence(id),
    capacity_claim TEXT NOT NULL,
    capability_reason TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS crm_tasks (
    id INTEGER PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    due_on TEXT NOT NULL,
    completed_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS crm_tasks_open ON crm_tasks(opportunity_id, due_on, id) WHERE completed_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS crm_tasks_pending_identity
    ON crm_tasks(opportunity_id, kind, title, due_on) WHERE completed_at IS NULL;
CREATE TABLE IF NOT EXISTS crm_activity (
    id INTEGER PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS crm_activity_opportunity ON crm_activity(opportunity_id, id);
"""

OPPORTUNITIES = """
    SELECT o.*, p.name AS product_name, a.name AS prospect_name, a.country,
           c.name AS profile_name,
           q.fit_level, q.fit_reason, q.signal_reason, q.capability_reason, q.hypothesis, q.updated_at,
           fo.id AS fit_id, fo.fact AS fit_fact, fo.url AS fit_url,
           so.id AS signal_id, so.fact AS signal_fact, so.url AS signal_url, so.signal AS signal_kind,
           so.confidence AS signal_confidence, so.last_seen AS signal_seen, so.publication_year AS signal_year,
           e.id AS capability_id, e.claim AS capability_claim, f.path AS capability_path, e.line AS capability_line,
           (e.approved_at IS NOT NULL AND e.claim = q.capacity_claim AND
            f.scan_id = (SELECT MAX(id) FROM scans WHERE product_id = o.product_id)) AS capability_active,
           t.title AS next_title, t.due_on AS next_due, t.kind AS next_kind,
           (SELECT COUNT(*) FROM demo_spaces ds WHERE ds.opportunity_id = o.id AND ds.activated_at IS NOT NULL) AS demos_activated
    FROM opportunities o JOIN products p ON p.id = o.product_id
    JOIN prospects a ON a.id = o.prospect_id JOIN client_profiles c ON c.id = o.profile_id
    LEFT JOIN qualifications q ON q.opportunity_id = o.id
    LEFT JOIN prospect_observations fo ON fo.id = q.fit_observation
    LEFT JOIN prospect_observations so ON so.id = q.signal_observation
    LEFT JOIN evidence e ON e.id = q.capacity_evidence
    LEFT JOIN files f ON f.id = e.file_id
    LEFT JOIN crm_tasks t ON t.id = (
        SELECT id FROM crm_tasks WHERE opportunity_id = o.id AND completed_at IS NULL ORDER BY due_on, id LIMIT 1
    )
"""


class CRMProblem(ValueError):
    pass


def activity(db, opportunity_id, action, detail):
    db.execute("INSERT INTO crm_activity(opportunity_id, action, detail) VALUES (?, ?, ?)",
               (opportunity_id, action, detail))


def active_capacities(db, product_id):
    return db.execute("""
        SELECT e.id, e.claim, e.line, f.path FROM evidence e JOIN files f ON f.id = e.file_id
        WHERE e.approved_at IS NOT NULL AND f.scan_id = (
            SELECT MAX(id) FROM scans WHERE product_id = ?
        ) ORDER BY f.id, e.line
    """, (product_id,)).fetchall()


def record_task(db, opportunity_id, kind, title, due):
    result = db.execute("""
        INSERT INTO crm_tasks(opportunity_id, kind, title, due_on) VALUES (?, ?, ?, ?)
        ON CONFLICT(opportunity_id, kind, title, due_on) WHERE completed_at IS NULL DO NOTHING
    """, (opportunity_id, kind, title, due))
    if result.rowcount:
        activity(db, opportunity_id, "Action planifiée", f"{TASK_TYPES[kind]} · {title} · {due}")


def open_opportunity(db, prospect_id, profile_id):
    profile = db.execute("""
        SELECT c.id, c.product_id FROM client_profiles c JOIN prospects p ON p.country = c.country
        WHERE p.id = ? AND c.id = ?
    """, (prospect_id, profile_id)).fetchone()
    if profile is None:
        raise CRMProblem("Choisissez un profil client compatible avec le pays du prospect.")
    existing = db.execute("SELECT id FROM opportunities WHERE product_id = ? AND prospect_id = ?",
                          (profile["product_id"], prospect_id)).fetchone()
    if existing:
        return existing["id"], False
    opportunity_id = db.execute("""
        INSERT INTO opportunities(product_id, prospect_id, profile_id) VALUES (?, ?, ?)
    """, (profile["product_id"], prospect_id, profile_id)).lastrowid
    activity(db, opportunity_id, "Opportunité ouverte", PIPELINE["review"])
    return opportunity_id, True


class CRMStorage:
    def __init__(self, store):
        self.store = store

    def for_prospect(self, prospect_id, country):
        with self.store.connect() as db:
            profiles = db.execute("""
                SELECT c.id, c.name, p.name AS product_name FROM client_profiles c
                JOIN products p ON p.id = c.product_id WHERE c.country = ? ORDER BY p.name, c.name
            """, (country,)).fetchall()
            opportunities = db.execute("""
                SELECT o.id, o.stage, p.name AS product_name, c.name AS profile_name FROM opportunities o
                JOIN products p ON p.id = o.product_id JOIN client_profiles c ON c.id = o.profile_id
                WHERE o.prospect_id = ? ORDER BY p.name
            """, (prospect_id,)).fetchall()
        return profiles, opportunities

    def open(self, prospect_id, profile_id, kind, title, due):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            opportunity_id, created = open_opportunity(db, prospect_id, profile_id)
            if created:
                record_task(db, opportunity_id, kind, title, due)
            return opportunity_id

    def board(self, product_id, stage, country=""):
        today = date.today()
        with self.store.connect() as db:
            records = db.execute(OPPORTUNITIES + """
                WHERE (? = 0 OR o.product_id = ?) AND (? = '' OR o.stage = ?) AND (? = '' OR a.country = ?)
                ORDER BY COALESCE(t.due_on, '9999-12-31'), o.id DESC
            """, (product_id, product_id, stage, stage, country, country)).fetchall()
            due = db.execute("""
                SELECT t.*, o.product_id, d.name AS product_name, p.name AS prospect_name
                FROM crm_tasks t JOIN opportunities o ON o.id = t.opportunity_id
                JOIN prospects p ON p.id = o.prospect_id JOIN products d ON d.id = o.product_id
                WHERE t.completed_at IS NULL AND o.stage NOT IN ('won', 'lost') AND t.due_on <= ?
                      AND (? = 0 OR o.product_id = ?) AND (? = '' OR o.stage = ?) AND (? = '' OR p.country = ?)
                ORDER BY t.due_on, t.id
            """, (today.isoformat(), product_id, product_id, stage, stage, country, country)).fetchall()
        enriched = [{**dict(row), "score": score_factors(row, today)["total"]} for row in records]
        return enriched, due

    def detail(self, opportunity_id):
        with self.store.connect() as db:
            record = db.execute(OPPORTUNITIES + " WHERE o.id = ?", (opportunity_id,)).fetchone()
            if record is None:
                return None
            observations = db.execute("""
                SELECT * FROM prospect_observations WHERE prospect_id = ? ORDER BY last_seen DESC, id DESC
            """, (record["prospect_id"],)).fetchall()
            capacities = active_capacities(db, record["product_id"])
            tasks = db.execute("""
                SELECT * FROM crm_tasks WHERE opportunity_id = ? ORDER BY completed_at IS NOT NULL, due_on, id
            """, (opportunity_id,)).fetchall()
            history = db.execute("""
                SELECT * FROM crm_activity WHERE opportunity_id = ? ORDER BY id DESC
            """, (opportunity_id,)).fetchall()
            return record, observations, capacities, tasks, history

    def qualify(self, opportunity_id, values):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.require_opportunity(db, opportunity_id)
            for field in ("fit_observation", "signal_observation"):
                if values[field] and not db.execute(
                    "SELECT 1 FROM prospect_observations WHERE id = ? AND prospect_id = ?",
                    (values[field], record["prospect_id"]),
                ).fetchone():
                    raise CRMProblem("La preuve sélectionnée doit appartenir à cette organisation.")
            proof = values["capacity_evidence"]
            capacities = {row["id"]: row["claim"] for row in active_capacities(db, record["product_id"])}
            if proof and proof not in capacities:
                raise CRMProblem("La capacité doit être approuvée dans l’analyse active de ce produit.")
            db.execute("""
                INSERT INTO qualifications(opportunity_id, fit_level, fit_observation, fit_reason, signal_observation,
                    signal_reason, capacity_evidence, capacity_claim, capability_reason, hypothesis)
                VALUES (:id, :fit_level, :fit_observation, :fit_reason, :signal_observation, :signal_reason,
                    :capacity_evidence, :capacity_claim, :capability_reason, :hypothesis)
                ON CONFLICT(opportunity_id) DO UPDATE SET fit_level = excluded.fit_level,
                    fit_observation = excluded.fit_observation, fit_reason = excluded.fit_reason,
                    signal_observation = excluded.signal_observation, signal_reason = excluded.signal_reason,
                    capacity_evidence = excluded.capacity_evidence, capacity_claim = excluded.capacity_claim,
                    capability_reason = excluded.capability_reason,
                    hypothesis = excluded.hypothesis, updated_at = CURRENT_TIMESTAMP
            """, {**values, "id": opportunity_id, "capacity_claim": capacities.get(proof, "")})
            activity(db, opportunity_id, "Qualification mise à jour", "Évaluation et hypothèses consignées dans la fiche.")

    def move(self, opportunity_id, stage, revision, reason):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.require_opportunity(db, opportunity_id)
            if record["stage_revision"] != revision:
                raise CRMProblem("L’étape a changé depuis l’ouverture de la page. Rechargez la fiche.")
            if record["stage"] == stage:
                return
            if stage in CLOSED and not reason:
                raise CRMProblem("Indiquez le résultat de la vente ou le motif de perte.")
            db.execute("""
                UPDATE opportunities SET stage = ?, stage_revision = stage_revision + 1, closure_note = ?,
                    closed_at = CASE WHEN ? THEN CURRENT_TIMESTAMP END WHERE id = ?
            """, (stage, reason if stage in CLOSED else "", stage in CLOSED, opportunity_id))
            detail = f"{PIPELINE[record['stage']]} → {PIPELINE[stage]}"
            activity(db, opportunity_id, "Étape modifiée", f"{detail} · {reason}" if reason else detail)

    def add_task(self, opportunity_id, kind, title, due):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.require_opportunity(db, opportunity_id)
            if record["stage"] in CLOSED:
                raise CRMProblem("Rouvrez l’opportunité pour planifier une action.")
            record_task(db, opportunity_id, kind, title, due)

    def update_task(self, opportunity_id, task_id, action, due):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.require_opportunity(db, opportunity_id)
            task = db.execute("SELECT * FROM crm_tasks WHERE id = ? AND opportunity_id = ?",
                              (task_id, opportunity_id)).fetchone()
            if task is None:
                raise CRMProblem("Cette action n’appartient pas à l’opportunité.")
            if task["completed_at"]:
                return
            if record["stage"] in CLOSED:
                raise CRMProblem("Rouvrez l’opportunité pour mettre à jour une action.")
            if action == "complete":
                db.execute("UPDATE crm_tasks SET completed_at = CURRENT_TIMESTAMP WHERE id = ?", (task_id,))
                activity(db, opportunity_id, "Action effectuée", f"{TASK_TYPES[task['kind']]} · {task['title']}")
            elif task["due_on"] != due:
                if db.execute("""
                    SELECT 1 FROM crm_tasks WHERE opportunity_id = ? AND kind = ? AND title = ?
                        AND due_on = ? AND completed_at IS NULL
                """, (opportunity_id, task["kind"], task["title"], due)).fetchone():
                    raise CRMProblem("Une action identique est déjà planifiée pour cette date.")
                db.execute("UPDATE crm_tasks SET due_on = ? WHERE id = ?", (due, task_id))
                activity(db, opportunity_id, "Action replanifiée", f"{task['title']} · {task['due_on']} → {due}")

    def note(self, opportunity_id, text, *, reply=False):
        with self.store.connect() as db:
            self.require_opportunity(db, opportunity_id)
            activity(db, opportunity_id, REPLY_ACTIVITY if reply else "Note commerciale", text)

    @staticmethod
    def require_opportunity(db, opportunity_id):
        record = db.execute("SELECT * FROM opportunities WHERE id = ?", (opportunity_id,)).fetchone()
        if record is None:
            raise CRMProblem("Opportunité introuvable.")
        return record
