from datetime import date

from .crm_storage import CLOSED, active_capacities, activity
from .outreach_copy import KINDS, compose_message


SCHEMA = """
CREATE TABLE IF NOT EXISTS outreach_contacts (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id),
    email TEXT NOT NULL UNIQUE,
    opposed_at TEXT,
    opposition_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS outreach_permissions (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES outreach_contacts(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    kind TEXT NOT NULL CHECK (kind IN ('consent', 'request')),
    recorded_on TEXT NOT NULL,
    expires_on TEXT,
    basis TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    UNIQUE(contact_id, product_id)
);
CREATE TABLE IF NOT EXISTS outreach_permission_history (
    permission_id INTEGER NOT NULL REFERENCES outreach_permissions(id),
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    recorded_on TEXT NOT NULL,
    expires_on TEXT,
    basis TEXT NOT NULL,
    saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(permission_id, revision)
);
CREATE TABLE IF NOT EXISTS outreach_drafts (
    id INTEGER PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
    kind TEXT NOT NULL CHECK (kind IN ('intro', 'followup')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS outreach_drafts_opportunity ON outreach_drafts(opportunity_id, id);
CREATE TABLE IF NOT EXISTS outreach_versions (
    id INTEGER PRIMARY KEY,
    draft_id INTEGER NOT NULL REFERENCES outreach_drafts(id),
    number INTEGER NOT NULL,
    contact_id INTEGER REFERENCES outreach_contacts(id),
    observation_id INTEGER NOT NULL REFERENCES prospect_observations(id),
    capability_id INTEGER REFERENCES evidence(id),
    capability_claim TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    written_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(draft_id, number)
);
CREATE TABLE IF NOT EXISTS outreach_reviews (
    id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL REFERENCES outreach_versions(id),
    permission_id INTEGER NOT NULL,
    permission_revision INTEGER NOT NULL,
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TEXT,
    FOREIGN KEY(permission_id, permission_revision)
        REFERENCES outreach_permission_history(permission_id, revision)
);
CREATE INDEX IF NOT EXISTS outreach_reviews_version ON outreach_reviews(version_id, id);
CREATE TABLE IF NOT EXISTS outreach_exports (
    review_id INTEGER PRIMARY KEY REFERENCES outreach_reviews(id),
    exported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS outreach_sends (
    draft_id INTEGER PRIMARY KEY REFERENCES outreach_drafts(id),
    review_id INTEGER NOT NULL REFERENCES outreach_exports(review_id),
    sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

LIST = """
    SELECT d.id, d.kind, d.opportunity_id, p.name AS product_name, a.name AS prospect_name,
        v.number, v.subject, v.written_at, s.sent_at, r.reviewed_at
    FROM outreach_drafts d JOIN opportunities o ON o.id = d.opportunity_id
    JOIN products p ON p.id = o.product_id JOIN prospects a ON a.id = o.prospect_id
    JOIN outreach_versions v ON v.id = (SELECT MAX(id) FROM outreach_versions WHERE draft_id = d.id)
    LEFT JOIN outreach_reviews r ON r.id = (
        SELECT MAX(id) FROM outreach_reviews WHERE version_id = v.id
    ) AND r.revoked_at IS NULL
    LEFT JOIN outreach_sends s ON s.draft_id = d.id
"""
PENDING_DRAFT = """
    o.stage NOT IN ('won', 'lost') AND s.draft_id IS NULL AND r.id IS NULL AND NOT EXISTS (
        SELECT 1 FROM gmail_attempts g WHERE g.draft_id = d.id AND g.state IN ('pending', 'uncertain')
    )
