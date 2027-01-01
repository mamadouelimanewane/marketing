"""Tableau des encaissements et export des écritures de facturation."""
import csv
from dataclasses import dataclass
from datetime import date
import hashlib
from io import BytesIO, StringIO
from itertools import groupby
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from . import billing, owner_visa
from .billing_followup import xof


BASE = "/facturation/encaissements"
Mode = Literal["real", "wave", "bank"]
INVOICE_KEYS = ("environnement", "id_facture", "numero_facture", "client", "produit", "devise")
BALANCE_COLUMNS = ("total_ttc", "regle_a_date", "reste_du_a_date")


@dataclass(frozen=True)
class Scope:
    mode: Mode
    product: int
    start: date
    end: date

    def __post_init__(self):
        if not 0 <= self.product < 2**63 or self.start > self.end or self.end > date.today():
            raise HTTPException(400, "Choisissez un produit et une période valide jusqu’à aujourd’hui.")

    @property
    def wave(self):
        return self.mode == "wave"

    @property
    def simulated(self):
        return self.mode != "real"

    @property
    def environment(self):
        return {"real": "REEL", "wave": "SIMULATION_WAVE", "bank": "SIMULATION_BANQUE"}[self.mode]

    @property
    def filename(self):
        prefix = {"real": "torodo-comptabilite", "wave": "torodo-simulation-wave",
                  "bank": "torodo-simulation-banque"}[self.mode]
        product = f"produit-{self.product}" if self.product else "tous-produits"
        return f"{prefix}-{product}-{self.start}-{self.end}.zip"


def rows_for(db, scope):
    if scope.product and not db.execute("SELECT 1 FROM products WHERE id = ?", (scope.product,)).fetchone():
        raise HTTPException(404, "Produit introuvable.")
    if scope.simulated:
        invoice = "'SIMULATION-' || b.id AS reference, b.planned_on AS issued_on"
        ledger = "billing_simulated_receipts"
        join = ""
        keys = (billing.WAVE_SAMPLE_KEY, billing.WAVE_OVERDUE_KEY) if scope.wave else (billing.BANK_SAMPLE_KEY,)
        marks = ", ".join("?" for _ in keys)
        condition = f"""b.mode = 'simulation' AND b.simulated_on IS NOT NULL
            AND b.source_key IN ({marks}) AND b.planned_on <= ?"""
        parameters = (*keys, scope.end.isoformat())
    else:
        invoice = "i.reference, i.issued_on"
        ledger = "billing_payments"
        join = "JOIN billing_issued_invoices i ON i.bill_id = b.id"
        condition = "b.mode = 'draft' AND b.subscription_id IS NOT NULL AND i.issued_on <= ?"
        parameters = (scope.end.isoformat(),)
    return db.execute(f"""
        SELECT b.id, b.organization, b.product_name, b.currency, b.period_on, b.due_on,
               b.subtotal, b.tax_amount, {invoice}, p.id AS payment_id,
               p.reference AS transaction_ref, p.channel, p.amount, p.received_on, p.evidence,
               SUBSTR(p.reversed_at, 1, 10) AS reversed_on, p.reversal_reason
        FROM billing_drafts b {join}
        LEFT JOIN {ledger} p ON p.bill_id = b.id AND p.received_on <= ?
        WHERE (? = 0 OR b.product_id = ?) AND {condition}
        ORDER BY b.id, p.id
    """, (scope.end.isoformat(), scope.product, scope.product, *parameters)).fetchall()


def read_report(db, scope):
    start, end = scope.start.isoformat(), scope.end.isoformat()
    invoices, movements, overdue, channels = [], [], [], {}
    open_total = 0
    for _, group in groupby(rows_for(db, scope), key=lambda row: row["id"]):
        records = list(group)
        bill = dict(records[0])
        bill["total"] = bill["subtotal"] + bill["tax_amount"]
        bill["paid"] = 0
        for row in records:
            if row["payment_id"] is None:
                continue
            reversed_on = row["reversed_on"]
            if not reversed_on or reversed_on > end:
                bill["paid"] += row["amount"]
            channel = "Wave fictif" if scope.wave else billing.PAYMENT_CHANNELS[row["channel"]]
            if start <= row["received_on"]:
                movements.append(movement(row, channel, reversed_entry=False))
            if reversed_on and start <= reversed_on <= end:
                movements.append(movement(row, channel, reversed_entry=True))
        bill["balance"] = bill["total"] - bill["paid"]
        open_total += bill["balance"]
        if start <= bill["issued_on"]:
            invoices.append(bill)
        if bill["balance"] > 0 and bill["due_on"] < end:
            bill["days_late"] = (scope.end - date.fromisoformat(bill["due_on"])).days
            overdue.append(bill)
    invoices.sort(key=lambda bill: (bill["issued_on"], bill["id"]))
    movements.sort(key=lambda item: (item["movement_on"], item["payment_id"], item["reversed_entry"]))
    overdue.sort(key=lambda bill: (bill["due_on"], bill["id"]))
    for item in movements:
        channels[item["channel_name"]] = channels.get(item["channel_name"], 0) + item["amount_signed"]
    return {
        "invoices": invoices, "movements": movements, "overdue": overdue, "channels": sorted(channels.items()),
        "billed": sum(bill["total"] for bill in invoices), "open_total": open_total,
        "collected": sum(item["amount_signed"] for item in movements),
        "overdue_total": sum(bill["balance"] for bill in overdue),
    }


