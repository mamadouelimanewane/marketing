"""Brouillons de facture, soldes et scénarios de rapprochement."""
from datetime import date, timedelta
import json
import re
import unicodedata

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import sales_cycle_store as cycle
from .crm_storage import activity
from .quotes import CADENCES
from .sales_cycle import PAGE_SIZE, checked_date, checked_text, contract_for, page_args, subscription_for, version_for


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS billing_drafts (
        id INTEGER PRIMARY KEY,
        product_id INTEGER NOT NULL REFERENCES products(id),
        contract_id INTEGER REFERENCES customer_contracts(id),
        subscription_id INTEGER REFERENCES customer_subscriptions(id),
        mode TEXT NOT NULL CHECK(mode IN ('draft', 'simulation')),
        source_key TEXT NOT NULL UNIQUE,
        organization TEXT NOT NULL,
        product_name TEXT NOT NULL,
        currency TEXT NOT NULL CHECK(currency = 'XOF'),
        cadence TEXT NOT NULL CHECK(cadence IN ('once', 'month', 'year')),
        period_on TEXT NOT NULL,
        lines TEXT NOT NULL,
        subtotal INTEGER NOT NULL CHECK(subtotal >= 0),
        planned_on TEXT NOT NULL,
        due_on TEXT NOT NULL,
        tax_amount INTEGER CHECK(tax_amount >= 0),
        tax_basis TEXT NOT NULL,
        note TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        simulated_on TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK ((mode = 'simulation' AND contract_id IS NULL AND subscription_id IS NULL)
            OR (mode = 'draft' AND contract_id IS NOT NULL AND simulated_on IS NULL))
    )""",
    """CREATE INDEX IF NOT EXISTS billing_drafts_scope ON billing_drafts(mode, product_id, due_on, id)""",
    """CREATE TABLE IF NOT EXISTS billing_simulated_receipts (
        id INTEGER PRIMARY KEY,
        bill_id INTEGER NOT NULL REFERENCES billing_drafts(id),
        channel TEXT NOT NULL CHECK(channel IN ('bank', 'mobile', 'other')),
        reference TEXT NOT NULL,
        reference_key TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK(amount > 0),
        received_on TEXT NOT NULL,
        evidence TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reversed_at TEXT,
        reversal_reason TEXT,
        UNIQUE(bill_id, channel, reference_key)
    )""",
    """CREATE TABLE IF NOT EXISTS billing_issued_invoices (
        bill_id INTEGER PRIMARY KEY REFERENCES billing_drafts(id),
        reference TEXT NOT NULL,
        reference_key TEXT NOT NULL UNIQUE,
        issued_on TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS billing_payments (
        id INTEGER PRIMARY KEY,
        bill_id INTEGER NOT NULL REFERENCES billing_issued_invoices(bill_id),
        channel TEXT NOT NULL CHECK(channel IN ('bank', 'wave', 'mobile', 'other')),
        reference TEXT NOT NULL,
        reference_key TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK(amount > 0),
        received_on TEXT NOT NULL,
        evidence TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reversed_at TEXT,
        reversal_reason TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS billing_payments_bill ON billing_payments(bill_id)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS billing_payments_active_ref ON billing_payments(channel, reference_key)
        WHERE reversed_at IS NULL""",
)
CHANNELS = {"bank": "Virement", "mobile": "Paiement mobile", "other": "Autre"}
PAYMENT_CHANNELS = {**CHANNELS, "wave": "Wave"}
MODES = {"draft": "Factures et brouillons", "simulation": "Simulations"}
STATES = {"prepared": "Brouillon", "testing": "Simulation à lancer", "unpaid": "À régler",
          "partial": "Partiellement réglée", "paid": "Soldée"}
MAX_MONEY = 60_000_000_000_000
SAMPLE_KEY = "simulation:cabinet360:pilot-v1"
WAVE_SAMPLE_KEY = "simulation:cabinet360:wave-v1"
WAVE_OVERDUE_KEY = "simulation:cabinet360:wave-overdue-v1"
WAVE_KEYS = {WAVE_SAMPLE_KEY, WAVE_OVERDUE_KEY}
BANK_SAMPLE_KEY = "simulation:cabinet360:banque-v1"
BILLS = """
    SELECT b.*, i.reference AS invoice_ref, i.issued_on,
        COALESCE(CASE b.mode WHEN 'simulation' THEN (
            SELECT SUM(amount) FROM billing_simulated_receipts WHERE bill_id = b.id AND reversed_at IS NULL
        ) ELSE (
            SELECT SUM(amount) FROM billing_payments WHERE bill_id = b.id AND reversed_at IS NULL
        ) END, 0) AS paid
    FROM billing_drafts b
    LEFT JOIN billing_issued_invoices i ON i.bill_id = b.id
"""


def ensure_schema(db):
    cycle.ensure_schema(db)
    for statement in SCHEMA:
        db.execute(statement)


def money(value, *, optional=False, positive=False):
    if value == "" and optional:
        return None
    if not re.fullmatch(r"[0-9]{1,14}", value):
        raise HTTPException(400, "Saisissez un montant entier en F CFA.")
    amount = int(value)
    if amount > MAX_MONEY or (positive and amount == 0):
        raise HTTPException(400, "Ce montant sort de la plage prise en charge.")
    return amount


def describe(row, today):
    total = None if row["tax_amount"] is None else row["subtotal"] + row["tax_amount"]
    balance = total - row["paid"] if row["simulated_on"] or row["issued_on"] else None
    if balance is None:
        state = "testing" if row["mode"] == "simulation" else "prepared"
    elif balance == 0:
        state = "paid"
    else:
        state = "partial" if row["paid"] else "unpaid"
    return {**dict(row), "state": state, "balance": balance, "total": total,
            "late": balance is not None and balance > 0 and row["due_on"] < today}


def bill_for(db, bill_id):
    row = db.execute(BILLS + " WHERE b.id = ?", (bill_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Dossier de facturation introuvable.")
    return describe(row, date.today().isoformat())


def recurring_source(subscription_id, period_on):
    return f"subscription:{subscription_id}:{period_on}"


def prepare_draft(db, contract, cadence, period_on, subscription=None, *, planned_on=None, payment_days=30):
    if not contract["signature_on"]:
        raise HTTPException(409, "Consignez d’abord la signature du contrat.")
    version = version_for(db, contract["opportunity_id"], contract["quote_version_id"])
    selected = [line for line in cycle.snapshot_lines(version) if line["cadence"] == cadence]
    if not selected:
        raise HTTPException(409, "Le devis lié au contrat ne contient pas de ligne pour cette période.")
    subscription_id = subscription["id"] if subscription else None
    source_key = recurring_source(subscription_id, period_on) if subscription else f"contract:{contract['id']}:once"
    existing = db.execute("SELECT id FROM billing_drafts WHERE source_key = ?", (source_key,)).fetchone()
    if existing:
        return existing["id"]
    planned = planned_on or date.today()
    bill_id = db.execute("""
        INSERT INTO billing_drafts(product_id, contract_id, subscription_id, mode, source_key, organization,
            product_name, currency, cadence, period_on, lines, subtotal, planned_on, due_on, tax_basis, note)
        VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '')
    """, (contract["product_id"], contract["id"], subscription_id, source_key, version["organization"],
          version["product_name"], version["currency"], cadence, period_on, json.dumps(selected, ensure_ascii=False),
          sum(line["quantity"] * line["unit_price"] for line in selected),
          planned.isoformat(), (planned + timedelta(days=payment_days)).isoformat())).lastrowid
    activity(db, contract["opportunity_id"], "Brouillon de facture préparé",
             f"{CADENCES[cadence]} · {period_on}")
    return bill_id


def selected_periods(db, subscription):
    renewed = db.execute("""
        SELECT renewal_on FROM subscription_events
        WHERE subscription_id = ? AND action = 'renew' ORDER BY renewal_on DESC
    """, (subscription["id"],)).fetchall()
    return [row["renewal_on"] for row in renewed] + [subscription["starts_on"]]


def draft_editable(bill, revision):
    if bill["revision"] != revision or bill["simulated_on"] or bill["issued_on"]:
        raise HTTPException(409, "Le brouillon a changé ou ses montants ont été figés.")


def reference_key(reference):
    return " ".join(unicodedata.normalize("NFKC", reference).casefold().split())


def bump_revision(db, bill_id):
    db.execute("UPDATE billing_drafts SET revision = revision + 1 WHERE id = ?", (bill_id,))


def payment_log(db, bill):
    table = "billing_simulated_receipts" if bill["mode"] == "simulation" else "billing_payments"
    return db.execute(f"SELECT * FROM {table} WHERE bill_id = ? ORDER BY received_on DESC, id DESC",
                      (bill["id"],)).fetchall()


def simulation_open(bill):
    if bill["mode"] != "simulation" or not bill["simulated_on"]:
        raise HTTPException(409, "Ouvrez un scénario de règlement dans l’espace de simulation.")
    if bill["source_key"] in WAVE_KEYS or bill["source_key"] == BANK_SAMPLE_KEY:
        raise HTTPException(409, "Ouvrez le simulateur associé à ce règlement fictif.")


def routes(store, render, require_csrf):
    router = APIRouter()

    @router.get("/facturation")
    def index(request: Request, mode: str = "draft", product: int = 0, page: int = 1, status: str = "all"):
        limit, offset = page_args(product, page)
        if mode not in MODES or status not in {"all", "overdue"}:
            raise HTTPException(400, "Choisissez un espace de facturation.")
        today = date.today().isoformat()
        with store.connect() as db:
            ensure_schema(db)
            rows = db.execute("SELECT * FROM (" + BILLS + " WHERE b.mode = ? AND (? = 0 OR b.product_id = ?)) AS bills" + """
                WHERE (? = 'all' OR (((subscription_id IS NOT NULL AND issued_on IS NOT NULL) OR simulated_on IS NOT NULL)
                    AND due_on < ? AND subtotal + tax_amount > paid))
                ORDER BY due_on, id DESC LIMIT ? OFFSET ?
            """, (mode, product, product, status, today, limit, offset)).fetchall()
            scenario = db.execute("SELECT 1 FROM products WHERE name = 'Cabinet 360' AND (? = 0 OR id = ?)",
                                  (product, product)).fetchone()
            scenario_available = scenario is not None
        return render(request, "billing_list.html", {
            "mode": mode, "modes": MODES, "states": STATES, "products": store.catalogue(), "product": product,
            "bills": [describe(row, today) for row in rows[:PAGE_SIZE]], "page": page,
            "more": len(rows) > PAGE_SIZE, "scenario_available": scenario_available, "status": status,
        })

    @router.post("/contrats/{contract_id}/facturation")
    def contract_bill(contract_id: int, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            contract = contract_for(db, contract_id)
            bill_id = prepare_draft(db, contract, "once", contract["starts_on"])
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.get("/abonnements/{subscription_id}/facturation")
    def subscription_periods(request: Request, subscription_id: int):
        with store.connect() as db:
            ensure_schema(db)
            current = subscription_for(db, subscription_id)
            periods = selected_periods(db, current)
            bills = db.execute("""
                SELECT b.id, b.period_on, i.reference FROM billing_drafts b
                LEFT JOIN billing_issued_invoices i ON i.bill_id = b.id WHERE b.subscription_id = ?
            """, (subscription_id,)).fetchall()
        return render(request, "billing_periods.html", {
            "current": current, "periods": sorted(set(periods) | {row["period_on"] for row in bills}, reverse=True),
            "by_period": {row["period_on"]: row for row in bills},
            "cadences": CADENCES,
        })

    @router.post("/abonnements/{subscription_id}/facturation")
    def subscription_bill(subscription_id: int, token: str = Form(), period_on: str = Form()):
        require_csrf(token)
        period_on = checked_date(period_on)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = subscription_for(db, subscription_id)
            if period_on not in selected_periods(db, current):
                raise HTTPException(409, "Choisissez la prise d’effet ou un renouvellement consigné.")
            contract = contract_for(db, current["contract_id"])
            bill_id = prepare_draft(db, contract, current["cadence"], period_on, current)
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.post("/facturation/simulation")
    def prepare_sample(token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT id FROM billing_drafts WHERE source_key = ?", (SAMPLE_KEY,)).fetchone()
            if previous:
                bill_id = previous["id"]
            else:
                product = db.execute("SELECT id, name FROM products WHERE name = 'Cabinet 360'").fetchone()
                if not product:
                    raise HTTPException(404, "Ajoutez Cabinet 360 au portefeuille pour ouvrir son scénario.")
                today = date.today()
                lines = [{"label": "Abonnement Cabinet 360 · scénario fictif", "cadence": "month",
                          "quantity": 2, "unit_price": 30000}]
                bill_id = db.execute("""
                    INSERT INTO billing_drafts(product_id, mode, source_key, organization, product_name,
                        currency, cadence, period_on, lines, subtotal, planned_on, due_on, tax_amount, tax_basis, note)
                    VALUES (?, 'simulation', ?, 'Cabinet fictif du Baobab', ?, 'XOF', 'month',
                            ?, ?, 60000, ?, ?, 0, 'Hypothèse du scénario', 'Données fictives.')
                """, (product["id"], SAMPLE_KEY, product["name"], today.isoformat(),
                      json.dumps(lines, ensure_ascii=False), today.isoformat(),
                      (today + timedelta(days=14)).isoformat())).lastrowid
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.get("/facturation/{bill_id}")
    def page(request: Request, bill_id: int):
        today = date.today().isoformat()
        with store.connect() as db:
            ensure_schema(db)
            bill = bill_for(db, bill_id)
            receipts = payment_log(db, bill)
        return render(request, "billing_detail.html", {
            "bill": bill, "lines": json.loads(bill["lines"]), "receipts": receipts,
            "channels": CHANNELS, "payment_channels": PAYMENT_CHANNELS, "states": STATES, "cadences": CADENCES,
            "today": today, "wave_simulation": bill["source_key"] in WAVE_KEYS,
            "wave_overdue": bill["source_key"] == WAVE_OVERDUE_KEY,
            "bank_simulation": bill["source_key"] == BANK_SAMPLE_KEY,
        })

    @router.post("/facturation/{bill_id}")
    def edit(bill_id: int, token: str = Form(), revision: int = Form(ge=1), planned_on: str = Form(),
             due_on: str = Form(), tax_amount: str = Form(""), tax_basis: str = Form(""), note: str = Form("")):
        require_csrf(token)
        planned_on, due_on = checked_date(planned_on), checked_date(due_on)
        if due_on < planned_on:
            raise HTTPException(400, "L’échéance doit être à la date prévue ou après.")
        tax = money(tax_amount, optional=True)
        basis = checked_text(tax_basis, 800, "Documentez la base du montant de taxe.", required=tax is not None)
        if tax is None:
            basis = ""
        note = checked_text(note, 2000, "Limitez la note à 2 000 caractères.")
        values = (planned_on, due_on, tax, basis, note)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = bill_for(db, bill_id)
            draft_editable(bill, revision)
            if values != tuple(bill[field] for field in ("planned_on", "due_on", "tax_amount", "tax_basis", "note")):
                db.execute("""
                    UPDATE billing_drafts SET planned_on = ?, due_on = ?, tax_amount = ?, tax_basis = ?, note = ?,
                        revision = revision + 1 WHERE id = ?
                """, (*values, bill_id))
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.post("/facturation/{bill_id}/ouvrir-simulation")
    def open_simulation(bill_id: int, token: str = Form(), revision: int = Form(ge=1)):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = bill_for(db, bill_id)
            if bill["mode"] != "simulation":
                raise HTTPException(409, "Ce dossier correspond à un brouillon de facture.")
            if not bill["simulated_on"]:
                draft_editable(bill, revision)
                if bill["tax_amount"] is None:
                    raise HTTPException(400, "Renseignez l’hypothèse de taxe du scénario, y compris si elle est nulle.")
                db.execute("""
                    UPDATE billing_drafts SET simulated_on = CURRENT_TIMESTAMP, revision = revision + 1 WHERE id = ?
                """, (bill_id,))
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.post("/facturation/{bill_id}/reglements-simules")
    def record_receipt(bill_id: int, token: str = Form(), amount: str = Form(), channel: str = Form(),
                       reference: str = Form(), received_on: str = Form(), evidence: str = Form()):
        require_csrf(token)
        received_on = checked_date(received_on)
        reference = checked_text(reference, 150, "Indiquez une référence de règlement.", required=True)
        ref_key = reference_key(reference)
        if not ref_key or channel not in CHANNELS:
            raise HTTPException(400, "Vérifiez la référence et le canal de règlement.")
        proof = checked_text(evidence, 800, "Indiquez la référence du justificatif fictif.", required=True)
        paid = money(amount, positive=True)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = bill_for(db, bill_id)
            simulation_open(bill)
            if not bill["planned_on"] <= received_on <= date.today().isoformat():
                raise HTTPException(400, "La date du règlement fictif doit se situer entre la date prévue et aujourd’hui.")
            existing = db.execute("""
                SELECT amount, received_on, evidence, reversed_at FROM billing_simulated_receipts
                WHERE bill_id = ? AND channel = ? AND reference_key = ?
            """, (bill_id, channel, ref_key)).fetchone()
            if existing:
                if (existing["reversed_at"] or existing["amount"] != paid or existing["received_on"] != received_on
                        or existing["evidence"] != proof):
                    raise HTTPException(409, "Cette référence existe déjà avec un autre état ou justificatif.")
            else:
                if paid > bill["balance"]:
                    raise HTTPException(409, "Le montant dépasse le solde de la simulation.")
                db.execute("""
                    INSERT INTO billing_simulated_receipts(bill_id, channel, reference, reference_key, amount,
                                                           received_on, evidence) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (bill_id, channel, reference, ref_key, paid, received_on, proof))
                bump_revision(db, bill_id)
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.post("/facturation/{bill_id}/reglements-simules/{receipt_id}/annuler")
    def reverse_receipt(bill_id: int, receipt_id: int, token: str = Form(), reason: str = Form()):
        require_csrf(token)
        reason = checked_text(reason, 600, "Indiquez le motif de la correction.", required=True)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            simulation_open(bill_for(db, bill_id))
            receipt = db.execute("""
                SELECT reversal_reason, reversed_at FROM billing_simulated_receipts WHERE id = ? AND bill_id = ?
            """, (receipt_id, bill_id)).fetchone()
            if not receipt:
                raise HTTPException(404, "Règlement fictif introuvable dans ce dossier.")
            if receipt["reversed_at"]:
                if receipt["reversal_reason"] != reason:
                    raise HTTPException(409, "La correction de ce règlement est déjà consignée.")
            else:
                db.execute("""
                    UPDATE billing_simulated_receipts SET reversed_at = CURRENT_TIMESTAMP, reversal_reason = ? WHERE id = ?
                """, (reason, receipt_id))
                bump_revision(db, bill_id)
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    return router