"""
QUEUE_STATES = {
    "all": ("Tous", "1"),
    "pending": ("À valider", PENDING_DRAFT),
    "reviewed": ("Validation enregistrée", "s.draft_id IS NULL AND r.id IS NOT NULL"),
    "sent": ("Envois consignés", "s.draft_id IS NOT NULL"),
}


class OutreachProblem(ValueError):
    pass


def context_row(db, opportunity_id):
    return db.execute("""
        SELECT o.*, p.name AS product_name, a.name AS prospect_name, a.country,
            c.name AS profile_name, c.question AS profile_question,
            q.fit_observation, q.signal_observation, q.capacity_evidence
        FROM opportunities o JOIN products p ON p.id = o.product_id
        JOIN prospects a ON a.id = o.prospect_id JOIN client_profiles c ON c.id = o.profile_id
        LEFT JOIN qualifications q ON q.opportunity_id = o.id WHERE o.id = ?
    """, (opportunity_id,)).fetchone()


def require_context(db, opportunity_id):
    row = context_row(db, opportunity_id)
    if row is None:
        raise OutreachProblem("Opportunité introuvable.")
    return row


def contact_for(db, context, contact_id):
    return db.execute("""
        SELECT c.*, p.id AS permission_id, p.revision AS permission_revision, p.kind AS permission_kind,
            p.basis, p.recorded_on, p.expires_on
        FROM outreach_contacts c LEFT JOIN outreach_permissions p ON p.contact_id = c.id AND p.product_id = ?
        WHERE c.id = ? AND c.prospect_id = ?
    """, (context["product_id"], contact_id, context["prospect_id"])).fetchone()


def previous_intro(db, opportunity_id, contact_id):
    return db.execute("""
        SELECT s.sent_at FROM outreach_sends s JOIN outreach_drafts d ON d.id = s.draft_id
        JOIN outreach_reviews r ON r.id = s.review_id JOIN outreach_versions v ON v.id = r.version_id
        WHERE d.opportunity_id = ? AND d.kind = 'intro' AND v.contact_id = ?
        ORDER BY s.sent_at DESC LIMIT 1
    """, (opportunity_id, contact_id)).fetchone()


def observation_row(db, context, observation_id):
    return db.execute("""
        SELECT po.*, ps.name AS source_name, ps.slug AS source_slug FROM prospect_observations po
        JOIN prospect_sources ps ON ps.id = po.source_id
        WHERE po.id = ? AND po.prospect_id = ?
    """, (observation_id, context["prospect_id"])).fetchone()


def validated_context(db, context, kind, contact_id, observation_id, capability_id):
    if context["stage"] in CLOSED:
        raise OutreachProblem("L’opportunité est clôturée.")
    contact = contact_for(db, context, contact_id) if contact_id else None
    if contact_id and contact is None:
        raise OutreachProblem("Ce destinataire n’appartient pas à cette organisation.")
    previous = previous_intro(db, context["id"], contact_id) if contact_id else None
    if kind == "followup" and not previous:
        raise OutreachProblem("Consignez d’abord un premier contact à cette adresse avant de préparer une relance.")
    observation = observation_row(db, context, observation_id)
    if observation is None:
        raise OutreachProblem("Choisissez une preuve enregistrée pour cette organisation.")
    capacity = next((item for item in active_capacities(db, context["product_id"])
                     if item["id"] == capability_id), None) if capability_id else None
    if capability_id and capacity is None:
        raise OutreachProblem("Choisissez une capacité approuvée dans l’analyse active de ce produit.")
    return observation, capacity, previous


def current_version(db, draft_id, opportunity_id):
    return db.execute("""
        SELECT v.*, d.kind, d.opportunity_id, s.sent_at
        FROM outreach_drafts d JOIN outreach_versions v ON v.id = (
            SELECT MAX(id) FROM outreach_versions WHERE draft_id = d.id
        ) LEFT JOIN outreach_sends s ON s.draft_id = d.id
        WHERE d.id = ? AND d.opportunity_id = ?
    """, (draft_id, opportunity_id)).fetchone()


def last_review(db, version_id):
    return db.execute("""
        SELECT r.*, x.exported_at FROM outreach_reviews r
        LEFT JOIN outreach_exports x ON x.review_id = r.id
        WHERE r.version_id = ? ORDER BY r.id DESC LIMIT 1
    """, (version_id,)).fetchone()


def active_review(review, contact):
    return (review is not None and review["revoked_at"] is None and contact is not None
            and review["permission_id"] == contact["permission_id"]
            and review["permission_revision"] == contact["permission_revision"])


def pending_issue(db, context, version, contact):
    if version["sent_at"]:
        return "L’envoi de ce brouillon est déjà consigné."
    if context["stage"] in CLOSED:
        return "L’opportunité est clôturée."
    if contact is None:
        return "Sélectionnez un destinataire enregistré."
    if contact["opposed_at"]:
        return "Cette adresse est en opposition pour tous les produits."
    if contact["permission_id"] is None:
        return "Documentez l’autorisation de contact pour ce produit."
    if contact["expires_on"] and contact["expires_on"] < date.today().isoformat():
        return "L’autorisation de contact a expiré."
    if observation_row(db, context, version["observation_id"]) is None:
        return "La preuve du prospect n’est plus disponible."
    if version["capability_id"]:
        active = {item["id"]: item["claim"] for item in active_capacities(db, context["product_id"])}
        if active.get(version["capability_id"]) != version["capability_claim"]:
            return "La capacité citée a changé. Vérifiez le texte et sélectionnez une preuve de l’analyse active."
    previous = previous_intro(db, context["id"], contact["id"])
    if version["kind"] == "intro" and previous:
        return "Un premier contact à cette adresse a déjà été consigné. Préparez une relance."
    if version["kind"] == "followup" and not previous:
        return "Cette relance nécessite un premier contact consigné à la même adresse."
    return None


def add_version(db, draft_id, number, contact_id, observation_id, capacity, subject, body):
    db.execute("""
        INSERT INTO outreach_versions(draft_id, number, contact_id, observation_id, capability_id,
            capability_claim, subject, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (draft_id, number, contact_id, observation_id, capacity["id"] if capacity else None,
          capacity["claim"] if capacity else "", subject, body))


