"""Contrôle bancaire, visa et conservation des clôtures mensuelles."""
from datetime import date, timedelta
import json

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from . import accounting_periods as periods, bank_statements, owner_visa
from .accounting_books import balance_csv, books, ledger_csv, totals
from .accounting_journal import journal_csv
from .bank_reconciliation import BankMode
from .billing_followup import xof
from .billing_reports import Scope, csv_data, snapshot_for, zip_files
from .sales_cycle import checked_text


BASE = "/facturation/cloture"


def ensure_schema(db):
    bank_statements.ensure_schema(db)
    periods.ensure_schema(db)


def mode_url(mode, month):
    return f"{BASE}?mode={mode}&month={month}"


def newest_closure(db, mode):
    row = db.execute("""
        SELECT MAX(month) AS month FROM accounting_closures WHERE mode = ? AND reopened_at IS NULL
    """, (mode,)).fetchone()
    return row["month"]


def statement_lines(db, scope):
    return db.execute("""
        SELECT m.id, m.account_id, m.booked_on, m.amount, m.label, m.reference, m.external_id,
               COALESCE(p.id, s.id, q.id) AS payment_id, COALESCE(p.received_on, s.received_on, q.paid_on) AS received_on,
               CASE WHEN q.id IS NOT NULL THEN 'fournisseur' ELSE 'client' END AS origin,
               SUBSTR(COALESCE(p.reversed_at, s.reversed_at, q.reversed_on), 1, 10) AS reversed_on
        FROM bank_movements m JOIN bank_accounts a ON a.id = m.account_id
        LEFT JOIN bank_matches n ON n.movement_id = m.id AND n.revoked_at IS NULL
        LEFT JOIN billing_payments p ON p.id = n.payment_id
        LEFT JOIN billing_simulated_receipts s ON s.id = n.simulated_payment_id
        LEFT JOIN bank_supplier_matches u ON u.movement_id = m.id AND u.revoked_at IS NULL
        LEFT JOIN supplier_payments q ON q.id = u.payment_id
        WHERE a.mode = ? AND (m.booked_on BETWEEN ? AND ? OR COALESCE(p.received_on, s.received_on, q.paid_on) BETWEEN ? AND ?)
        ORDER BY m.booked_on, m.id
    """, (scope.mode, scope.start.isoformat(), scope.end.isoformat(),
          scope.start.isoformat(), scope.end.isoformat())).fetchall()


