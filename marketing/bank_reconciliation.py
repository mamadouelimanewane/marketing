"""Rapprochement des mouvements importés avec les règlements déjà constatés."""
from datetime import date
from pathlib import PureWindowsPath
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from . import bank_statements as statements
from . import owner_visa, supplier_store as suppliers
from .accounting_periods import require_open_dates
from .billing import BANK_SAMPLE_KEY
from .billing_followup import xof
from .sales_cycle import checked_text


BASE = "/facturation/rapprochement"
BankMode = Literal["real", "bank"]
Status = Literal["all", "open", "matched"]
PAGE_SIZE = 25
MAX_DATE_GAP = 3
MOVEMENT_JOINS = """
    FROM bank_movements m JOIN bank_accounts a ON a.id = m.account_id
    JOIN bank_imports i ON i.id = m.import_id
    LEFT JOIN bank_matches n ON n.movement_id = m.id AND n.revoked_at IS NULL
    LEFT JOIN billing_payments p ON p.id = n.payment_id
    LEFT JOIN billing_simulated_receipts s ON s.id = n.simulated_payment_id
    LEFT JOIN bank_supplier_matches u ON u.movement_id = m.id AND u.revoked_at IS NULL
    LEFT JOIN supplier_payments q ON q.id = u.payment_id
"""
MOVEMENTS = """
    SELECT m.*, a.label AS account, a.mode, i.filename, i.imported_at,
           COALESCE(n.id, u.id) AS match_id, COALESCE(p.bill_id, s.bill_id, q.bill_id) AS bill_id,
           COALESCE(p.reference, s.reference, q.reference) AS reconciled_reference,
           COALESCE(p.reversed_at, s.reversed_at, q.reversed_on) AS payment_reversed_at
""" + MOVEMENT_JOINS


def movement_for(db, movement_id):
    if 0 < movement_id < 2**63:
        row = db.execute(MOVEMENTS + " WHERE m.id = ?", (movement_id,)).fetchone()
        if row:
            return row
    raise HTTPException(404, "Mouvement bancaire introuvable.")


