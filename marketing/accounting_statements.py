"""États de gestion établis depuis la balance figée d’un mois visé."""
import csv
from dataclasses import dataclass
import hashlib
from io import BytesIO, StringIO
import json
import re
from typing import Literal
from zipfile import BadZipFile, ZipFile

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from . import accounting_periods, owner_visa, supplier_store as suppliers
from .accounting_books import BALANCE_COLUMNS
from .accounting_journal import ACCOUNTS
from .bank_reconciliation import BankMode
from .billing_followup import xof
from .billing_reports import csv_data, zip_files


BASE = "/facturation/etats"
View = Literal["bilan", "resultat", "tresorerie"]
VIEWS = {"bilan": "Bilan", "resultat": "Compte de résultat", "tresorerie": "Tableau de trésorerie"}
ENVIRONMENTS = {"real": "REEL", "bank": "SIMULATION_BANQUE"}
BALANCE_FIELDS = ("environnement", "date_debut", "date_fin", "compte", *BALANCE_COLUMNS, "devise")
CASH_ACCOUNTS = ("bank", "mobile", "cash")
EXPENSE_ACCOUNTS = tuple(f"expense_{key}" for key in suppliers.CATEGORIES)
BALANCE_POSITIONS = {
    "clients": ("Créances clients", "Soldes créditeurs des clients"),
    "taxes": ("Taxes à récupérer", "Taxes facturées à reverser"),
    "bank": ("Banque", "Découverts bancaires"),
    "mobile": ("Paiements mobiles", "Soldes créditeurs des comptes mobiles"),
    "other": ("Règlements à classer", "Dettes sur règlements à classer"),
    "cash": ("Caisse", "Caisse créditrice à vérifier"),
    "suppliers": ("Soldes débiteurs des fournisseurs", "Dettes fournisseurs"),
    "tax_recoverable": ("Taxes sur achats à récupérer", "Solde créditeur des taxes sur achats"),
}


@dataclass(frozen=True)
class Balance:
    opening: int = 0
    debit: int = 0
    credit: int = 0
    closing: int = 0


def recorded_balance(content, mode, month):
    """Accept the balance CSV saved by current and older monthly closures."""
    start, end = accounting_periods.month_bounds(month)
    keys = {ACCOUNTS[key]: key for key in ("services", *BALANCE_POSITIONS, *EXPENSE_ACCOUNTS)}
    balances = {}
    try:
        with ZipFile(BytesIO(content)) as archive:
            if archive.getinfo("balance.csv").file_size > 64 * 1024:
                raise ValueError
            text = archive.read("balance.csv").decode("utf-8-sig")
        records = csv.DictReader(StringIO(text, newline=""), delimiter=";", strict=True)
        if tuple(records.fieldnames or ()) != BALANCE_FIELDS:
            raise ValueError
        for row in records:
            if (None in row or tuple(row[column] for column in ("environnement", "date_debut", "date_fin", "devise"))
                    != (ENVIRONMENTS[mode], start.isoformat(), end.isoformat(), "XOF")):
                raise ValueError
            key = keys[row["compte"]]
            if key in balances:
                raise ValueError
            fields = [row[column] for column in BALANCE_COLUMNS]
            if any(value is None or not re.fullmatch(r"[0-9]{1,24}", value) for value in fields):
                raise ValueError
            opening_debit, opening_credit, debit, credit, closing_debit, closing_credit = map(int, fields)
            opening, closing = opening_debit - opening_credit, closing_debit - closing_credit
            if (opening_debit and opening_credit or closing_debit and closing_credit
                    or opening + debit - credit != closing):
                raise ValueError
            balances[key] = Balance(opening, debit, credit, closing)
        if (sum(item.opening for item in balances.values()) or sum(item.closing for item in balances.values())
                or sum(item.debit - item.credit for item in balances.values())):
            raise ValueError
    except (BadZipFile, csv.Error, KeyError, ValueError) as error:
        raise HTTPException(409, "La balance archivée est illisible, incohérente ou contient un compte non pris en charge.") from error
    return balances