def bank_review(db, scope, month, journal):
    start, end = scope.start.isoformat(), scope.end.isoformat()
    statements = statement_lines(db, scope)
    by_account, links, gaps, trace = {}, {}, [], []
    for row in statements:
        booked_here = start <= row["booked_on"] <= end
        active = row["payment_id"] is not None and (not row["reversed_on"] or row["reversed_on"] > end)
        trace.append({"id": row["id"], "account": row["account_id"], "external_id": row["external_id"],
                      "day": row["booked_on"], "amount": row["amount"], "reference": row["reference"],
                      "payment": row["payment_id"] if active else None, "received_on": row["received_on"] if active else "",
                      "origin": row["origin"] if active else ""})
        if active:
            links[(row["origin"], row["payment_id"])] = row
        if not booked_here:
            continue
        by_account[row["account_id"]] = by_account.get(row["account_id"], 0) + row["amount"]
        if not active or not start <= row["received_on"] <= end:
            issue = "Mouvement sans règlement actif" if not active else "Écart de date entre relevé et journal"
            gaps.append({"label": row["label"], "ref": row["external_id"], "day": row["booked_on"], "issue": issue,
                         "amount": row["amount"], "href": f"/facturation/rapprochement/mouvements/{row['id']}"})
    ledger = 0
    bank_entries = [item for item in journal if item["journal"] == "Trésorerie" and item["source"]["channel"] == "bank"]
    for item in bank_entries:
        payment = item["source"]
        ledger += payment["amount_signed"]
        if payment["reversed_on"] and payment["reversed_on"] <= end:
            if not payment["reversed_entry"] or payment["received_on"] >= start:
                continue
        bank_line = links.get((item["origin"], payment["payment_id"]))
        if bank_line and start <= bank_line["booked_on"] <= end:
            continue
        if payment["reversed_entry"]:
            issue = "Correction au journal à vérifier"
        else:
            issue = "Règlement sans mouvement rapproché" if not bank_line else "Écart de date entre journal et relevé"
        gaps.append({"label": payment["organization"], "ref": payment["transaction_ref"], "day": payment["movement_on"],
                     "issue": issue, "amount": payment["amount_signed"], "href": item["href"]})
    controls = []
    prior_month = (scope.start - timedelta(days=1)).isoformat()[:7] if scope.start > date.min else ""
    for row in db.execute("""
        SELECT a.id, a.label, c.opening, c.closing, c.statement_ref, prior.closing AS prior_closing
        FROM bank_accounts a LEFT JOIN accounting_bank_balances c ON c.account_id = a.id AND c.month = ?
        LEFT JOIN accounting_closures last ON last.mode = a.mode AND last.month = ? AND last.reopened_at IS NULL
        LEFT JOIN accounting_bank_balances prior ON prior.account_id = a.id AND prior.month = last.month
        WHERE a.mode = ? AND (c.account_id IS NOT NULL OR EXISTS (
            SELECT 1 FROM bank_movements m WHERE m.account_id = a.id AND m.booked_on <= ?
        ))
        ORDER BY a.label, a.id
    """, (month, prior_month, scope.mode, end)).fetchall():
        account = dict(row)
        amount = by_account.get(row["id"], 0)
        delta = None if row["opening"] is None else row["opening"] + amount - row["closing"]
        opening_delta = None if row["opening"] is None or row["prior_closing"] is None else row["opening"] - row["prior_closing"]
        controls.append({**account, "movements": amount, "delta": delta, "opening_delta": opening_delta})
    imported = sum(by_account.values())
    return {"controls": controls, "gaps": gaps, "imported": imported, "ledger": ledger, "delta": imported - ledger,
            "statement_count": sum(start <= row["booked_on"] <= end for row in statements), "bank_entries": len(bank_entries),
            "trace": trace}


def closing_review(db, mode, month, start, end):
    scope = Scope(mode, 0, start, min(end, date.today()))
    accounts, journal = books(db, scope)
    summary = totals(accounts)
    bank = bank_review(db, scope, month, journal)
    note = db.execute("SELECT note FROM accounting_closure_notes WHERE mode = ? AND month = ?", (mode, month)).fetchone()
    reason = note["note"] if note else ""
    blockers = []
    if end >= date.today():
        blockers.append("Attendez la fin du mois avant de le clôturer.")
    if not accounts and not bank["controls"]:
        blockers.append("Aucune écriture ni aucun relevé à clôturer sur cette période.")
    if any(summary[f"{field}_debit"] != summary[f"{field}_credit"] for field in ("opening", "closing")) or summary["debit"] != summary["credit"]:
        blockers.append("La balance n’est pas équilibrée.")
    if bank["bank_entries"] and not bank["controls"]:
        blockers.append("Importez le relevé bancaire du mois avant de viser la clôture.")
    if any(item["delta"] is None for item in bank["controls"]):
        blockers.append("Renseignez les soldes du relevé pour chaque compte affiché.")
    if any(item["delta"] not in (None, 0) for item in bank["controls"]):
        blockers.append("Un solde bancaire déclaré ne correspond pas aux mouvements importés.")
    if any(item["opening_delta"] not in (None, 0) for item in bank["controls"]):
        blockers.append("Un solde bancaire d’ouverture diffère de la clôture du mois précédent.")
    if (bank["gaps"] or bank["delta"]) and not reason:
        blockers.append("Documentez les écarts entre le relevé et le journal.")
    latest = newest_closure(db, mode)
    if latest and latest >= month:
        blockers.append(f"La clôture de {latest} protège déjà cette période.")
    review = {"totals": summary, "bank": bank, "note": reason, "journal_count": len(journal), "blockers": blockers}
    file = closing_archive(scope, month, accounts, journal, review)
    last_record = db.execute("""
        SELECT COALESCE(MAX(id), 0) AS id FROM accounting_closures WHERE mode = ? AND month = ?
    """, (mode, month)).fetchone()["id"]
    return review, file, snapshot_for(scope, f"cloture:{last_record}\0".encode("ascii") + file)


