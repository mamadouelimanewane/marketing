"""Journal des ventes et de trésorerie établi à partir des dossiers de facturation."""
from datetime import date

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from . import billing, owner_visa, supplier_store as suppliers
from .billing_followup import xof
from .billing_reports import Mode, Scope, csv_data, read_report, report_scope, snapshot_for


BASE = "/facturation/journal"
ACCOUNTS = {
    "clients": "Créances clients", "services": "Produits des abonnements", "taxes": "Taxes facturées",
    "bank": "Banque", "mobile": "Paiements mobiles", "other": "Règlements à classer",
    "cash": "Caisse", "suppliers": "Dettes fournisseurs", "tax_recoverable": "Taxes sur achats à récupérer",
    **{f"expense_{key}": name for key, name in suppliers.CATEGORIES.items()},
}
COLUMNS = ("environnement", "date_ecriture", "journal", "piece", "id_facture", "numero_facture", "client",
           "produit", "compte", "libelle", "debit", "credit", "devise", "origine")


def journal_entries(report):
    entries = []
    for invoice in report["invoices"]:
        lines = [
            ("clients", invoice["total"], 0),
            ("services", 0, invoice["subtotal"]),
            ("taxes", 0, invoice["tax_amount"]),
        ]
        if invoice["total"]:
            entries.append(entry(invoice, invoice["issued_on"], "Ventes", f"FAC-{invoice['id']}",
                                 "Facture d’abonnement", lines))
    for movement in report["movements"]:
        channel = movement["channel"]
        account = "mobile" if channel == "wave" else channel
        amount = movement["amount"]
        if movement["reversed_entry"]:
            piece = f"COR-{movement['payment_id']}"
            label = f"Correction · {movement['transaction_ref']}"
            lines = [("clients", amount, 0), (account, 0, amount)]
        else:
            piece = f"REG-{movement['payment_id']}"
            label = f"Règlement · {movement['transaction_ref']}"
            lines = [(account, amount, 0), ("clients", 0, amount)]
        entries.append(entry(movement, movement["movement_on"], "Trésorerie", piece, label, lines))
    return entries


def entry(source, day, journal, piece, label, lines, *, supplier=False):
    order = {"FAC": 0, "ACH": 0, "REG": 1, "RFO": 1, "COR": 2, "CFO": 2, "AFO": 3}[piece[:3]]
    base = suppliers.BASE if supplier else "/facturation"
    return {"source": source, "day": day, "journal": journal, "piece": piece, "label": label, "order": order,
            "href": f"{base}/{source['id']}", "origin": "fournisseur" if supplier else "client",
            "lines": [(ACCOUNTS[account], debit, credit) for account, debit, credit in lines if debit or credit]}


