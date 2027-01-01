"""Grand livre et balance à partir des mêmes écritures que le journal."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from . import billing, owner_visa
from .accounting_journal import ACCOUNTS, journal_entries
from .billing_followup import xof
from .billing_reports import Mode, Scope, csv_data, read_report, report_scope, snapshot_for


BASE = "/facturation/livres"
View = Literal["grand-livre", "balance"]
PAGE_SIZE = 40
BALANCE_FIELDS = ("opening_debit", "opening_credit", "debit", "credit", "closing_debit", "closing_credit")
BALANCE_COLUMNS = ("ouverture_debit", "ouverture_credit", "mouvements_debit", "mouvements_credit",
                   "cloture_debit", "cloture_credit")


def books(db, scope):
    entries = journal_entries(read_report(db, Scope(scope.mode, scope.product, date.min, scope.end)))
    start = scope.start.isoformat()
    accounts = {}
    period = []
    for entry in entries:
        before = entry["day"] < start
        if not before:
            period.append(entry)
        for name, debit, credit in entry["lines"]:
            account = accounts.setdefault(name, {"name": name, "opening": 0, "debit": 0, "credit": 0, "rows": []})
            if before:
                account["opening"] += debit - credit
            else:
                account["debit"] += debit
                account["credit"] += credit
                account["rows"].append({
                    "entry": entry, "debit": debit, "credit": credit,
                    "running": account["opening"] + account["debit"] - account["credit"],
                })
    ordered = []
    for key, name in ACCOUNTS.items():
        if name not in accounts:
            continue
        account = accounts[name]
        opening = account["opening"]
        closing = opening + account["debit"] - account["credit"]
        account.update(key=key, opening_debit=max(0, opening), opening_credit=max(0, -opening),
                       closing_debit=max(0, closing), closing_credit=max(0, -closing))
        ordered.append(account)
    return ordered, period


def totals(accounts):
    return {field: sum(item[field] for item in accounts) for field in BALANCE_FIELDS}


def balance_csv(scope, accounts):
    return csv_data(("environnement", "date_debut", "date_fin", "compte", *BALANCE_COLUMNS, "devise"),
                    ((scope.environment, scope.start, scope.end, item["name"],
                      *(item[field] for field in BALANCE_FIELDS), "XOF") for item in accounts))


def ledger_csv(scope, accounts):
    def rows():
        for account in accounts:
            prefix = (scope.environment, account["name"])
            yield (*prefix, scope.start, "", "Solde d’ouverture", "", "", "", account["opening"], "XOF")
            for row in account["rows"]:
                entry = row["entry"]
                yield (*prefix, entry["day"], entry["piece"], entry["label"], entry["source"]["reference"],
                       row["debit"], row["credit"], row["running"], "XOF")
            closing = account["closing_debit"] - account["closing_credit"]
            yield (*prefix, scope.end, "", "Solde de fin", "", "", "", closing, "XOF")
    return csv_data(("environnement", "compte", "date", "piece", "libelle", "numero_facture",
                     "debit", "credit", "solde_debiteur_signe", "devise"), rows())


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    def load(scope, vue, compte):
        if compte and (vue != "grand-livre" or compte not in ACCOUNTS):
            raise HTTPException(400, "Choisissez un compte dans le grand livre.")
        with store.connect() as db:
            billing.ensure_schema(db)
            accounts, _ = books(db, scope)
        displayed = [item for item in accounts if not compte or item["key"] == compte]
        content = ledger_csv(scope, displayed) if vue == "grand-livre" else balance_csv(scope, displayed)
        digest = snapshot_for(scope, f"{vue}:{compte}\0".encode("ascii") + content)
        return displayed, content, digest

    @router.get("")
    def page(request: Request, vue: View = "grand-livre", mode: Mode = "real", product: int = 0,
             start: date | None = None, end: date | None = None, compte: str = "", page: int = 1):
        if not 1 <= page <= 10**9:
            raise HTTPException(400, "Choisissez une page valide.")
        scope = report_scope(mode, product, start, end)
        accounts, _, digest = load(scope, vue, compte)
        rows = [(item, row) for item in accounts for row in item["rows"]] if vue == "grand-livre" else []
        offset = (page - 1) * PAGE_SIZE
        return render(request, "accounting_books.html", {
            "base": BASE, "scope": scope, "vue": vue, "compte": compte, "choices": ACCOUNTS, "xof": xof,
            "accounts": accounts, "totals": totals(accounts), "rows": rows[offset:offset + PAGE_SIZE],
            "products": store.catalogue(), "today": date.today(), "page": page, "more": len(rows) > offset + PAGE_SIZE,
            "snapshot": digest, "visa_action": owner_visa.BOOKS_EXPORT,
        })

    @router.post("/export")
    def export(request: Request, token: str = Form(), vue: View = Form(), mode: Mode = Form(), product: int = Form(),
               start: date = Form(), end: date = Form(), compte: str = Form(""), snapshot: str = Form(max_length=64),
               visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        scope = Scope(mode, product, start, end)
        _, content, current = load(scope, vue, compte)
        if current != snapshot:
            raise HTTPException(409, "Les comptes ont changé. Rechargez la sélection avant de viser l’export.")
        owner_visa.require_visa(store, request, owner_visa.BOOKS_EXPORT, 0, 0, 0, visa_ticket, visa_assertion,
                                snapshot=current)
        filename = scope.filename.removesuffix(".zip") + f"-{vue}.csv"
        return Response(content, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