def closing_archive(scope, month, accounts, journal, review):
    bank = review["bank"]
    return zip_files({
        "journal.csv": journal_csv(scope, journal),
        "grand-livre.csv": ledger_csv(scope, accounts),
        "balance.csv": balance_csv(scope, accounts),
        "releves-controles.csv": csv_data(("compte", "reference", "solde_ouverture", "mouvements_importes",
                                         "solde_cloture", "ecart_releve", "cloture_precedente", "ecart_ouverture"), (
            (item["label"], item["statement_ref"], item["opening"], item["movements"], item["closing"], item["delta"],
             item["prior_closing"], item["opening_delta"])
            for item in bank["controls"]
        )),
        "ecarts-bancaires.csv": csv_data(("date", "reference", "nature", "libelle", "montant_xof"), (
            (item["day"], item["ref"], item["issue"], item["label"], item["amount"]) for item in bank["gaps"]
        )),
        "rapprochements.csv": csv_data(("id_compte", "id_mouvement", "identifiant_releve", "date_banque", "montant_xof",
                                       "reference_bancaire", "id_reglement_actif", "date_reglement", "origine"), (
            (item["account"], item["id"], item["external_id"], item["day"], item["amount"], item["reference"],
             item["payment"], item["received_on"], item["origin"]) for item in bank["trace"]
        )),
        "revue.csv": csv_data(("environnement", "mois", "net_releves_xof", "net_journal_banque_xof", "ecart_xof", "note"),
                             ((scope.environment, month, bank["imported"], bank["ledger"], bank["delta"], review["note"]),)),
    })


def active_for(db, mode, month):
    return db.execute("""
        SELECT id, digest, review, closed_at FROM accounting_closures
        WHERE mode = ? AND month = ? AND reopened_at IS NULL
    """, (mode, month)).fetchone()


