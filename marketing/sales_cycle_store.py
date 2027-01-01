"""Versions de devis, contrats et abonnements du CRM privé."""
from calendar import monthrange
from datetime import date
import json

from .quotes import totals_by_cadence


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS quote_versions (
        id INTEGER PRIMARY KEY,
        opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
        number INTEGER NOT NULL,
        draft_revision INTEGER NOT NULL,
        organization TEXT NOT NULL,
        product_name TEXT NOT NULL,
        currency TEXT NOT NULL CHECK (currency = 'XOF'),
        valid_until TEXT NOT NULL,
        terms TEXT NOT NULL,
        lines TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(opportunity_id, number),
        UNIQUE(opportunity_id, draft_revision)
    )""",
    """CREATE TABLE IF NOT EXISTS customer_contracts (
        id INTEGER PRIMARY KEY,
        quote_version_id INTEGER NOT NULL UNIQUE REFERENCES quote_versions(id),
        opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
        title TEXT NOT NULL,
        scope TEXT NOT NULL,
        starts_on TEXT NOT NULL,
        ends_on TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        signature_on TEXT,
        signature_ref TEXT,
        recorded_at TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_signed_contract
        ON customer_contracts(opportunity_id) WHERE signature_on IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS customer_subscriptions (
        id INTEGER PRIMARY KEY,
        contract_id INTEGER NOT NULL REFERENCES customer_contracts(id),
        cadence TEXT NOT NULL CHECK (cadence IN ('month', 'year')),
        period_amount INTEGER NOT NULL CHECK(period_amount >= 0),
        starts_on TEXT NOT NULL,
        renewal_number INTEGER NOT NULL DEFAULT 1,
        next_renewal TEXT,
        status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'active', 'paused', 'cancelled')),
        revision INTEGER NOT NULL DEFAULT 1,
        UNIQUE(contract_id, cadence)
    )""",
    """CREATE INDEX IF NOT EXISTS customer_subscription_due ON customer_subscriptions(status, next_renewal)""",
    """CREATE TABLE IF NOT EXISTS subscription_events (
        subscription_id INTEGER NOT NULL REFERENCES customer_subscriptions(id),
        revision INTEGER NOT NULL,
        action TEXT NOT NULL,
        note TEXT NOT NULL,
        renewal_on TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(subscription_id, revision)
    )""",
)
SUBSCRIPTION_STATUSES = {"planned": "À mettre en service", "active": "Actif",
                         "paused": "Suspendu", "cancelled": "Résilié"}
SUBSCRIPTION_ACTIONS = {"activate": "Consigner la mise en service", "pause": "Suspendre le suivi",
                        "resume": "Reprendre le suivi", "renew": "Consigner le renouvellement",
                        "cancel": "Consigner la résiliation"}
TRANSITIONS = {
    "planned": {"activate": "active", "cancel": "cancelled"},
    "active": {"renew": "active", "pause": "paused", "cancel": "cancelled"},
    "paused": {"resume": "active", "cancel": "cancelled"},
    "cancelled": {},
}


def ensure_schema(db):
    for statement in SCHEMA:
        db.execute(statement)


def get_version(db, opportunity_id, version_id):
    return db.execute("SELECT * FROM quote_versions WHERE opportunity_id = ? AND id = ?",
                      (opportunity_id, version_id)).fetchone()


def snapshot_lines(version):
    return json.loads(version["lines"])


def renewal_on(start, cadence, number, end):
    anchor = date.fromisoformat(start)
    year, month = divmod(anchor.year * 12 + anchor.month - 1 + number * (12 if cadence == "year" else 1), 12)
    if year > 2099:
        return None
    due = date(year, month + 1, min(anchor.day, monthrange(year, month + 1)[1])).isoformat()
    return due if not end or due <= end else None


def create_subscriptions(db, contract, version):
    totals = totals_by_cadence(snapshot_lines(version))
    for cadence in ("month", "year"):
        if cadence in totals:
            db.execute("""
                INSERT INTO customer_subscriptions(contract_id, cadence, period_amount, starts_on, next_renewal)
                VALUES (?, ?, ?, ?, ?)
            """, (contract["id"], cadence, totals[cadence], contract["starts_on"],
                  renewal_on(contract["starts_on"], cadence, 1, contract["ends_on"])))


def due_state(current, today, horizon):
    """Expose obligations without modifying the recorded lifecycle."""
    if current["status"] == "cancelled":
        return ""
    end = current["ends_on"]
    if end and end < today:
        return "Contrat arrivé à terme"
    due = current["next_renewal"]
    if current["status"] == "planned" and current["starts_on"] <= today:
        return "Mise en service à suivre"
    if current["status"] == "active" and due and due <= horizon:
        return "Renouvellement à traiter" if due <= today else "Renouvellement proche"
    if end and end <= horizon:
        return "Fin de contrat proche"
    return ""


def available_actions(current, today):
    actions = dict(TRANSITIONS[current["status"]])
    if current["starts_on"] > today or (current["ends_on"] and current["ends_on"] < today):
        actions.pop("activate", None)
        actions.pop("resume", None)
    if not current["next_renewal"] or current["next_renewal"] > today:
        actions.pop("renew", None)
    return actions
