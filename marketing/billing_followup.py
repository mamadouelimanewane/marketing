"""Règlements constatés, reçus et brouillons de relance des abonnements."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from . import billing, owner_visa
from .accounting_periods import require_open_dates
from .sales_cycle import checked_date, checked_text


Document = Literal["recu", "relance"]
DOCUMENTS = {"recu": ("Reçu de paiement", owner_visa.RECEIPT_EXPORT),
             "relance": ("Brouillon de relance", owner_visa.REMINDER_EXPORT)}


def check_revision(bill, revision):
    if bill["revision"] != revision:
        raise HTTPException(409, "Les données de facturation ont changé. Rechargez la fiche.")


def require_issued_subscription(bill):
    if not bill["subscription_id"] or not bill["issued_on"]:
        raise HTTPException(409, "Consignez d’abord la facture d’abonnement déjà émise.")


def xof(amount):
    return f"{amount:,}".replace(",", " ") + " F CFA"


def document_for(db, bill, kind, payment_id):
    simulated = bill["mode"] == "simulation"
    if not simulated:
        require_issued_subscription(bill)
    reference = f"SIMULATION-{bill['id']}" if simulated else bill["invoice_ref"]
    subject = ""
    if kind == "recu":
        table = "billing_simulated_receipts" if simulated else "billing_payments"
        payment = db.execute(f"SELECT * FROM {table} WHERE id = ? AND bill_id = ?",
                             (payment_id, bill["id"])).fetchone()
        if not payment:
            raise HTTPException(404, "Règlement introuvable pour cette facture.")
        if payment["reversed_at"]:
            raise HTTPException(409, "Ce règlement a été corrigé. Son reçu est indisponible.")
        channel = "Wave (fictif)" if bill["source_key"] in billing.WAVE_KEYS else billing.PAYMENT_CHANNELS[payment["channel"]]
        body = (f"Reçu : {'SIM-' if simulated else ''}RECU-{bill['id']}-{payment_id}\n"
                f"Client : {bill['organization']}\n"
                f"Abonnement : {bill['product_name']} · Période du {bill['period_on']}\n"
                f"Facture : {reference}\n"
                f"Montant reçu : {xof(payment['amount'])}\n"
                f"Date du règlement : {payment['received_on']}\n"
                f"Mode de règlement : {channel}\n"
                f"Référence de transaction : {payment['reference']}")
    else:
        if payment_id:
            raise HTTPException(400, "Une relance s’applique au solde de la facture.")
        if not bill["late"]:
            raise HTTPException(409, "La relance est disponible lorsqu’un solde reste dû après l’échéance.")
        subject = f"Suivi de la facture {reference} · {bill['product_name']}"
        body = (f"Bonjour,\n\nNous revenons vers votre équipe au sujet de la facture {reference} "
                f"pour l’abonnement {bill['product_name']} (période du {bill['period_on']}). "
                f"Son échéance était le {bill['due_on']}.\n\n"
                f"Montant de la facture : {xof(bill['total'])}\n"
                f"Règlements rapprochés : {xof(bill['paid'])}\n"
                f"Solde restant : {xof(bill['balance'])}\n\n"
                "Si vous avez déjà réglé ce solde, merci de nous communiquer la référence du paiement. "
                "Nous restons à votre disposition pour vérifier la situation avec vous.\n\nCordialement,")
    if simulated:
        body = "SIMULATION · DOCUMENT FICTIF\n\n" + body
    return subject, body


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/facturation/{bill_id}")

    @router.post("/facture-emise")
    def record_invoice(bill_id: int, token: str = Form(), revision: int = Form(ge=1),
                       reference: str = Form(), issued_on: str = Form()):
        require_csrf(token)
        issued_on = checked_date(issued_on)
        reference = checked_text(reference, 150, "Indiquez le numéro de la facture émise.", required=True)
        key = billing.reference_key(reference)
        with store.connect() as db:
            billing.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = billing.bill_for(db, bill_id)
            if bill["mode"] != "draft" or not bill["subscription_id"]:
                raise HTTPException(409, "Cette action est réservée aux factures récurrentes hors simulation.")
            billing.draft_editable(bill, revision)
            if bill["tax_amount"] is None:
                raise HTTPException(409, "Validez d’abord le montant de taxe du brouillon, y compris s’il est nul.")
            if issued_on > min(date.today().isoformat(), bill["due_on"]):
                raise HTTPException(400, "La date d’émission doit précéder ou égaler aujourd’hui et l’échéance.")
            require_open_dates(db, "real", (issued_on,))
            if db.execute("SELECT 1 FROM billing_issued_invoices WHERE reference_key = ?", (key,)).fetchone():
                raise HTTPException(409, "Un dossier suit déjà ce numéro de facture.")
            db.execute("""
                INSERT INTO billing_issued_invoices(bill_id, reference, reference_key, issued_on) VALUES (?, ?, ?, ?)
            """, (bill_id, reference, key, issued_on))
            billing.bump_revision(db, bill_id)
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.post("/reglements-constates")
    def record_payment(bill_id: int, token: str = Form(), revision: int = Form(ge=1), amount: str = Form(),
                        channel: str = Form(), reference: str = Form(), received_on: str = Form(), evidence: str = Form()):
        require_csrf(token)
        amount = billing.money(amount, positive=True)
        received_on = checked_date(received_on)
        reference = checked_text(reference, 150, "Indiquez la référence de transaction.", required=True)
        evidence = checked_text(evidence, 800, "Indiquez le justificatif de réception des fonds.", required=True)
        key = billing.reference_key(reference)
        if channel not in billing.PAYMENT_CHANNELS:
            raise HTTPException(400, "Indiquez le canal du règlement.")
        with store.connect() as db:
            billing.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = billing.bill_for(db, bill_id)
            require_issued_subscription(bill)
            check_revision(bill, revision)
            if not bill["issued_on"] <= received_on <= date.today().isoformat():
                raise HTTPException(400, "Le règlement doit dater de l’émission de la facture ou d’un jour suivant, jusqu’à aujourd’hui.")
            require_open_dates(db, "real", (received_on,))
            if amount > bill["balance"]:
                raise HTTPException(409, "Le montant dépasse le solde de la facture.")
            if db.execute("SELECT 1 FROM billing_payments WHERE channel = ? AND reference_key = ? AND reversed_at IS NULL",
                          (channel, key)).fetchone():
                raise HTTPException(409, "Cette transaction figure déjà dans le journal des règlements.")
            db.execute("""
                INSERT INTO billing_payments(bill_id, channel, reference, reference_key, amount, received_on, evidence)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (bill_id, channel, reference, key, amount, received_on, evidence))
            billing.bump_revision(db, bill_id)
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.post("/reglements-constates/{payment_id}/annuler")
    def reverse_payment(bill_id: int, payment_id: int, token: str = Form(),
                        revision: int = Form(ge=1), reason: str = Form()):
        require_csrf(token)
        reason = checked_text(reason, 600, "Indiquez le motif de la correction.", required=True)
        with store.connect() as db:
            billing.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = billing.bill_for(db, bill_id)
            require_issued_subscription(bill)
            check_revision(bill, revision)
            require_open_dates(db, "real", (date.today().isoformat(),))
            changed = db.execute("""
                UPDATE billing_payments SET reversed_at = CURRENT_TIMESTAMP, reversal_reason = ?
                WHERE bill_id = ? AND id = ? AND reversed_at IS NULL
            """, (reason, bill_id, payment_id))
            if changed.rowcount != 1:
                raise HTTPException(409, "Aucun règlement actif ne correspond à cette saisie.")
            billing.bump_revision(db, bill_id)
        return RedirectResponse(f"/facturation/{bill_id}", status_code=303)

    @router.get("/documents/{kind}")
    def preview(request: Request, bill_id: int, kind: Document, reglement: int = 0):
        with store.connect() as db:
            billing.ensure_schema(db)
            bill = billing.bill_for(db, bill_id)
            subject, body = document_for(db, bill, kind, reglement)
        title, action = DOCUMENTS[kind]
        return render(request, "billing_document.html", {
            "bill": bill, "title": title, "action": action, "kind": kind,
            "subject": subject, "body": body, "payment_id": reglement,
        })

    @router.post("/documents/{kind}/export")
    def export(request: Request, bill_id: int, kind: Document, reglement: int = 0, *, token: str = Form(),
               version_id: int = Form(ge=1), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        with store.connect() as db:
            billing.ensure_schema(db)
            bill = billing.bill_for(db, bill_id)
            require_issued_subscription(bill)
            check_revision(bill, version_id)
            document_for(db, bill, kind, reglement)
        title, action = DOCUMENTS[kind]
        owner_visa.require_visa(store, request, action, bill_id, reglement or bill_id, version_id,
                                visa_ticket, visa_assertion)
        with store.connect() as db:
            bill = billing.bill_for(db, bill_id)
            check_revision(bill, version_id)
            subject, body = document_for(db, bill, kind, reglement)
        heading = f"Objet : {subject}" if subject else title
        filename = f"{kind}-{bill_id}" + (f"-{reglement}" if reglement else "")
        return PlainTextResponse(f"{heading}\n\n{body}\n", headers={
            "Content-Disposition": f'attachment; filename="{filename}.txt"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
