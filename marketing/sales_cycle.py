"""Parcours privé du devis à l’abonnement."""
from datetime import date, timedelta
import json

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import owner_visa, sales_cycle_store as cycle
from .crm_storage import activity
from .quotes import CADENCES, CONTEXT, ensure_schema as ensure_quote_schema, load_draft, totals_by_cadence, validate_terms


PAGE_SIZE = 30
CONTRACT_COLUMNS = """
    SELECT c.*, v.number, v.currency, v.organization, v.product_name, o.product_id, o.stage
    FROM customer_contracts c JOIN quote_versions v ON v.id = c.quote_version_id
    JOIN opportunities o ON o.id = c.opportunity_id
"""
SUBSCRIPTION_COLUMNS = """
    SELECT s.*, c.opportunity_id, c.ends_on, c.title, v.currency, v.organization, v.product_name, o.product_id
    FROM customer_subscriptions s JOIN customer_contracts c ON c.id = s.contract_id
    JOIN quote_versions v ON v.id = c.quote_version_id JOIN opportunities o ON o.id = c.opportunity_id
"""


def opportunity(db, opportunity_id):
    record = db.execute(CONTEXT + " WHERE o.id = ?", (opportunity_id,)).fetchone()
    if not record:
        raise HTTPException(404, "Opportunité introuvable.")
    return record


def version_for(db, opportunity_id, version_id):
    version = cycle.get_version(db, opportunity_id, version_id)
    if version is None:
        raise HTTPException(404, "Version de devis introuvable.")
    return version


def contract_for(db, contract_id):
    contract = db.execute(CONTRACT_COLUMNS + " WHERE c.id = ?", (contract_id,)).fetchone()
    if contract is None:
        raise HTTPException(404, "Contrat introuvable.")
    return contract


def subscription_for(db, subscription_id):
    current = db.execute(SUBSCRIPTION_COLUMNS + " WHERE s.id = ?", (subscription_id,)).fetchone()
    if current is None:
        raise HTTPException(404, "Abonnement introuvable.")
    return current


def checked_text(value, maximum, error, *, required=False):
    clean = value.strip()
    if (required and not clean) or len(clean) > maximum or "\x00" in clean:
        raise HTTPException(400, error)
    return clean


def checked_date(value, *, optional=False):
    if not value and optional:
        return ""
    if not value:
        raise HTTPException(400, "Renseignez la date demandée.")
    try:
        validate_terms(value, "")
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return value


def contract_editable(db, record, revision):
    if record["stage"] == "lost":
        raise HTTPException(409, "Rouvrez l’opportunité pour continuer.")
    if record["revision"] != revision:
        raise HTTPException(409, "Le brouillon a été modifié. Rechargez le contrat.")
    if db.execute("SELECT 1 FROM customer_contracts WHERE opportunity_id = ? AND signature_on IS NOT NULL",
                  (record["opportunity_id"],)).fetchone():
        raise HTTPException(409, "Un contrat signé est déjà consigné pour cette opportunité.")


def verify_signature(db, contract, revision, signed_on):
    contract_editable(db, contract, revision)
    version = version_for(db, contract["opportunity_id"], contract["quote_version_id"])
    if version["valid_until"] and signed_on > version["valid_until"]:
        raise HTTPException(409, "Le devis n’était plus valable à cette date. Préparez une autre version.")
    if signed_on < version["created_at"][:10]:
        raise HTTPException(409, "La signature doit correspondre à une version déjà figée à cette date.")
    if contract["ends_on"] and signed_on > contract["ends_on"]:
        raise HTTPException(409, "La signature est postérieure à la fin du contrat.")
    return version


def page_args(product, page):
    if product < 0 or not 1 <= page <= 100000:
        raise HTTPException(400, "Filtre invalide.")
    return PAGE_SIZE + 1, (page - 1) * PAGE_SIZE


