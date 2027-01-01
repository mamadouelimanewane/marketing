"""Factures fournisseurs, dépenses et règlements effectivement constatés."""
from datetime import date
from typing import Literal

from fastapi import HTTPException


ExpenseMode = Literal["real", "bank"]
Kind = Literal["invoice", "expense"]
TaxHandling = Literal["cost", "recoverable"]
BASE = "/facturation/fournisseurs"
CATEGORIES = {
    "hosting": "Hébergement et infrastructure", "software": "Logiciels et abonnements achetés",
    "services": "Prestations externes", "travel": "Déplacements", "other": "Autres charges",
}
CHANNELS = {"bank": "Virement", "mobile": "Paiement mobile", "cash": "Caisse"}
KINDS = {"invoice": "Facture fournisseur", "expense": "Dépense avec justificatif"}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS supplier_bills (
        id INTEGER PRIMARY KEY,
        mode TEXT NOT NULL CHECK(mode IN ('real', 'bank')),
        product_id INTEGER NOT NULL REFERENCES products(id),
        supplier TEXT NOT NULL,
        supplier_key TEXT NOT NULL,
        reference TEXT NOT NULL,
        reference_key TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('invoice', 'expense')),
        category TEXT NOT NULL CHECK(category IN ('hosting','software','services','travel','other')),
        label TEXT NOT NULL,
        invoice_on TEXT NOT NULL,
        due_on TEXT NOT NULL,
        subtotal INTEGER NOT NULL CHECK(subtotal >= 0),
        tax INTEGER NOT NULL CHECK(tax >= 0),
        tax_handling TEXT NOT NULL CHECK(tax_handling IN ('cost', 'recoverable')),
        evidence TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        posted_at TEXT,
        reversed_on TEXT,
        reversal_reason TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK(subtotal + tax > 0),
        CHECK(invoice_on <= due_on),
        CHECK(reversed_on IS NULL OR posted_at IS NOT NULL)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS supplier_bills_ref ON supplier_bills(mode, supplier_key, reference_key)
        WHERE reversed_on IS NULL""",
    """CREATE INDEX IF NOT EXISTS supplier_bills_scope ON supplier_bills(mode, product_id, invoice_on, id)""",
    """CREATE TABLE IF NOT EXISTS supplier_payments (
        id INTEGER PRIMARY KEY,
        bill_id INTEGER NOT NULL REFERENCES supplier_bills(id),
        channel TEXT NOT NULL CHECK(channel IN ('bank', 'mobile', 'cash')),
        reference TEXT NOT NULL,
        reference_key TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK(amount > 0),
        paid_on TEXT NOT NULL,
        evidence TEXT NOT NULL,
        posted_at TEXT,
        reversed_on TEXT,
        reversal_reason TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK(reversed_on IS NULL OR posted_at IS NOT NULL)
    )""",
    """CREATE INDEX IF NOT EXISTS supplier_payments_bill ON supplier_payments(bill_id, paid_on, id)""",
    """CREATE INDEX IF NOT EXISTS supplier_payments_ref ON supplier_payments(channel, reference_key)
        WHERE reversed_on IS NULL""",
)
BILLS = """
    SELECT s.*, p.name AS product_name, COALESCE((
        SELECT SUM(t.amount) FROM supplier_payments t
        WHERE t.bill_id = s.id AND t.posted_at IS NOT NULL AND t.reversed_on IS NULL
    ), 0) AS paid
    FROM supplier_bills s JOIN products p ON p.id = s.product_id
"""


def ensure_schema(db):
    for statement in SCHEMA:
        db.execute(statement)


def describe(row):
    bill = dict(row)
    total = bill["subtotal"] + bill["tax"]
    bill["total"] = total
    bill["balance"] = total - bill["paid"] if not bill["reversed_on"] else 0
    if bill["reversed_on"]:
        bill["status"] = "Annulée"
    elif not bill["posted_at"]:
        bill["status"] = "Brouillon"
    elif not bill["balance"]:
        bill["status"] = "Réglée"
    elif bill["paid"]:
        bill["status"] = "Partiellement réglée"
    else:
        bill["status"] = "À payer"
    bill["overdue"] = bool(bill["posted_at"] and bill["balance"] and bill["due_on"] < date.today().isoformat())
    return bill


def bill_for(db, bill_id):
    row = db.execute(BILLS + " WHERE s.id = ?", (bill_id,)).fetchone() if 0 < bill_id < 2**63 else None
    if row is None:
        raise HTTPException(404, "Facture ou dépense introuvable.")
    return describe(row)


def payment_for(db, bill_id, payment_id):
    row = db.execute("SELECT * FROM supplier_payments WHERE bill_id = ? AND id = ?",
                     (bill_id, payment_id)).fetchone() if 0 < payment_id < 2**63 else None
    if row is None:
        raise HTTPException(404, "Règlement fournisseur introuvable.")
    return row


def bump_revision(db, bill_id):
    db.execute("UPDATE supplier_bills SET revision = revision + 1 WHERE id = ?", (bill_id,))


def require_revision(bill, revision):
    if bill["revision"] != revision:
        raise HTTPException(409, "Ce dossier a changé. Rechargez-le avant de continuer.")


def require_posted(bill):
    if not bill["posted_at"] or bill["reversed_on"]:
        raise HTTPException(409, "La facture doit être comptabilisée et active.")