def gmail_pending(db, draft_id):
    return db.execute("SELECT 1 FROM gmail_attempts WHERE draft_id = ? AND state IN ('pending','uncertain')",
                      (draft_id,)).fetchone()


def record_send(db, context, version, review, channel):
    db.execute("INSERT OR IGNORE INTO outreach_exports(review_id) VALUES (?)", (review["id"],))
    db.execute("INSERT INTO outreach_sends(draft_id, review_id) VALUES (?, ?)",
               (version["draft_id"], review["id"]))
    activity(db, context["id"], f"Courriel {channel} consigné", KINDS[version["kind"]])
    if version["kind"] == "intro" and context["stage"] in {"review", "qualified"}:
        db.execute("UPDATE opportunities SET stage = 'contacted', stage_revision = stage_revision + 1 WHERE id = ?",
                   (context["id"],))
        activity(db, context["id"], "Étape modifiée", "Premier courriel consigné · Contacté")


class OutreachStorage:
    def __init__(self, store):
        self.store = store

    def queue(self, product_id, page, state="all"):
        _, predicate = QUEUE_STATES[state]
        with self.store.connect() as db:
            rows = db.execute(LIST + f"""
                WHERE (? = 0 OR o.product_id = ?) AND ({predicate}) ORDER BY d.id DESC LIMIT 51 OFFSET ?
            """, (product_id, product_id, (page - 1) * 50)).fetchall()
        return rows[:50], len(rows) > 50

    def workspace(self, opportunity_id):
        with self.store.connect() as db:
            context = context_row(db, opportunity_id)
            if context is None:
                return None
            contacts = db.execute("""
                SELECT c.*, p.id AS permission_id, p.kind AS permission_kind, p.basis, p.recorded_on, p.expires_on,
                    EXISTS(SELECT 1 FROM outreach_sends s JOIN outreach_drafts d ON d.id = s.draft_id
                      JOIN outreach_reviews r ON r.id = s.review_id
                      JOIN outreach_versions v ON v.id = r.version_id
                      WHERE d.opportunity_id = ? AND d.kind = 'intro' AND v.contact_id = c.id) AS intro_sent
                FROM outreach_contacts c LEFT JOIN outreach_permissions p ON p.contact_id = c.id AND p.product_id = ?
                WHERE c.prospect_id = ? ORDER BY c.email
            """, (opportunity_id, context["product_id"], context["prospect_id"])).fetchall()
            observations = db.execute("""
                SELECT id, fact, signal, publication_year FROM prospect_observations
                WHERE prospect_id = ? ORDER BY last_seen DESC, id DESC
            """, (context["prospect_id"],)).fetchall()
            drafts = db.execute(LIST + " WHERE d.opportunity_id = ? ORDER BY d.id DESC", (opportunity_id,)).fetchall()
            capacities = active_capacities(db, context["product_id"])
            return context, contacts, observations, capacities, drafts

    def detail(self, opportunity_id, draft_id):
        with self.store.connect() as db:
            context = context_row(db, opportunity_id)
            version = current_version(db, draft_id, opportunity_id)
            if context is None or version is None:
                return None
            review = last_review(db, version["id"])
            contact = contact_for(db, context, version["contact_id"])
            issue = pending_issue(db, context, version, contact)
            history = db.execute("""
                SELECT v.number, v.subject, v.body, v.written_at, c.email,
                    (SELECT MAX(reviewed_at) FROM outreach_reviews WHERE version_id = v.id) AS reviewed_at
                FROM outreach_versions v LEFT JOIN outreach_contacts c ON c.id = v.contact_id
                WHERE v.draft_id = ? ORDER BY v.number DESC
            """, (draft_id,)).fetchall()
            observation = observation_row(db, context, version["observation_id"])
            return version, review, contact, observation, history, issue, active_review(review, contact)

    def permission(self, opportunity_id, email, kind, recorded_on, expires_on, basis):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            db.execute("INSERT OR IGNORE INTO outreach_contacts(prospect_id, email) VALUES (?, ?)",
                       (context["prospect_id"], email))
            contact = db.execute("SELECT * FROM outreach_contacts WHERE email = ?", (email,)).fetchone()
            if contact["prospect_id"] != context["prospect_id"]:
                raise OutreachProblem("Cette adresse est déjà liée à une autre organisation.")
            if contact["opposed_at"]:
                raise OutreachProblem("Cette adresse est en opposition.")
            changed = db.execute("""
                INSERT INTO outreach_permissions(contact_id, product_id, kind, recorded_on, expires_on, basis)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(contact_id, product_id) DO UPDATE SET kind = excluded.kind,
                    recorded_on = excluded.recorded_on, expires_on = excluded.expires_on, basis = excluded.basis,
                    revision = outreach_permissions.revision + 1
                WHERE outreach_permissions.kind <> excluded.kind OR outreach_permissions.recorded_on <> excluded.recorded_on
                    OR outreach_permissions.expires_on IS NOT excluded.expires_on OR outreach_permissions.basis <> excluded.basis
            """, (contact["id"], context["product_id"], kind, recorded_on, expires_on, basis))
            if changed.rowcount:
                db.execute("""
                    INSERT INTO outreach_permission_history(permission_id, revision, kind, recorded_on, expires_on, basis)
                    SELECT id, revision, kind, recorded_on, expires_on, basis FROM outreach_permissions
                    WHERE contact_id = ? AND product_id = ?
                """, (contact["id"], context["product_id"]))
                activity(db, opportunity_id, "Autorisation de contact enregistrée", "Courriel · produit de l’opportunité")

    def oppose(self, opportunity_id, email, reason):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            db.execute("INSERT OR IGNORE INTO outreach_contacts(prospect_id, email) VALUES (?, ?)",
                       (context["prospect_id"], email))
            contact = db.execute("SELECT * FROM outreach_contacts WHERE email = ?", (email,)).fetchone()
            if contact["prospect_id"] != context["prospect_id"]:
                raise OutreachProblem("Cette adresse est déjà liée à une autre organisation.")
            result = db.execute("""
                UPDATE outreach_contacts SET opposed_at = CURRENT_TIMESTAMP, opposition_reason = ?
                WHERE id = ? AND opposed_at IS NULL
            """, (reason, contact["id"]))
            if result.rowcount:
                activity(db, opportunity_id, "Opposition enregistrée", "L’adresse est bloquée pour tous les produits.")

    def generate(self, opportunity_id, kind, contact_id, observation_id, capability_id):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.generate_in_transaction(db, opportunity_id, kind, contact_id, observation_id, capability_id)

    @staticmethod
    def generate_in_transaction(db, opportunity_id, kind, contact_id, observation_id, capability_id):
        context = require_context(db, opportunity_id)
        observation, capacity, previous = validated_context(db, context, kind, contact_id, observation_id, capability_id)
        subject, body = compose_message(context, observation, capacity, kind,
                                        previous["sent_at"][:10] if previous else None)
        existing = db.execute("""
            SELECT d.id FROM outreach_drafts d JOIN outreach_versions v ON v.id = (
                SELECT MAX(id) FROM outreach_versions WHERE draft_id = d.id
            )
            WHERE d.opportunity_id = ? AND d.kind = ? AND v.contact_id IS ?
                AND v.observation_id = ? AND v.capability_id IS ? AND v.capability_claim = ?
                AND v.subject = ? AND v.body = ?
                AND NOT EXISTS (SELECT 1 FROM outreach_sends WHERE draft_id = d.id)
            ORDER BY d.id DESC LIMIT 1
        """, (opportunity_id, kind, contact_id, observation_id, capability_id,
              capacity["claim"] if capacity else "", subject, body)).fetchone()
        if existing:
            return existing["id"]
        draft_id = db.execute("INSERT INTO outreach_drafts(opportunity_id, kind) VALUES (?, ?)",
                              (opportunity_id, kind)).lastrowid
        add_version(db, draft_id, 1, contact_id, observation_id, capacity, subject, body)
        activity(db, opportunity_id, "Brouillon préparé", KINDS[kind])
        return draft_id

    def edit(self, opportunity_id, draft_id, expected, contact_id, observation_id, capability_id, subject, body):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            version = self.require_version(db, draft_id, opportunity_id, expected)
            if version["sent_at"]:
                raise OutreachProblem("L’envoi est consigné. Créez un nouveau brouillon pour poursuivre l’échange.")
            _, capacity, _ = validated_context(
                db, context, version["kind"], contact_id, observation_id, capability_id,
            )
            edited = (contact_id, observation_id, capability_id, capacity["claim"] if capacity else "", subject, body)
            fields = ("contact_id", "observation_id", "capability_id", "capability_claim", "subject", "body")
            if tuple(version[field] for field in fields) != edited:
                add_version(db, draft_id, version["number"] + 1, contact_id, observation_id, capacity, subject, body)
                activity(db, opportunity_id, "Brouillon révisé", f"{KINDS[version['kind']]} · version {version['number'] + 1}")

    @staticmethod
    def require_version(db, draft_id, opportunity_id, expected):
        version = current_version(db, draft_id, opportunity_id)
        if version is None or version["id"] != expected:
            raise OutreachProblem("Cette version n’est plus active. Rechargez le brouillon.")
        return version

    def review_action(self, opportunity_id, draft_id, expected, action):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            version = self.require_version(db, draft_id, opportunity_id, expected)
            contact = contact_for(db, context, version["contact_id"])
            review = last_review(db, version["id"])
            if action == "revoke":
                if review and review["revoked_at"] is None and not version["sent_at"]:
                    db.execute("UPDATE outreach_reviews SET revoked_at = CURRENT_TIMESTAMP WHERE id = ?", (review["id"],))
                    activity(db, opportunity_id, "Validation retirée", f"Brouillon {draft_id} · version {version['number']}")
                return None
            if action == "sent" and version["sent_at"]:
                return None
            if action in {"export", "sent"} and gmail_pending(db, draft_id):
                raise OutreachProblem("Un envoi Gmail est en attente de confirmation. Vérifiez la messagerie avant tout renvoi.")
            issue = pending_issue(db, context, version, contact)
            if issue:
                raise OutreachProblem(issue)
            eligible_review = active_review(review, contact)
            if action == "approve":
                if not eligible_review:
                    db.execute("""
                        INSERT INTO outreach_reviews(version_id, permission_id, permission_revision) VALUES (?, ?, ?)
                    """, (version["id"], contact["permission_id"], contact["permission_revision"]))
                    activity(db, opportunity_id, "Brouillon approuvé", f"Brouillon {draft_id} · version {version['number']}")
                return None
            if not eligible_review:
                raise OutreachProblem("Validez d’abord cette version et ce destinataire.")
            if action == "export":
                result = db.execute("INSERT OR IGNORE INTO outreach_exports(review_id) VALUES (?)", (review["id"],))
                if result.rowcount:
                    activity(db, opportunity_id, "Message approuvé exporté", f"Brouillon {draft_id} · version {version['number']}")
                return contact["email"], version["subject"], version["body"]
            if not review["exported_at"]:
                raise OutreachProblem("Exportez le message approuvé avant de consigner son envoi manuel.")
            record_send(db, context, version, review, "manuel")
            return None