def movement(row, channel, *, reversed_entry):
    return {**dict(row), "channel_name": channel, "reversed_entry": reversed_entry,
            "movement_on": row["reversed_on"] if reversed_entry else row["received_on"],
            "amount_signed": -row["amount"] if reversed_entry else row["amount"]}


def csv_data(columns, rows):
    stream = StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(escaped_cell(value) for value in row)
    return stream.getvalue().encode("utf-8-sig")


def escaped_cell(value):
    if isinstance(value, str):
        trimmed = value.lstrip().lstrip("\ufeff").lstrip()
        if value.startswith(("\t", "\r", "\n")) or trimmed.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
            return "'" + value
    return value


def archive(scope, report):
    def common(row):
        return (scope.environment, row["id"], row["reference"], row["organization"], row["product_name"], row["currency"])

    def balance(row):
        return row["total"], row["paid"], row["balance"]

    files = {
        "factures.csv": csv_data(
            (*INVOICE_KEYS, "date_emission", "periode_abonnement", "echeance", "montant_ht", "taxe",
             *BALANCE_COLUMNS, "arrete_au"),
            ((*common(row), row["issued_on"], row["period_on"], row["due_on"], row["subtotal"], row["tax_amount"],
              *balance(row), scope.end) for row in report["invoices"]),
        ),
        "reglements.csv": csv_data(
            (*INVOICE_KEYS, "id_reglement", "date_mouvement", "date_reglement", "type_mouvement", "canal", "reference_transaction",
             "montant_signe", "justificatif", "motif_correction"),
            ((*common(row), row["payment_id"], row["movement_on"], row["received_on"],
              "Correction" if row["reversed_entry"] else "Encaissement", row["channel_name"], row["transaction_ref"],
              row["amount_signed"], row["evidence"], row["reversal_reason"] if row["reversed_entry"] else "")
             for row in report["movements"]),
        ),
        "impayes.csv": csv_data(
            (*INVOICE_KEYS, "date_emission", "echeance", "jours_de_retard", *BALANCE_COLUMNS, "arrete_au"),
            ((*common(row), row["issued_on"], row["due_on"], row["days_late"], *balance(row), scope.end)
             for row in report["overdue"]),
        ),
    }
    return zip_files(files)


def zip_files(files):
    output = BytesIO()
    with ZipFile(output, mode="w") as bundle:
        for name, content in files.items():
            bundle.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)
    return output.getvalue()


def snapshot_for(scope, contents):
    # Include the filter scope even when two selections produce identical or empty CSV files.
    return hashlib.sha256(scope.filename.encode("ascii") + b"\0" + contents).hexdigest()


def report_scope(mode, product, start, end):
    end = end or date.today()
    return Scope(mode, product, start or date.fromordinal(max(1, end.toordinal() - 29)), end)


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    def load(scope):
        with store.connect() as db:
            billing.ensure_schema(db)
            report = read_report(db, scope)
        contents = archive(scope, report)
        return report, contents, snapshot_for(scope, contents)

    @router.get("")
    def dashboard(request: Request, mode: Mode = "real", product: int = 0,
                  start: date | None = None, end: date | None = None):
        scope = report_scope(mode, product, start, end)
        report, _, snapshot = load(scope)
        return render(request, "billing_report.html", {
            "base": BASE, "scope": scope, "report": report, "snapshot": snapshot, "products": store.catalogue(),
            "xof": xof, "today": date.today(), "visa_action": owner_visa.BILLING_EXPORT,
        })

    @router.post("/export")
    def export(request: Request, token: str = Form(), mode: Mode = Form(), product: int = Form(),
               start: date = Form(), end: date = Form(), snapshot: str = Form(max_length=64),
               visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        scope = Scope(mode, product, start, end)
        _, contents, current = load(scope)
        if current != snapshot:
            raise HTTPException(409, "Le relevé ou sa sélection a changé. Rouvrez le tableau avant de viser l’export.")
        owner_visa.require_visa(store, request, owner_visa.BILLING_EXPORT, 0, 0, 0, visa_ticket, visa_assertion,
                                snapshot=current)
        return Response(contents, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{scope.filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