def supplier_entries(db, scope):
    if scope.wave:
        return []
    suppliers.ensure_schema(db)
    entries = []
    start, end = scope.start.isoformat(), scope.end.isoformat()
    bills = db.execute("""
        SELECT s.*, s.supplier AS organization, p.name AS product_name, 'XOF' AS currency
        FROM supplier_bills s JOIN products p ON p.id = s.product_id
        WHERE s.mode = ? AND (? = 0 OR s.product_id = ?) AND s.posted_at IS NOT NULL
        AND (s.invoice_on BETWEEN ? AND ? OR s.reversed_on BETWEEN ? AND ?)
    """, (scope.mode, scope.product, scope.product, start, end, start, end)).fetchall()
    for bill in bills:
        deductible = bill["tax"] if bill["tax_handling"] == "recoverable" else 0
        amount = bill["subtotal"] + bill["tax"]
        lines = [(f"expense_{bill['category']}", amount - deductible, 0), ("tax_recoverable", deductible, 0),
                 ("suppliers", 0, amount)]
        if start <= bill["invoice_on"] <= end:
            entries.append(entry(bill, bill["invoice_on"], "Achats", f"ACH-{bill['id']}", bill["label"], lines, supplier=True))
        if bill["reversed_on"] and start <= bill["reversed_on"] <= end:
            entries.append(entry(bill, bill["reversed_on"], "Achats", f"AFO-{bill['id']}", f"Annulation · {bill['label']}",
                                 [(account, credit, debit) for account, debit, credit in lines], supplier=True))
    payments = db.execute("""
        SELECT s.id, s.reference, s.supplier AS organization, product.name AS product_name, 'XOF' AS currency,
               p.id AS payment_id, p.channel, p.reference AS transaction_ref, p.amount,
               p.paid_on AS received_on, p.reversed_on
        FROM supplier_payments p JOIN supplier_bills s ON s.id = p.bill_id
        JOIN products product ON product.id = s.product_id
        WHERE s.mode = ? AND (? = 0 OR s.product_id = ?) AND p.posted_at IS NOT NULL
        AND (p.paid_on BETWEEN ? AND ? OR p.reversed_on BETWEEN ? AND ?)
    """, (scope.mode, scope.product, scope.product, start, end, start, end)).fetchall()
    for row in payments:
        amount, channel = row["amount"], row["channel"]
        label = row["transaction_ref"]
        if start <= row["received_on"] <= end:
            movement = {**dict(row), "amount_signed": -amount, "reversed_entry": False, "movement_on": row["received_on"]}
            entries.append(entry(movement, movement["movement_on"], "Trésorerie", f"RFO-{row['payment_id']}",
                                 f"Règlement fournisseur · {label}", [("suppliers", amount, 0), (channel, 0, amount)],
                                 supplier=True))
        if row["reversed_on"] and start <= row["reversed_on"] <= end:
            movement = {**dict(row), "amount_signed": amount, "reversed_entry": True, "movement_on": row["reversed_on"]}
            entries.append(entry(movement, movement["movement_on"], "Trésorerie", f"CFO-{row['payment_id']}",
                                 f"Correction fournisseur · {label}", [(channel, amount, 0), ("suppliers", 0, amount)],
                                 supplier=True))
    return entries


def entries_for(db, scope):
    entries = journal_entries(read_report(db, scope)) + supplier_entries(db, scope)
    return sorted(entries, key=lambda item: (item["day"], item["order"], item["piece"]))


def journal_csv(scope, entries):
    return csv_data(COLUMNS, (
        (scope.environment, item["day"], item["journal"], item["piece"], item["source"]["id"],
         item["source"]["reference"], item["source"]["organization"], item["source"]["product_name"],
         account, item["label"], debit, credit, item["source"]["currency"], item["origin"])
        for item in entries for account, debit, credit in item["lines"]
    ))


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    def load(scope):
        with store.connect() as db:
            billing.ensure_schema(db)
            entries = entries_for(db, scope)
        content = journal_csv(scope, entries)
        return entries, content, snapshot_for(scope, b"journal\0" + content)

    @router.get("")
    def page(request: Request, mode: Mode = "real", product: int = 0,
             start: date | None = None, end: date | None = None, page: int = 1):
        if page < 1:
            raise HTTPException(400, "Choisissez une page valide.")
        scope = report_scope(mode, product, start, end)
        entries, _, snapshot = load(scope)
        offset = (page - 1) * 20
        return render(request, "accounting_journal.html", {
            "base": BASE, "scope": scope, "today": date.today(), "products": store.catalogue(), "xof": xof,
            "snapshot": snapshot, "visa_action": owner_visa.JOURNAL_EXPORT,
            "entries": entries[offset:offset + 20], "total": len(entries), "page": page,
            "more": len(entries) > offset + 20,
            "debit": sum(debit for item in entries for _, debit, _ in item["lines"]),
            "credit": sum(credit for item in entries for _, _, credit in item["lines"]),
        })

    @router.post("/export")
    def export(request: Request, token: str = Form(), mode: Mode = Form(), product: int = Form(),
               start: date = Form(), end: date = Form(), snapshot: str = Form(max_length=64),
               visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        scope = Scope(mode, product, start, end)
        _, content, current = load(scope)
        if current != snapshot:
            raise HTTPException(409, "Le journal a changé. Rechargez-le avant de viser l’export.")
        owner_visa.require_visa(store, request, owner_visa.JOURNAL_EXPORT, 0, 0, 0, visa_ticket, visa_assertion,
                                snapshot=current)
        filename = scope.filename.removesuffix(".zip") + "-journal.csv"
        return Response(content, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