def routes(store, render, require_csrf):
    router = APIRouter()

    @router.get("/crm/{opportunity_id}/devis")
    def versions(request: Request, opportunity_id: int):
        with store.connect() as db:
            record = opportunity(db, opportunity_id)
            ensure_quote_schema(db)
            cycle.ensure_schema(db)
            draft, lines = load_draft(db, opportunity_id)
            history = db.execute("SELECT * FROM quote_versions WHERE opportunity_id = ? ORDER BY number DESC",
                                 (opportunity_id,)).fetchall()
        current_frozen = bool(history and history[0]["draft_revision"] == draft["revision"])
        return render(request, "quote_versions.html", {
            "record": record, "history": history, "draft": draft, "lines": lines, "current_frozen": current_frozen,
        })

    @router.post("/crm/{opportunity_id}/devis")
    def freeze(opportunity_id: int, token: str = Form(), revision: int = Form(ge=0)):
        require_csrf(token)
        with store.connect() as db:
            ensure_quote_schema(db)
            cycle.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            record = opportunity(db, opportunity_id)
            draft, lines = load_draft(db, opportunity_id)
            if record["stage"] == "lost" or not lines:
                raise HTTPException(409, "Enregistrez une offre sur une opportunité ouverte.")
            existing = db.execute("SELECT id FROM quote_versions WHERE opportunity_id = ? AND draft_revision = ?",
                                  (opportunity_id, revision)).fetchone()
            if existing:
                version_id = existing["id"]
            else:
                if draft["revision"] != revision:
                    raise HTTPException(409, "L’offre a changé. Relisez son contenu avant de la figer.")
                number = db.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM quote_versions WHERE opportunity_id = ?",
                                    (opportunity_id,)).fetchone()[0]
                version_id = db.execute("""
                    INSERT INTO quote_versions(opportunity_id, number, draft_revision, organization, product_name,
                                               currency, valid_until, terms, lines)
                    VALUES (?, ?, ?, ?, ?, 'XOF', ?, ?, ?)
                """, (opportunity_id, number, revision, record["organization"], record["product_name"],
                      draft["valid_until"], draft["terms"], json.dumps(lines, ensure_ascii=False))).lastrowid
                activity(db, opportunity_id, "Version de devis figée", f"Version {number}")
        return RedirectResponse(f"/crm/{opportunity_id}/devis/{version_id}", status_code=303)

    @router.get("/crm/{opportunity_id}/devis/{version_id}")
    def read_version(request: Request, opportunity_id: int, version_id: int):
        with store.connect() as db:
            record = opportunity(db, opportunity_id)
            cycle.ensure_schema(db)
            version = version_for(db, opportunity_id, version_id)
            contract = db.execute("SELECT id FROM customer_contracts WHERE quote_version_id = ?",
                                  (version_id,)).fetchone()
            signed = db.execute("SELECT id FROM customer_contracts WHERE opportunity_id = ? AND signature_on IS NOT NULL",
                                (opportunity_id,)).fetchone()
        lines = cycle.snapshot_lines(version)
        return render(request, "quote_version.html", {
            "record": record, "version": version, "lines": lines, "totals": totals_by_cadence(lines),
            "cadences": CADENCES, "contract": contract, "signed": signed,
        })

    @router.post("/crm/{opportunity_id}/devis/{version_id}/contrat")
    def prepare_contract(opportunity_id: int, version_id: int, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            cycle.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            record = opportunity(db, opportunity_id)
            version = version_for(db, opportunity_id, version_id)
            existing = db.execute("SELECT id FROM customer_contracts WHERE quote_version_id = ?",
                                  (version_id,)).fetchone()
            if existing:
                contract_id = existing["id"]
            else:
                signed = db.execute("SELECT 1 FROM customer_contracts WHERE opportunity_id = ? AND signature_on IS NOT NULL",
                                    (opportunity_id,)).fetchone()
                if record["stage"] == "lost" or signed:
                    raise HTTPException(409, "Cette opportunité ne peut plus ouvrir de nouveau contrat.")
                contract_id = db.execute("""
                    INSERT INTO customer_contracts(quote_version_id, opportunity_id, title, scope, starts_on, ends_on)
                    VALUES (?, ?, ?, '', '', '')
                """, (version_id, opportunity_id, f"Contrat · {version['product_name']}")).lastrowid
                activity(db, opportunity_id, "Brouillon de contrat préparé", f"Devis version {version['number']}")
        return RedirectResponse(f"/contrats/{contract_id}", status_code=303)

    @router.get("/contrats")
    def contracts(request: Request, product: int = 0, page: int = 1):
        limit, offset = page_args(product, page)
        with store.connect() as db:
            cycle.ensure_schema(db)
            rows = db.execute(CONTRACT_COLUMNS + """
                WHERE (? = 0 OR o.product_id = ?)
                ORDER BY c.id DESC LIMIT ? OFFSET ?
            """, (product, product, limit, offset)).fetchall()
        return render(request, "contracts.html", {
            "contracts": rows[:PAGE_SIZE], "products": store.catalogue(), "product": product,
            "page": page, "more": len(rows) > PAGE_SIZE,
        })

    @router.get("/contrats/{contract_id}")
    def contract_page(request: Request, contract_id: int):
        with store.connect() as db:
            cycle.ensure_schema(db)
            contract = contract_for(db, contract_id)
            version = version_for(db, contract["opportunity_id"], contract["quote_version_id"])
            subscriptions = db.execute("SELECT * FROM customer_subscriptions WHERE contract_id = ? ORDER BY cadence",
                                       (contract_id,)).fetchall()
            signed = db.execute("SELECT id FROM customer_contracts WHERE opportunity_id = ? AND signature_on IS NOT NULL",
                                (contract["opportunity_id"],)).fetchone()
        lines = cycle.snapshot_lines(version)
        return render(request, "contract.html", {
            "contract": contract, "version": version, "totals": totals_by_cadence(lines), "cadences": CADENCES,
            "editable": not signed and contract["stage"] != "lost", "signed": signed,
            "subscriptions": subscriptions, "states": cycle.SUBSCRIPTION_STATUSES, "today": date.today().isoformat(),
        })

    @router.post("/contrats/{contract_id}")
    def save_contract(contract_id: int, token: str = Form(), revision: int = Form(ge=1), title: str = Form(),
                      scope: str = Form(""), starts_on: str = Form(), ends_on: str = Form("")):
        require_csrf(token)
        title = checked_text(title, 160, "Renseignez un titre de 160 caractères au maximum.", required=True)
        scope = checked_text(scope, 5000, "Limitez le périmètre à 5 000 caractères.")
        starts_on = checked_date(starts_on)
        ends_on = checked_date(ends_on, optional=True)
        if ends_on and ends_on < starts_on:
            raise HTTPException(400, "La fin du contrat doit suivre sa prise d’effet.")
        with store.connect() as db:
            cycle.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = contract_for(db, contract_id)
            contract_editable(db, current, revision)
            fields = (title, scope, starts_on, ends_on)
            if fields != tuple(current[key] for key in ("title", "scope", "starts_on", "ends_on")):
                db.execute("""
                    UPDATE customer_contracts SET title = ?, scope = ?, starts_on = ?, ends_on = ?, revision = revision + 1
                    WHERE id = ?
                """, (*fields, contract_id))
                activity(db, current["opportunity_id"], "Brouillon de contrat mis à jour", title)
        return RedirectResponse(f"/contrats/{contract_id}", status_code=303)

    @router.post("/contrats/{contract_id}/signature")
    def record_signature(request: Request, contract_id: int, token: str = Form(), version_id: int = Form(ge=1),
                         signed_on: str = Form(), proof: str = Form(), attest: bool = Form(False),
                         visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        signed_on = checked_date(signed_on)
        proof = checked_text(proof, 800, "Indiquez le justificatif de 800 caractères au maximum.", required=True)
        if not attest or signed_on > date.today().isoformat():
            raise HTTPException(400, "Confirmez la signature déjà obtenue et indiquez sa date réelle.")
        with store.connect() as db:
            cycle.ensure_schema(db)
            contract = contract_for(db, contract_id)
            if not contract["starts_on"]:
                raise HTTPException(409, "Enregistrez la prise d’effet du contrat avant de consigner sa signature.")
            verify_signature(db, contract, version_id, signed_on)
        owner_visa.require_visa(store, request, owner_visa.CONTRACT_SIGNATURE, contract["opportunity_id"], contract_id,
                                version_id, visa_ticket, visa_assertion)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            contract = contract_for(db, contract_id)
            version = verify_signature(db, contract, version_id, signed_on)
            db.execute("""
                UPDATE customer_contracts SET signature_on = ?, signature_ref = ?, recorded_at = CURRENT_TIMESTAMP,
                    revision = revision + 1 WHERE id = ?
            """, (signed_on, proof, contract_id))
            cycle.create_subscriptions(db, contract, version)
            activity(db, contract["opportunity_id"], "Signature du contrat consignée", f"{contract['title']} · {signed_on}")
        return RedirectResponse(f"/contrats/{contract_id}", status_code=303)

    @router.get("/abonnements")
    def subscriptions(request: Request, product: int = 0, state: str = "", page: int = 1):
        limit, offset = page_args(product, page)
        if state and state not in cycle.SUBSCRIPTION_STATUSES:
            raise HTTPException(400, "Statut d’abonnement invalide.")
        today = date.today()
        soon = (today + timedelta(days=30)).isoformat()
        with store.connect() as db:
            cycle.ensure_schema(db)
            rows = db.execute(SUBSCRIPTION_COLUMNS + """
                WHERE (? = 0 OR o.product_id = ?) AND (? = '' OR s.status = ?)
                ORDER BY CASE s.status WHEN 'active' THEN 0 WHEN 'planned' THEN 1 WHEN 'paused' THEN 2 ELSE 3 END,
                    COALESCE(s.next_renewal, NULLIF(c.ends_on, ''), '9999-12-31'), s.id
                LIMIT ? OFFSET ?
            """, (product, product, state, state, limit, offset)).fetchall()
        return render(request, "subscriptions.html", {
            "subscriptions": [{**dict(row), "due": cycle.due_state(row, today.isoformat(), soon)}
                              for row in rows[:PAGE_SIZE]],
            "products": store.catalogue(), "product": product, "state": state, "page": page,
            "more": len(rows) > PAGE_SIZE, "states": cycle.SUBSCRIPTION_STATUSES, "cadences": CADENCES,
        })

    @router.get("/abonnements/{subscription_id}")
    def subscription_page(request: Request, subscription_id: int):
        today = date.today()
        with store.connect() as db:
            cycle.ensure_schema(db)
            current = subscription_for(db, subscription_id)
            events = db.execute("SELECT * FROM subscription_events WHERE subscription_id = ? ORDER BY revision DESC",
                                (subscription_id,)).fetchall()
        return render(request, "subscription.html", {
            "current": current, "events": events, "action_labels": cycle.SUBSCRIPTION_ACTIONS,
            "actions": cycle.available_actions(current, today.isoformat()),
            "states": cycle.SUBSCRIPTION_STATUSES, "cadences": CADENCES,
            "due": cycle.due_state(current, today.isoformat(), (today + timedelta(days=30)).isoformat()),
        })

    @router.post("/abonnements/{subscription_id}")
    def update_subscription(subscription_id: int, token: str = Form(), revision: int = Form(ge=1),
                            action: str = Form(), note: str = Form("")):
        require_csrf(token)
        note = checked_text(note, 600, "Indiquez un motif de 600 caractères au maximum.",
                            required=action in {"pause", "cancel", "renew"})
        with store.connect() as db:
            cycle.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = subscription_for(db, subscription_id)
            if revision != current["revision"]:
                raise HTTPException(409, "Le suivi de cet abonnement a changé. Rechargez la fiche.")
            actions = cycle.available_actions(current, date.today().isoformat())
            if action not in actions:
                raise HTTPException(409, "Cette action ne correspond pas à l’état actuel de l’abonnement.")
            renewal_number, next_due = current["renewal_number"], current["next_renewal"]
            renewed_on = None
            if action == "renew":
                renewed_on = next_due
                renewal_number += 1
                next_due = cycle.renewal_on(current["starts_on"], current["cadence"], renewal_number, current["ends_on"])
            db.execute("""
                UPDATE customer_subscriptions SET status = ?, revision = revision + 1, renewal_number = ?,
                    next_renewal = ? WHERE id = ?
            """, (actions[action], renewal_number, next_due, subscription_id))
            db.execute("""
                INSERT INTO subscription_events(subscription_id, revision, action, note, renewal_on) VALUES (?, ?, ?, ?, ?)
            """, (subscription_id, revision + 1, action, note, renewed_on))
            activity(db, current["opportunity_id"], cycle.SUBSCRIPTION_ACTIONS[action],
                     f"{CADENCES[current['cadence']]} · {current['organization']}")
        return RedirectResponse(f"/abonnements/{subscription_id}", status_code=303)

    return router
