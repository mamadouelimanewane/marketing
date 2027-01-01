"""Espace privé des dépenses et dettes fournisseurs de Torodo."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import billing, owner_visa, supplier_store as suppliers
from .accounting_periods import last_complete_month, month_bounds, require_open_dates
from .billing_followup import xof
from .sales_cycle import checked_date, checked_text


BASE = suppliers.BASE
PAGE_SIZE = 25
Filter = Literal["all", "draft", "open", "overdue", "paid", "reversed"]


def invoice_fields(product: int = Form(ge=1, le=2**63 - 1), supplier: str = Form(), reference: str = Form(),
                   kind: suppliers.Kind = Form(), category: str = Form(), label: str = Form(),
                   invoice_on: str = Form(), due_on: str = Form(), subtotal: str = Form(), tax: str = Form("0"),
                   tax_handling: suppliers.TaxHandling = Form("cost"), evidence: str = Form()):
    invoice_on, due_on = checked_date(invoice_on), checked_date(due_on)
    if not invoice_on <= min(due_on, date.today().isoformat()):
        raise HTTPException(400, "Vérifiez la date de la pièce et son échéance.")
    subtotal, tax = billing.money(subtotal), billing.money(tax)
    if not 0 < subtotal + tax <= billing.MAX_MONEY:
        raise HTTPException(400, "Vérifiez le total de la pièce.")
    if category not in suppliers.CATEGORIES:
        raise HTTPException(400, "Choisissez une catégorie de dépense.")
    supplier = checked_text(supplier, 150, "Indiquez le fournisseur ou le bénéficiaire.", required=True)
    reference = checked_text(reference, 150, "Indiquez le numéro de facture ou de justificatif.", required=True)
    label = checked_text(label, 300, "Indiquez un libellé de 300 caractères maximum.", required=True)
    evidence = checked_text(evidence, 800, "Indiquez la référence de la pièce justificative.", required=True)
    return (product, supplier, billing.reference_key(supplier), reference, billing.reference_key(reference),
            kind, category, label, invoice_on, due_on, subtotal, tax, tax_handling, evidence)


def check_invoice(db, mode, values, current=0):
    if not db.execute("SELECT 1 FROM products WHERE id = ?", (values[0],)).fetchone():
        raise HTTPException(404, "Produit introuvable.")
    if db.execute("""
        SELECT 1 FROM supplier_bills WHERE mode = ? AND supplier_key = ? AND reference_key = ?
        AND reversed_on IS NULL AND id <> ?
    """, (mode, values[2], values[4], current)).fetchone():
        raise HTTPException(409, "Cette pièce fournisseur figure déjà dans Torodo.")


def new_invoice(db, mode, values):
    check_invoice(db, mode, values)
    return db.execute("""
        INSERT INTO supplier_bills(mode, product_id, supplier, supplier_key, reference, reference_key, kind,
            category, label, invoice_on, due_on, subtotal, tax, tax_handling, evidence)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (mode, *values)).lastrowid


