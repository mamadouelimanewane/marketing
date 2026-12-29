from datetime import date

from .crm_storage import CLOSED, active_capacities, activity
from .outreach_copy import KINDS, single_line
from .outreach_storage import OutreachProblem, observation_row, require_context


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS whatsapp_oppositions (
        contact_id INTEGER PRIMARY KEY REFERENCES contact_phones(id),
        reason TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS whatsapp_permissions (
        contact_id INTEGER NOT NULL REFERENCES contact_phones(id),
        product_id INTEGER NOT NULL REFERENCES products(id),
        revision INTEGER NOT NULL DEFAULT 1,
        recorded_on TEXT NOT NULL,
        expires_on TEXT,
        basis TEXT NOT NULL,
        PRIMARY KEY(contact_id, product_id)
    )""",
    """CREATE TABLE IF NOT EXISTS whatsapp_drafts (
        id INTEGER PRIMARY KEY,
        opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
        kind TEXT NOT NULL CHECK(kind IN ('intro','followup'))
    )""",
    """CREATE INDEX IF NOT EXISTS whatsapp_drafts_opportunity ON whatsapp_drafts(opportunity_id, id)""",
    """CREATE TABLE IF NOT EXISTS whatsapp_versions (
        id INTEGER PRIMARY KEY,
        draft_id INTEGER NOT NULL REFERENCES whatsapp_drafts(id),
        number INTEGER NOT NULL,
        contact_id INTEGER REFERENCES contact_phones(id),
        observation_id INTEGER NOT NULL REFERENCES prospect_observations(id),
        capability_id INTEGER REFERENCES evidence(id),
        capability_claim TEXT NOT NULL,
        body TEXT NOT NULL,
        approved_at TEXT,
        permission_revision INTEGER,
        sender TEXT,
        recipient TEXT,
        opened_at TEXT,
        sent_at TEXT,
        UNIQUE(draft_id, number)
    )""",
)

CURRENT = """
    SELECT v.*, d.kind, d.opportunity_id
    FROM whatsapp_drafts d JOIN whatsapp_versions v ON v.id = (
        SELECT MAX(id) FROM whatsapp_versions WHERE draft_id = d.id
    )
"""


def initialize(store):
    # The CRM shares storage with the guest deployment. Upgrade only from the private workspace.
    with store.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'whatsapp_versions'").fetchone():
            db.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA:
                db.execute(statement)


def contacts_for(db, context):
    return db.execute("""
        SELECT h.id, h.phone, h.source_note, x.recorded_at AS opposed_at, a.revision, a.basis, a.expires_on
        FROM contact_phones h LEFT JOIN whatsapp_oppositions x ON x.contact_id = h.id
        LEFT JOIN whatsapp_permissions a ON a.contact_id = h.id AND a.product_id = ?
        WHERE h.prospect_id = ? AND h.channel = 'whatsapp' ORDER BY h.phone
    """, (context["product_id"], context["prospect_id"])).fetchall()


def contact_for(db, context, contact_id):
    contact = next((row for row in contacts_for(db, context) if row["id"] == contact_id), None)
    if contact_id and contact is None:
        raise OutreachProblem("Choisissez un numéro WhatsApp de cette organisation.")
    return contact


def sent_intro(db, context, contact_id):
    return db.execute("""
        SELECT 1 FROM whatsapp_drafts d JOIN whatsapp_versions v ON v.draft_id = d.id
        WHERE d.opportunity_id = ? AND d.kind = 'intro' AND v.contact_id = ? AND v.sent_at IS NOT NULL
        LIMIT 1
    """, (context["id"], contact_id)).fetchone()


def sender_number(db):
    row = db.execute("SELECT whatsapp_phone FROM channel_settings WHERE id = 1").fetchone()
    return row["whatsapp_phone"] if row else ""


def current(db, context, draft_id):
    version = db.execute(CURRENT + " WHERE d.opportunity_id = ? AND d.id = ?", (context["id"], draft_id)).fetchone()
    if version is None:
        raise OutreachProblem("Brouillon WhatsApp introuvable pour cette opportunité.")
    return version


def require_open(context):
    if context["stage"] in CLOSED:
        raise OutreachProblem("L’opportunité est clôturée.")


def prepare(db, context, kind, contact_id, observation_id, capability_id):
    require_open(context)
    contact_for(db, context, contact_id)
    if kind == "followup" and not sent_intro(db, context, contact_id):
        raise OutreachProblem("Consignez d’abord le premier WhatsApp pour ce numéro.")
    observation = observation_row(db, context, observation_id)
    if observation is None:
        raise OutreachProblem("Choisissez une preuve de cette organisation.")
    capacity = None
    if capability_id:
        capacity = next((row for row in active_capacities(db, context["product_id"])
                         if row["id"] == capability_id), None)
        if capacity is None:
            raise OutreachProblem("Choisissez une capacité approuvée dans l’analyse active du produit.")
    return observation, capacity


def compose(context, kind, observation, capacity):
    product = single_line(context["product_name"])
    prospect = single_line(context["prospect_name"])
    year = observation["publication_year"]
    origin = f"Une publication de {year}" if year else "Une publication que j’ai consultée"
    fact = single_line(observation["fact"])
    if len(fact) > 340:
        fact = fact[:337].rsplit(" ", 1)[0] + "…"
    intro = (f"Je fais suite à mon WhatsApp au sujet de {product}." if kind == "followup"
             else f"Je suis Mamadou et je travaille sur {product}.")
    proposal = "Je vous propose un échange pour comprendre votre façon de travailler."
    if capacity:
        proposal = f"Je peux vous présenter cette fonctionnalité : {single_line(capacity['claim']).rstrip('.')}."
    return "\n\n".join((
        f"Bonjour, {intro}", f"{origin} mentionne {prospect} : « {fact} »", proposal,
        single_line(context["profile_question"]),
        "Un échange de 15 minutes vous conviendrait-il ? Si vous préférez ne plus recevoir de message, dites-le-moi ici.",
    ))


def issue(db, context, version, contact, sender):
    if version["sent_at"]:
        return "L’envoi de cette version est déjà consigné."
    if not contact:
        return "Choisissez un numéro WhatsApp du carnet."
    if contact["opposed_at"]:
        return "Ce numéro a demandé l’arrêt des communications WhatsApp."
    if not contact["revision"]:
        return "Documentez l’accord WhatsApp du destinataire pour ce produit."
    if contact["expires_on"] and contact["expires_on"] < date.today().isoformat():
        return "L’accord WhatsApp a expiré."
    if not sender or sender == contact["phone"]:
        return "Vérifiez le numéro professionnel expéditeur et le numéro du destinataire."
    try:
        _, capacity = prepare(db, context, version["kind"], contact["id"], version["observation_id"], version["capability_id"])
    except OutreachProblem as error:
        return str(error)
    if capacity and capacity["claim"] != version["capability_claim"]:
        return "La capacité utilisée a changé. Vérifiez et enregistrez une nouvelle version."
    if version["kind"] == "intro" and sent_intro(db, context, contact["id"]):
        return "Un premier WhatsApp a déjà été consigné pour ce numéro. Préparez une relance."
    if db.execute("""
        SELECT 1 FROM whatsapp_drafts d JOIN whatsapp_versions v ON v.draft_id = d.id
        WHERE d.opportunity_id = ? AND v.contact_id = ? AND v.id <> ?
            AND v.opened_at IS NOT NULL AND v.sent_at IS NULL LIMIT 1
    """, (context["id"], contact["id"], version["id"])).fetchone():
        return "Un envoi est déjà préparé pour ce numéro. Consignez-le ou annulez sa préparation."
    return None


def approved(version, contact, sender):
    return bool(contact and version["approved_at"] and version["permission_revision"] == contact["revision"]
                and version["recipient"] == contact["phone"] and version["sender"] == sender)


class WhatsAppStorage:
    def __init__(self, store):
        self.store = store

    def permission(self, opportunity_id, contact_id, recorded, expiry, basis):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            require_open(context)
            if contact_for(db, context, contact_id)["opposed_at"]:
                raise OutreachProblem("Une opposition WhatsApp est enregistrée pour ce numéro.")
            db.execute("""
                INSERT INTO whatsapp_permissions(contact_id, product_id, recorded_on, expires_on, basis)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(contact_id, product_id) DO UPDATE SET recorded_on = excluded.recorded_on,
                    expires_on = excluded.expires_on, basis = excluded.basis, revision = whatsapp_permissions.revision + 1
            """, (contact_id, context["product_id"], recorded, expiry, basis))
            activity(db, opportunity_id, "Accord WhatsApp consigné", f"Coordonnée du carnet n° {contact_id} · {recorded}")

    def oppose(self, opportunity_id, contact_id, reason):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            contact_for(db, context, contact_id)
            added = db.execute("INSERT OR IGNORE INTO whatsapp_oppositions(contact_id, reason) VALUES (?, ?)",
                               (contact_id, reason))
            if added.rowcount:
                activity(db, opportunity_id, "Opposition WhatsApp consignée", reason)

    def save(self, opportunity_id, contact_id, observation_id, capability_id, *, kind=None, draft_id=None,
             expected=None, body=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            number = 1
            if draft_id is not None:
                version = current(db, context, draft_id)
                if version["id"] != expected or version["sent_at"] or version["opened_at"]:
                    raise OutreachProblem("Rechargez le brouillon ou terminez l’envoi déjà préparé.")
                kind, number = version["kind"], version["number"] + 1
            observation, capacity = prepare(db, context, kind, contact_id, observation_id, capability_id)
            claim = capacity["claim"] if capacity else ""
            if draft_id is None:
                body = compose(context, kind, observation, capacity)
                existing = db.execute(CURRENT + """
                    WHERE d.opportunity_id = ? AND d.kind = ? AND v.contact_id IS ? AND v.observation_id = ?
                        AND v.capability_id IS ? AND v.capability_claim = ? AND v.body = ? AND v.sent_at IS NULL
                    ORDER BY d.id LIMIT 1
                """, (opportunity_id, kind, contact_id, observation_id, capability_id, claim, body)).fetchone()
                if existing:
                    return existing["draft_id"]
                draft_id = db.execute("INSERT INTO whatsapp_drafts(opportunity_id, kind) VALUES (?, ?)",
                                      (opportunity_id, kind)).lastrowid
            db.execute("""
                INSERT INTO whatsapp_versions(draft_id, number, contact_id, observation_id, capability_id, capability_claim, body)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (draft_id, number, contact_id, observation_id, capability_id, claim, body))
            return draft_id

    def review(self, opportunity_id, draft_id, expected, action):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = require_context(db, opportunity_id)
            version = current(db, context, draft_id)
            if version["id"] != expected or version["sent_at"]:
                raise OutreachProblem("Cette version a été remplacée ou son envoi a déjà été consigné.")
            if action == "cancel":
                db.execute("""
                    UPDATE whatsapp_versions SET approved_at = NULL, permission_revision = NULL,
                        recipient = NULL, sender = NULL, opened_at = NULL WHERE id = ?
                """, (expected,))
                activity(db, opportunity_id, "Validation WhatsApp annulée", f"Brouillon {draft_id} · version {version['number']}")
                return None
            if action == "sent":
                if not version["opened_at"]:
                    raise OutreachProblem("Confirmez la préparation dans Torodo avant de consigner l’envoi manuel.")
                db.execute("UPDATE whatsapp_versions SET sent_at = CURRENT_TIMESTAMP WHERE id = ?", (expected,))
                activity(db, opportunity_id, "WhatsApp manuel consigné", KINDS[version["kind"]])
                if version["kind"] == "intro" and context["stage"] in {"review", "qualified"}:
                    db.execute("UPDATE opportunities SET stage = 'contacted', stage_revision = stage_revision + 1 WHERE id = ?",
                               (opportunity_id,))
                    activity(db, opportunity_id, "Étape modifiée", "Premier WhatsApp consigné · Contacté")
                return None
            if version["opened_at"]:
                raise OutreachProblem("Un envoi a déjà été préparé. Consignez-le ou annulez sa préparation si rien n’a été envoyé.")
            contact = contact_for(db, context, version["contact_id"])
            sender = sender_number(db)
            problem = issue(db, context, version, contact, sender)
            if problem:
                raise OutreachProblem(problem)
            if action == "approve":
                db.execute("""
                    UPDATE whatsapp_versions SET approved_at = CURRENT_TIMESTAMP, permission_revision = ?,
                        sender = ?, recipient = ? WHERE id = ?
                """, (contact["revision"], sender, contact["phone"], expected))
                activity(db, opportunity_id, "Version WhatsApp validée", f"Brouillon {draft_id} · version {version['number']}")
                return None
            if not approved(version, contact, sender):
                raise OutreachProblem("Validez cette version, l’expéditeur et le destinataire avant de préparer l’envoi.")
            db.execute("UPDATE whatsapp_versions SET opened_at = CURRENT_TIMESTAMP WHERE id = ?", (expected,))
            activity(db, opportunity_id, "Envoi WhatsApp préparé", f"Brouillon {draft_id} · version {version['number']}")
            return {"body": version["body"], "phone": contact["phone"], "sender": sender}