def signed_amount(value):
    try:
        return bank_statements.amount_cfa(value.strip())
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    @router.get("")
    def page(request: Request, mode: BankMode = "real", month: str = ""):
        month = month or periods.last_complete_month()
        start, end = periods.month_bounds(month)
        with store.connect() as db:
            ensure_schema(db)
            active = active_for(db, mode, month)
            if active:
                review, digest = json.loads(active["review"]), active["digest"]
            else:
                review, _, digest = closing_review(db, mode, month, start, end)
            history = db.execute("""
                SELECT id, closed_at, reopened_at, reopen_reason FROM accounting_closures
                WHERE mode = ? AND month = ? ORDER BY id DESC
            """, (mode, month)).fetchall()
            latest = newest_closure(db, mode)
        return render(request, "accounting_closing.html", {
            "base": BASE, "mode": mode, "month": month, "start": start, "end": end, "today": date.today(),
            "active": active, "review": review, "snapshot": digest, "history": history, "latest": latest, "xof": xof,
            "close_action": owner_visa.CLOSE_MONTH, "reopen_action": owner_visa.REOPEN_MONTH, "export_action": owner_visa.CLOSURE_EXPORT,
        })

    @router.post("/releve")
    def save_statement(token: str = Form(), mode: BankMode = Form(), month: str = Form(),
                       account: int = Form(ge=1, le=2**63 - 1), opening: str = Form(), closing: str = Form(),
                       statement_ref: str = Form()):
        require_csrf(token)
        periods.month_bounds(month)
        left, right = signed_amount(opening), signed_amount(closing)
        ref = checked_text(statement_ref, 200, "Indiquez la référence du relevé.", required=True)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            periods.require_open_dates(db, mode, (month,))
            if not db.execute("SELECT 1 FROM bank_accounts WHERE id = ? AND mode = ?", (account, mode)).fetchone():
                raise HTTPException(404, "Compte bancaire introuvable dans cet espace.")
            db.execute("""
                INSERT INTO accounting_bank_balances(account_id, month, opening, closing, statement_ref)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(account_id, month) DO UPDATE SET
                    opening = excluded.opening, closing = excluded.closing, statement_ref = excluded.statement_ref
            """, (account, month, left, right, ref))
        return RedirectResponse(mode_url(mode, month), status_code=303)

    @router.post("/note")
    def save_note(token: str = Form(), mode: BankMode = Form(), month: str = Form(), note: str = Form("")):
        require_csrf(token)
        periods.month_bounds(month)
        note = checked_text(note, 6000, "Limitez la note à 6 000 caractères.")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            periods.require_open_dates(db, mode, (month,))
            db.execute("""
                INSERT INTO accounting_closure_notes(mode, month, note) VALUES (?, ?, ?)
                ON CONFLICT(mode, month) DO UPDATE SET note = excluded.note
            """, (mode, month, note))
        return RedirectResponse(mode_url(mode, month), status_code=303)

    @router.post("/valider")
    def close(request: Request, token: str = Form(), mode: BankMode = Form(), month: str = Form(),
              snapshot: str = Form(max_length=64), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        start, end = periods.month_bounds(month)
        owner_visa.require_visa(store, request, owner_visa.CLOSE_MONTH, 0, 0, 0, visa_ticket, visa_assertion, snapshot=snapshot)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            review, package, current = closing_review(db, mode, month, start, end)
            if current != snapshot:
                raise HTTPException(409, "La revue a changé. Rechargez le dossier et confirmez à nouveau.")
            if review["blockers"]:
                raise HTTPException(409, "Contrôles de clôture à terminer. " + " ".join(review["blockers"]))
            db.execute("""
                INSERT INTO accounting_closures(mode, month, digest, review, archive) VALUES (?, ?, ?, ?, ?)
            """, (mode, month, current, json.dumps(review, ensure_ascii=False), package))
        return RedirectResponse(mode_url(mode, month), status_code=303)

    @router.post("/reouvrir")
    def reopen(request: Request, token: str = Form(), mode: BankMode = Form(), month: str = Form(),
               record: int = Form(ge=1, le=10**12 - 1), reason: str = Form(),
               visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        periods.month_bounds(month)
        reason = checked_text(reason, 600, "Indiquez le motif de la réouverture.", required=True)
        owner_visa.require_visa(store, request, owner_visa.REOPEN_MONTH, record, record, 1, visa_ticket, visa_assertion)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            if newest_closure(db, mode) != month:
                raise HTTPException(409, "Rouvrez d’abord la période clôturée la plus récente de cet espace.")
            changed = db.execute("""
                UPDATE accounting_closures SET reopened_at = CURRENT_TIMESTAMP, reopen_reason = ?
                WHERE mode = ? AND month = ? AND id = ? AND reopened_at IS NULL
            """, (reason, mode, month, record))
            if changed.rowcount != 1:
                raise HTTPException(409, "La clôture a déjà été rouverte ou a changé.")
        return RedirectResponse(mode_url(mode, month), status_code=303)

    @router.post("/export")
    def export(request: Request, token: str = Form(), mode: BankMode = Form(), month: str = Form(),
               snapshot: str = Form(max_length=64), visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        periods.month_bounds(month)
        owner_visa.require_visa(store, request, owner_visa.CLOSURE_EXPORT, 0, 0, 0, visa_ticket, visa_assertion, snapshot=snapshot)
        with store.connect() as db:
            ensure_schema(db)
            item = db.execute("""
                SELECT archive, digest FROM accounting_closures
                WHERE mode = ? AND month = ? AND reopened_at IS NULL
            """, (mode, month)).fetchone()
        if not item or item["digest"] != snapshot:
            raise HTTPException(409, "Le dossier de clôture n’est plus disponible dans cette version.")
        prefix = "torodo-simulation" if mode == "bank" else "torodo"
        return Response(item["archive"], media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{prefix}-cloture-{month}.zip"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })

    return router