def ensure_payment_reference(db, mode, channel, key):
    if db.execute("""
        SELECT 1 FROM supplier_payments p JOIN supplier_bills b ON b.id = p.bill_id
        WHERE b.mode = ? AND p.channel = ? AND p.reference_key = ? AND p.reversed_on IS NULL
    """, (mode, channel, key)).fetchone():
        raise HTTPException(409, "Cette référence de règlement est déjà utilisée dans cet espace.")


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    @router.get("")
    def index(request: Request, mode: suppliers.ExpenseMode = "real", product: int = 0, status: Filter = "all",
              page: int = 1):
        if not 0 <= product < 2**63 or not 1 <= page <= 10**9:
            raise HTTPException(400, "Vérifiez les filtres.")
        today = date.today().isoformat()
        filters = {
            "all": "",
            "draft": "AND posted_at IS NULL",
            "open": "AND posted_at IS NOT NULL AND reversed_on IS NULL AND paid < subtotal + tax",
            "overdue": "AND posted_at IS NOT NULL AND reversed_on IS NULL AND paid < subtotal + tax AND due_on < ?",
            "paid": "AND posted_at IS NOT NULL AND reversed_on IS NULL AND paid = subtotal + tax",
            "reversed": "AND reversed_on IS NOT NULL",
        }
        args = (mode, product, product) + ((today,) if status == "overdue" else ())
        with store.connect() as db:
            suppliers.ensure_schema(db)
            rows = db.execute(f"""
                SELECT * FROM ({suppliers.BILLS}) WHERE mode = ? AND (? = 0 OR product_id = ?) {filters[status]}
                ORDER BY due_on, id DESC LIMIT ? OFFSET ?
            """, (*args, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
            summary = db.execute(f"""
                SELECT COALESCE(SUM(subtotal + tax - paid), 0) AS due,
                    COALESCE(SUM(CASE WHEN due_on < ? THEN subtotal + tax - paid ELSE 0 END), 0) AS late
                FROM ({suppliers.BILLS}) WHERE mode = ? AND (? = 0 OR product_id = ?)
                AND posted_at IS NOT NULL AND reversed_on IS NULL
            """, (today, mode, product, product)).fetchone()
        return render(request, "supplier_list.html", {
            "base": BASE, "mode": mode, "product": product, "products": store.catalogue(), "status": status,
            "page": page, "more": len(rows) > PAGE_SIZE, "summary": summary, "xof": xof,
            "bills": [suppliers.describe(row) for row in rows[:PAGE_SIZE]], "kinds": suppliers.KINDS,
        })

    @router.get("/nouveau")
    def form(request: Request, mode: suppliers.ExpenseMode = "real", product: int = 0):
        return render(request, "supplier_bill.html", {
            "base": BASE, "mode": mode, "product": product, "products": store.catalogue(), "today": date.today().isoformat(),
            "categories": suppliers.CATEGORIES, "kinds": suppliers.KINDS, "bill": None,
        })

    @router.post("")
    def draft(token: str = Form(), mode: suppliers.ExpenseMode = Form(), values=Depends(invoice_fields)):
        require_csrf(token)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill_id = new_invoice(db, mode, values)
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/simulation")
    def sample(token: str = Form()):
        require_csrf(token)
        month = last_complete_month()
        day, due = month_bounds(month)
        reference = f"FOURN-FICTIF-C360-{month}"
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("""
                SELECT id FROM supplier_bills WHERE mode = 'bank' AND reference = ? AND reversed_on IS NULL
            """, (reference,)).fetchone()
            if previous:
                bill_id = previous["id"]
            else:
                product = db.execute("SELECT id FROM products WHERE name = 'Cabinet 360'").fetchone()
                if not product:
                    raise HTTPException(404, "Ajoutez Cabinet 360 au portefeuille.")
                bill_id = new_invoice(db, "bank", (
                    product["id"], "Hébergeur fictif du Baobab", "hébergeur fictif du baobab", reference,
                    billing.reference_key(reference), "invoice", "hosting", "Hébergement Cabinet 360 · exemple",
                    day.isoformat(), due.isoformat(), 20000, 3600, "recoverable", "Justificatif fictif Baobab",
                ))
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.get("/{bill_id}")
    def detail(request: Request, bill_id: int):
        with store.connect() as db:
            suppliers.ensure_schema(db)
            bill = suppliers.bill_for(db, bill_id)
            payments = db.execute("""
                SELECT * FROM supplier_payments WHERE bill_id = ? ORDER BY paid_on, id
            """, (bill_id,)).fetchall()
        return render(request, "supplier_bill.html", {
            "base": BASE, "bill": bill, "mode": bill["mode"], "product": bill["product_id"],
            "products": store.catalogue(), "today": date.today().isoformat(), "xof": xof,
            "categories": suppliers.CATEGORIES, "kinds": suppliers.KINDS, "payments": payments, "channels": suppliers.CHANNELS,
            "post_action": owner_visa.SUPPLIER_POST, "reverse_action": owner_visa.SUPPLIER_REVERSE,
            "pay_action": owner_visa.SUPPLIER_PAYMENT, "pay_reverse_action": owner_visa.SUPPLIER_PAYMENT_REVERSE,
            "pending": any(row["posted_at"] is None for row in payments),
        })

    @router.post("/{bill_id}/brouillon")
    def edit(bill_id: int, token: str = Form(), revision: int = Form(ge=1), values=Depends(invoice_fields)):
        require_csrf(token)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_revision(bill, revision)
            if bill["posted_at"]:
                raise HTTPException(409, "La pièce est déjà comptabilisée.")
            check_invoice(db, bill["mode"], values, bill_id)
            db.execute("""
                UPDATE supplier_bills SET product_id=?, supplier=?, supplier_key=?, reference=?, reference_key=?, kind=?,
                    category=?, label=?, invoice_on=?, due_on=?, subtotal=?, tax=?, tax_handling=?, evidence=?, revision=revision+1
                WHERE id=?
            """, (*values, bill_id))
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/{bill_id}/comptabiliser")
    def post_invoice(request: Request, bill_id: int, token: str = Form(), revision: int = Form(ge=1),
                     visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        owner_visa.require_visa(store, request, owner_visa.SUPPLIER_POST, bill_id, bill_id, revision, visa_ticket, visa_assertion)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_revision(bill, revision)
            if bill["posted_at"]:
                raise HTTPException(409, "La pièce est déjà comptabilisée.")
            require_open_dates(db, bill["mode"], (bill["invoice_on"],))
            db.execute("UPDATE supplier_bills SET posted_at = CURRENT_TIMESTAMP, revision = revision + 1 WHERE id = ?", (bill_id,))
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/{bill_id}/annuler")
    def reverse_invoice(request: Request, bill_id: int, token: str = Form(), revision: int = Form(ge=1),
                        reason: str = Form(), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        reason = checked_text(reason, 600, "Indiquez le motif de l’annulation.", required=True)
        owner_visa.require_visa(store, request, owner_visa.SUPPLIER_REVERSE, bill_id, bill_id, revision, visa_ticket, visa_assertion)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_revision(bill, revision)
            suppliers.require_posted(bill)
            if db.execute("SELECT 1 FROM supplier_payments WHERE bill_id = ? AND reversed_on IS NULL", (bill_id,)).fetchone():
                raise HTTPException(409, "Retirez les brouillons et corrigez les écritures de règlement avant d’annuler cette pièce.")
            today = date.today().isoformat()
            require_open_dates(db, bill["mode"], (today,))
            db.execute("""
                UPDATE supplier_bills SET reversed_on=?, reversal_reason=?, revision=revision+1 WHERE id=?
            """, (today, reason, bill_id))
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/{bill_id}/reglements")
    def draft_payment(bill_id: int, token: str = Form(), revision: int = Form(ge=1), channel: str = Form(),
                      amount: str = Form(), paid_on: str = Form(), reference: str = Form(), evidence: str = Form()):
        require_csrf(token)
        amount, paid_on = billing.money(amount, positive=True), checked_date(paid_on)
        reference = checked_text(reference, 150, "Indiquez une référence de règlement.", required=True)
        evidence = checked_text(evidence, 800, "Indiquez le justificatif de règlement.", required=True)
        if channel not in suppliers.CHANNELS:
            raise HTTPException(400, "Choisissez le canal du règlement effectué.")
        key = billing.reference_key(reference)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_posted(bill)
            suppliers.require_revision(bill, revision)
            if not bill["invoice_on"] <= paid_on <= date.today().isoformat() or amount > bill["balance"]:
                raise HTTPException(409, "Vérifiez la date du règlement et le montant restant dû.")
            ensure_payment_reference(db, bill["mode"], channel, key)
            db.execute("""
                INSERT INTO supplier_payments(bill_id, channel, reference, reference_key, amount, paid_on, evidence)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (bill_id, channel, reference, key, amount, paid_on, evidence))
            suppliers.bump_revision(db, bill_id)
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/{bill_id}/reglements/{payment_id}/retirer")
    def discard_payment(bill_id: int, payment_id: int, token: str = Form(), revision: int = Form(ge=1)):
        require_csrf(token)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_revision(bill, revision)
            changed = db.execute("DELETE FROM supplier_payments WHERE bill_id = ? AND id = ? AND posted_at IS NULL",
                                 (bill_id, payment_id))
            if changed.rowcount != 1:
                raise HTTPException(409, "Ce brouillon n’est plus disponible.")
            suppliers.bump_revision(db, bill_id)
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/{bill_id}/reglements/{payment_id}/comptabiliser")
    def post_payment(request: Request, bill_id: int, payment_id: int, token: str = Form(), revision: int = Form(ge=1),
                     visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        owner_visa.require_visa(store, request, owner_visa.SUPPLIER_PAYMENT, bill_id, payment_id, revision, visa_ticket, visa_assertion)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_posted(bill)
            suppliers.require_revision(bill, revision)
            payment = suppliers.payment_for(db, bill_id, payment_id)
            if payment["posted_at"] or payment["amount"] > bill["balance"]:
                raise HTTPException(409, "Le règlement ou le solde a changé. Rechargez le dossier.")
            require_open_dates(db, bill["mode"], (payment["paid_on"],))
            db.execute("UPDATE supplier_payments SET posted_at = CURRENT_TIMESTAMP WHERE id = ?", (payment_id,))
            suppliers.bump_revision(db, bill_id)
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    @router.post("/{bill_id}/reglements/{payment_id}/corriger")
    def reverse_payment(request: Request, bill_id: int, payment_id: int, token: str = Form(), revision: int = Form(ge=1),
                        reason: str = Form(), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        reason = checked_text(reason, 600, "Indiquez le motif de la correction.", required=True)
        owner_visa.require_visa(store, request, owner_visa.SUPPLIER_PAYMENT_REVERSE, bill_id, payment_id, revision,
                                visa_ticket, visa_assertion)
        with store.connect() as db:
            suppliers.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = suppliers.bill_for(db, bill_id)
            suppliers.require_posted(bill)
            suppliers.require_revision(bill, revision)
            payment = suppliers.payment_for(db, bill_id, payment_id)
            if not payment["posted_at"] or payment["reversed_on"]:
                raise HTTPException(409, "Le règlement doit être comptabilisé et actif.")
            today = date.today().isoformat()
            require_open_dates(db, bill["mode"], (today,))
            db.execute("UPDATE supplier_payments SET reversed_on = ?, reversal_reason = ? WHERE id = ?",
                       (today, reason, payment_id))
            suppliers.bump_revision(db, bill_id)
        return RedirectResponse(f"{BASE}/{bill_id}", status_code=303)

    return router