def candidates(db, movement, *, payment_id=None):
    if movement["match_id"]:
        return []
    payables = movement["amount"] < 0
    amount = abs(movement["amount"])
    if payables:
        ledger = "supplier_payments p JOIN supplier_bills b ON b.id = p.bill_id JOIN products k ON k.id = b.product_id"
        match_table, match_column = "bank_supplier_matches", "payment_id"
        invoice, company, product, paid_on = "b.reference", "b.supplier", "k.name", "p.paid_on"
        condition = "p.posted_at IS NOT NULL AND p.reversed_on IS NULL AND b.mode = ? AND b.reversed_on IS NULL"
        scope = (movement["mode"],)
    elif movement["mode"] == "bank":
        table, match_column = "billing_simulated_receipts", "simulated_payment_id"
        invoice = "'SIMULATION-' || b.id"
        join, condition = "", "p.reversed_at IS NULL AND b.mode = 'simulation' AND b.source_key = ?"
        scope = (BANK_SAMPLE_KEY,)
    else:
        table, match_column = "billing_payments", "payment_id"
        invoice = "i.reference"
        join = "JOIN billing_issued_invoices i ON i.bill_id = b.id"
        condition, scope = "p.reversed_at IS NULL AND b.mode = 'draft' AND b.subscription_id IS NOT NULL", ()
    if not payables:
        ledger = f"{table} p JOIN billing_drafts b ON b.id = p.bill_id {join}"
        match_table = "bank_matches"
        company, product, paid_on = "b.organization", "b.product_name", "p.received_on"
    day = date.fromisoformat(movement["booked_on"])
    from_day = date.fromordinal(max(1, day.toordinal() - MAX_DATE_GAP)).isoformat()
    to_day = date.fromordinal(min(date.max.toordinal(), day.toordinal() + MAX_DATE_GAP)).isoformat()
    rows = db.execute(f"""
        SELECT p.id, p.bill_id, p.reference, p.amount, {paid_on} AS received_on, {company} AS organization,
               {product} AS product_name, {invoice} AS invoice_ref, n.id AS prior_match,
               (p.reference_key = ? AND ? <> '') AS same_reference,
               (p.amount = ? AND {paid_on} BETWEEN ? AND ?) AS compatible
        FROM {ledger}
        LEFT JOIN {match_table} n ON n.{match_column} = p.id AND n.revoked_at IS NULL
        WHERE p.channel = 'bank' AND (? IS NULL OR p.id = ?) AND {condition}
          AND ((? <> '' AND p.reference_key = ?) OR (p.amount = ? AND {paid_on} BETWEEN ? AND ?))
        ORDER BY compatible DESC, same_reference DESC, n.id IS NOT NULL, {paid_on} DESC, p.id DESC
        LIMIT 21
    """, (movement["reference_key"], movement["reference_key"], amount, from_day, to_day,
          payment_id, payment_id, *scope, movement["reference_key"], movement["reference_key"],
          amount, from_day, to_day)).fetchall()
    return rows


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    @router.get("")
    def index(request: Request, mode: BankMode = "real", compte: int = 0, statut: Status = "open",
              page: int = 1, lot: int = 0, deja: bool = False):
        if not 0 <= compte < 2**63 or not 0 <= lot < 2**63 or not 1 <= page <= 10**9:
            raise HTTPException(400, "Choisissez un compte et une page valides.")
        with store.connect() as db:
            statements.ensure_schema(db)
            accounts = db.execute("SELECT * FROM bank_accounts WHERE mode = ? ORDER BY label, id", (mode,)).fetchall()
            if compte and not any(row["id"] == compte for row in accounts):
                raise HTTPException(404, "Compte bancaire introuvable dans cet espace.")
            selected = compte or (accounts[0]["id"] if accounts else 0)
            imports = db.execute("""
                SELECT * FROM bank_imports WHERE account_id = ? ORDER BY id DESC LIMIT 10
            """, (selected,)).fetchall()
            batch = db.execute("SELECT * FROM bank_imports WHERE id = ? AND account_id = ?", (lot, selected)).fetchone()
            rows = db.execute(MOVEMENTS + """
                WHERE m.account_id = ? AND (
                    ? = 'all' OR (? = 'open' AND (COALESCE(n.id, u.id) IS NULL OR COALESCE(p.reversed_at, s.reversed_at, q.reversed_on) IS NOT NULL))
                    OR (? = 'matched' AND COALESCE(n.id, u.id) IS NOT NULL AND COALESCE(p.reversed_at, s.reversed_at, q.reversed_on) IS NULL))
                ORDER BY m.booked_on DESC, m.id DESC LIMIT ? OFFSET ?
            """, (selected, statut, statut, statut, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
            summary = db.execute("""
                SELECT COUNT(*) AS total, COUNT(CASE WHEN COALESCE(n.id, u.id) IS NOT NULL
                    AND COALESCE(p.reversed_at, s.reversed_at, q.reversed_on) IS NULL THEN 1 END) AS matched
            """ + MOVEMENT_JOINS + " WHERE m.account_id = ?", (selected,)).fetchone()
        return render(request, "bank_reconciliation.html", {
            "base": BASE, "mode": mode, "accounts": accounts, "selected": selected, "page": page, "status": statut,
            "movements": rows[:PAGE_SIZE], "more": len(rows) > PAGE_SIZE, "summary": summary,
            "imports": imports, "batch": batch, "already_imported": deja, "xof": xof,
        })

    @router.post("/importer")
    def upload(token: str = Form(), mode: BankMode = Form(), account: str = Form(), file: UploadFile = File()):
        require_csrf(token)
        filename = PureWindowsPath(file.filename or "").name
        if not filename.lower().endswith(".csv") or len(filename) > 180 or not filename.isprintable():
            raise HTTPException(400, "Choisissez un fichier .csv avec un nom valide.")
        content = file.file.read(statements.CSV_LIMIT + 1)
        rows = statements.parse_statement(content)
        with store.connect() as db:
            statements.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            account_id, batch, repeated = statements.import_statement(db, mode, account, filename, content, rows)
        return RedirectResponse(f"{BASE}?mode={mode}&compte={account_id}&lot={batch}&statut=all&deja={int(repeated)}", status_code=303)

    @router.post("/simulation")
    def sample(token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            statements.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            content = statements.bank_fixture(db)
            account, batch, repeated = statements.import_statement(db, "bank", "Compte fictif Cabinet 360",
                "releve-cabinet360-fictif.csv", content, statements.parse_statement(content))
        return RedirectResponse(f"{BASE}?mode=bank&compte={account}&lot={batch}&statut=all&deja={int(repeated)}", status_code=303)

    @router.get("/mouvements/{movement_id}")
    def detail(request: Request, movement_id: int):
        with store.connect() as db:
            statements.ensure_schema(db)
            movement = movement_for(db, movement_id)
            proposals = candidates(db, movement)
            if movement["amount"] < 0:
                history = db.execute("""
                    SELECT n.id, n.matched_at, n.revoked_at, n.reason, s.reference
                    FROM bank_supplier_matches n JOIN supplier_payments s ON s.id = n.payment_id
                    WHERE n.movement_id = ? ORDER BY n.id DESC
                """, (movement_id,)).fetchall()
            else:
                history = db.execute("""
                SELECT n.id, n.matched_at, n.revoked_at, n.reason, COALESCE(p.reference, s.reference) AS reference
                FROM bank_matches n LEFT JOIN billing_payments p ON p.id = n.payment_id
                LEFT JOIN billing_simulated_receipts s ON s.id = n.simulated_payment_id
                WHERE n.movement_id = ? ORDER BY n.id DESC
                """, (movement_id,)).fetchall()
        return render(request, "bank_movement.html", {
            "base": BASE, "movement": movement, "proposals": proposals[:20], "more": len(proposals) > 20,
            "history": history, "xof": xof, "visa_match": owner_visa.BANK_MATCH,
            "visa_unmatch": owner_visa.BANK_UNMATCH, "date_gap": MAX_DATE_GAP,
            "bill_base": suppliers.BASE if movement["amount"] < 0 else "/facturation",
        })

    @router.post("/mouvements/{movement_id}/rapprocher")
    def match(request: Request, movement_id: int, token: str = Form(), payment: int = Form(ge=1),
              visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        owner_visa.require_visa(store, request, owner_visa.BANK_MATCH, movement_id, payment, 1, visa_ticket, visa_assertion)
        with store.connect() as db:
            statements.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            movement = movement_for(db, movement_id)
            proposals = candidates(db, movement, payment_id=payment)
            if not proposals or not proposals[0]["compatible"] or proposals[0]["prior_match"]:
                raise HTTPException(409, "Ce règlement ne peut plus être rapproché. Vérifiez le montant, la date et les liens existants.")
            require_open_dates(db, movement["mode"], (movement["booked_on"], proposals[0]["received_on"]))
            if movement["amount"] < 0:
                db.execute("INSERT INTO bank_supplier_matches(movement_id, payment_id) VALUES (?, ?)", (movement_id, payment))
            else:
                payment_ids = (None, payment) if movement["mode"] == "bank" else (payment, None)
                db.execute("""
                    INSERT INTO bank_matches(movement_id, payment_id, simulated_payment_id) VALUES (?, ?, ?)
                """, (movement_id, *payment_ids))
        return RedirectResponse(f"{BASE}/mouvements/{movement_id}", status_code=303)

    @router.post("/mouvements/{movement_id}/delier")
    def unmatch(request: Request, movement_id: int, token: str = Form(), match_id: int = Form(ge=1),
                reason: str = Form(), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        reason = checked_text(reason, 600, "Renseignez le motif de la correction.", required=True)
        owner_visa.require_visa(store, request, owner_visa.BANK_UNMATCH, movement_id, match_id, 1, visa_ticket, visa_assertion)
        with store.connect() as db:
            statements.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            movement = movement_for(db, movement_id)
            if movement["match_id"] != match_id:
                raise HTTPException(409, "Ce lien a déjà été retiré ou appartient à un autre mouvement.")
            if movement["amount"] < 0:
                table = "bank_supplier_matches"
                linked = db.execute("""
                    SELECT p.paid_on AS received_on FROM bank_supplier_matches n
                    JOIN supplier_payments p ON p.id = n.payment_id WHERE n.id = ?
                """, (match_id,)).fetchone()
            else:
                table = "bank_matches"
                linked = db.execute("""
                    SELECT COALESCE(p.received_on, s.received_on) AS received_on FROM bank_matches n
                    LEFT JOIN billing_payments p ON p.id = n.payment_id
                    LEFT JOIN billing_simulated_receipts s ON s.id = n.simulated_payment_id WHERE n.id = ?
                """, (match_id,)).fetchone()
            require_open_dates(db, movement["mode"], (movement["booked_on"], linked["received_on"]))
            changed = db.execute(f"""
                UPDATE {table} SET revoked_at = CURRENT_TIMESTAMP, reason = ?
                WHERE id = ? AND movement_id = ? AND revoked_at IS NULL
            """, (reason, match_id, movement_id))
            if changed.rowcount != 1:
                raise HTTPException(409, "Ce lien a déjà été retiré ou appartient à un autre mouvement.")
        return RedirectResponse(f"{BASE}/mouvements/{movement_id}", status_code=303)

    return router