def financial_statements(balances):
    accounts = {key: balances.get(key, Balance()) for key in ("services", *BALANCE_POSITIONS, *EXPENSE_ACCOUNTS)}
    services = accounts["services"]
    revenue = services.credit - services.debit
    charges = [(ACCOUNTS[key], accounts[key].debit - accounts[key].credit) for key in EXPENSE_ACCOUNTS]
    total_charges = sum(amount for _, amount in charges)
    result = revenue - total_charges
    balancesheet = []
    assets = 0
    liabilities = 0
    for key, (asset, debt) in BALANCE_POSITIONS.items():
        closing = accounts[key].closing
        if closing > 0:
            balancesheet.append(("Actif", asset, closing))
            assets += closing
        elif closing < 0:
            balancesheet.append(("Dettes", debt, -closing))
            liabilities -= closing
    previous_result = -services.opening - sum(accounts[key].opening for key in EXPENSE_ACCOUNTS)
    balancesheet.extend([
        ("Résultats cumulés", "Résultat cumulé avant la période", previous_result),
        ("Résultats cumulés", "Résultat de la période", result),
        ("Totaux", "Total actif", assets),
        ("Totaux", "Total passif et résultat", liabilities + previous_result + result),
    ])
    income = [
        ("Produits", "Abonnements comptabilisés hors taxes", revenue),
        *(("Charges", name, amount) for name, amount in charges if amount),
        ("Charges", "Total des charges comptabilisées", total_charges),
        ("Total", "Résultat de la période dans Torodo", result),
    ]
    cash = [accounts[key] for key in CASH_ACCOUNTS]
    opening = sum(item.opening for item in cash)
    incoming = sum(item.debit for item in cash)
    outgoing = sum(item.credit for item in cash)
    ending = sum(item.closing for item in cash)
    treasury = [
        ("Soldes", "Trésorerie comptabilisée à l’ouverture", opening),
        ("Mouvements", "Entrées comptabilisées en banque, sur les comptes mobiles et en caisse", incoming),
        ("Mouvements", "Sorties et corrections dans les comptes de trésorerie", -outgoing),
        ("Totaux", "Variation nette de trésorerie", incoming - outgoing),
        ("Totaux", "Trésorerie comptabilisée à la clôture", ending),
    ]
    return {"bilan": balancesheet, "resultat": income, "tresorerie": treasury,
            "revenue": revenue, "result": result, "assets": assets, "cash": ending}


def select_closures(db, mode):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'accounting_closures'").fetchone():
        return []
    return db.execute("""
        SELECT month FROM accounting_closures WHERE mode = ? AND reopened_at IS NULL ORDER BY month DESC
    """, (mode,)).fetchall()


def build_export(closure, mode, statements, bank_gap):
    files = {}
    for view, filename in (("bilan", "bilan.csv"), ("resultat", "compte-de-resultat.csv"),
                           ("tresorerie", "tableau-de-tresorerie.csv")):
        files[filename] = csv_data(("environnement", "mois", "id_cloture", "rubrique", "poste", "montant_xof"),
                                   ((ENVIRONMENTS[mode], closure["month"], closure["id"], *line) for line in statements[view]))
    files["source.csv"] = csv_data(("environnement", "mois", "id_cloture", "cloture_le",
                                  "ecart_releves_journal_xof", "perimetre"), ((
        ENVIRONMENTS[mode], closure["month"], closure["id"], closure["closed_at"], bank_gap,
        "Écritures de ventes, achats et trésorerie de la clôture Torodo",
    ),))
    contents = zip_files(files)
    digest = hashlib.sha256(closure["digest"].encode("ascii") + b"\0" + contents).hexdigest()
    return contents, digest


def load(store, mode, month):
    with store.connect() as db:
        months = [row["month"] for row in select_closures(db, mode)]
        month = month or (months[0] if months else accounting_periods.last_complete_month())
        start, end = accounting_periods.month_bounds(month)
        closure = db.execute("""
            SELECT id, month, digest, archive, review, closed_at FROM accounting_closures
            WHERE mode = ? AND month = ? AND reopened_at IS NULL
        """, (mode, month)).fetchone() if month in months else None
    selected = {"month": month, "months": months, "start": start, "end": end, "closure": closure}
    if not closure:
        return selected
    statements = financial_statements(recorded_balance(closure["archive"], mode, month))
    bank_gap = json.loads(closure["review"])["bank"]["delta"]
    contents, snapshot = build_export(closure, mode, statements, bank_gap)
    metadata = {field: closure[field] for field in ("id", "month", "digest", "closed_at")}
    return {**selected, "closure": metadata, "statements": statements, "bank_gap": bank_gap,
            "contents": contents, "snapshot": snapshot}


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    @router.get("")
    def page(request: Request, mode: BankMode = "real", month: str = "", vue: View = "bilan"):
        selected = load(store, mode, month)
        selected.pop("contents", None)
        return render(request, "accounting_statements.html", {
            **selected, "base": BASE, "mode": mode, "vue": vue, "views": VIEWS,
            "visa_action": owner_visa.STATEMENTS_EXPORT, "xof": xof,
        })

    @router.post("/export")
    def export(request: Request, token: str = Form(), mode: BankMode = Form(), month: str = Form(),
               snapshot: str = Form(max_length=64), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        accounting_periods.month_bounds(month)
        selected = load(store, mode, month)
        closure = selected["closure"]
        if closure is None or selected["snapshot"] != snapshot:
            raise HTTPException(409, "La clôture a changé ou n’est plus active. Rechargez les états avant de viser l’export.")
        owner_visa.require_visa(store, request, owner_visa.STATEMENTS_EXPORT, 0, 0, 0, visa_ticket, visa_assertion,
                                snapshot=snapshot)
        with store.connect() as db:
            still_active = db.execute("""
                SELECT 1 FROM accounting_closures WHERE id = ? AND digest = ? AND reopened_at IS NULL
            """, (closure["id"], closure["digest"])).fetchone()
        if not still_active:
            raise HTTPException(409, "Le mois a été rouvert pendant la confirmation.")
        prefix = "torodo-simulation" if mode == "bank" else "torodo"
        return Response(selected["contents"], media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{prefix}-etats-{month}.zip"', "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
