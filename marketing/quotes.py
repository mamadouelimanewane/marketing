"""Brouillons d’offres chiffrées dans l’espace privé."""
from datetime import date
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .crm_storage import activity


SCHEMA = """
CREATE TABLE IF NOT EXISTS quote_drafts (
    opportunity_id INTEGER PRIMARY KEY REFERENCES opportunities(id),
    revision INTEGER NOT NULL DEFAULT 0,
    valid_until TEXT NOT NULL,
    terms TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""
LINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS quote_lines (
    opportunity_id INTEGER NOT NULL REFERENCES quote_drafts(opportunity_id),
    position INTEGER NOT NULL,
    label TEXT NOT NULL,
    cadence TEXT NOT NULL CHECK (cadence IN ('once', 'month', 'year')),
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 10000),
    unit_price INTEGER NOT NULL CHECK (unit_price BETWEEN 0 AND 1000000000),
    PRIMARY KEY (opportunity_id, position)
)
"""
CADENCES = {"once": "Ponctuel", "month": "Mensuel", "year": "Annuel"}
MAX_LINES = 6
PAGE_SIZE = 30
CONTEXT = """
    SELECT o.id, o.product_id, o.stage, b.name AS organization, p.name AS product_name
    FROM opportunities o JOIN prospects b ON b.id = o.prospect_id
    JOIN products p ON p.id = o.product_id
"""


def ensure_schema(db):
    db.execute(SCHEMA)
    db.execute(LINE_SCHEMA)


def load_draft(db, opportunity_id):
    draft = db.execute("""
        SELECT revision, valid_until, terms FROM quote_drafts WHERE opportunity_id = ?
    """, (opportunity_id,)).fetchone()
    if draft is None:
        return {"revision": -1, "valid_until": "", "terms": ""}, []
    lines = db.execute("""
        SELECT label, cadence, quantity, unit_price FROM quote_lines
        WHERE opportunity_id = ? ORDER BY position
    """, (opportunity_id,)).fetchall()
    return dict(draft), [dict(line) for line in lines]


def read_lines(labels, cadences, quantities, prices):
    if len(labels) > MAX_LINES or len({len(labels), len(cadences), len(quantities), len(prices)}) != 1:
        raise ValueError("Vérifiez les lignes de l’offre.")
    lines = []
    for label, cadence, quantity, price in zip(labels, cadences, quantities, prices):
        label, quantity, price = label.strip(), quantity.strip(), price.strip()
        if not (label or quantity or price):
            continue
        if (not label or len(label) > 150 or "\x00" in label or cadence not in CADENCES
                or not re.fullmatch(r"[0-9]{1,5}", quantity)
                or not re.fullmatch(r"[0-9]{1,10}", price)):
            raise ValueError("Pour chaque ligne utilisée, indiquez le libellé, la périodicité, la quantité et le prix unitaire HT.")
        quantity, price = int(quantity), int(price)
        if not 1 <= quantity <= 10000 or not 0 <= price <= 1000000000:
            raise ValueError("La quantité doit aller de 1 à 10 000 et le prix unitaire de 0 à 1 000 000 000 F CFA.")
        lines.append({"label": label, "cadence": cadence, "quantity": quantity, "unit_price": price})
    if not lines:
        raise ValueError("Ajoutez au moins une ligne à l’offre.")
    return lines


def validate_terms(valid_until, terms):
    if len(terms) > 2000 or "\x00" in terms:
        raise ValueError("Limitez les conditions de l’offre à 2 000 caractères.")
    if valid_until:
        try:
            if not re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", valid_until):
                raise ValueError
            date.fromisoformat(valid_until)
        except ValueError:
            raise ValueError("Indiquez une date de validité entre 2000 et 2099.") from None


def totals_by_cadence(lines):
    totals = {}
    for line in lines:
        cadence = line["cadence"]
        totals[cadence] = totals.get(cadence, 0) + line["quantity"] * line["unit_price"]
    return totals


def routes(store, render, require_csrf):
    router = APIRouter()

    def context(db, opportunity_id):
        found = db.execute(CONTEXT + " WHERE o.id = ?", (opportunity_id,)).fetchone()
        if found is None:
            raise HTTPException(404, "Opportunité introuvable.")
        return found

    def editor(request, record, draft, lines, *, entered=None, saved=False, error=None, status=200):
        displayed = lines if entered is None else entered
        slots = displayed + [{} for _ in range(MAX_LINES - len(displayed))]
        return render(request, "quote.html", {
            "record": record, "draft": draft, "slots": slots, "cadences": CADENCES,
            "totals": totals_by_cadence(lines), "saved": saved, "error": error,
        }, status)

    @router.get("/offres")
    def list_quotes(request: Request, product: int = 0, page: int = 1):
        if product < 0 or not 1 <= page <= 100000:
            raise HTTPException(400, "Filtre invalide.")
        with store.connect() as db:
            ensure_schema(db)
            rows = db.execute("""
                SELECT q.opportunity_id, q.valid_until, q.updated_at,
                       b.name AS organization, p.name AS product_name,
                       SUM(CASE WHEN l.cadence = 'once' THEN l.quantity * l.unit_price END) AS once,
                       SUM(CASE WHEN l.cadence = 'month' THEN l.quantity * l.unit_price END) AS month,
                       SUM(CASE WHEN l.cadence = 'year' THEN l.quantity * l.unit_price END) AS year
                FROM quote_drafts q JOIN opportunities o ON o.id = q.opportunity_id
                JOIN prospects b ON b.id = o.prospect_id JOIN products p ON p.id = o.product_id
                JOIN quote_lines l ON l.opportunity_id = q.opportunity_id
                WHERE (? = 0 OR p.id = ?)
                GROUP BY q.opportunity_id, q.valid_until, q.updated_at, b.name, p.name
                ORDER BY q.updated_at DESC, q.opportunity_id DESC LIMIT ? OFFSET ?
            """, (product, product, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
        return render(request, "quotes.html", {"quotes": rows[:PAGE_SIZE], "cadences": CADENCES,
                      "products": store.catalogue(), "product": product, "page": page,
                      "more": len(rows) > PAGE_SIZE})

    @router.get("/crm/{opportunity_id}/offre")
    def quote(request: Request, opportunity_id: int, saved: bool = False):
        with store.connect() as db:
            record = context(db, opportunity_id)
            ensure_schema(db)
            draft, lines = load_draft(db, opportunity_id)
        return editor(request, record, draft, lines, saved=saved and draft["revision"] >= 0)

    @router.post("/crm/{opportunity_id}/offre")
    def save_quote(request: Request, opportunity_id: int, token: str = Form(), revision: int = Form(ge=-1),
                   valid_until: str = Form(""), terms: str = Form(""), label: list[str] = Form(default=[]),
                   cadence: list[str] = Form(default=[]), quantity: list[str] = Form(default=[]),
                   unit_price: list[str] = Form(default=[])):
        require_csrf(token)
        valid_until, terms = valid_until.strip(), terms.strip()
        problem = ""
        try:
            validate_terms(valid_until, terms)
            proposed = read_lines(label, cadence, quantity, unit_price)
        except ValueError as error:
            problem = str(error)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            record = context(db, opportunity_id)
            current, lines = load_draft(db, opportunity_id)
            if record["stage"] == "lost":
                raise HTTPException(409, "Rouvrez l’opportunité pour modifier son offre.")
            if revision != current["revision"]:
                raise HTTPException(409, "Cette offre a été modifiée. Rouvrez-la avant d’enregistrer.")
            if problem:
                entered = [
                    {"label": name[:150], "cadence": period, "quantity": qty[:15], "unit_price": price[:15]}
                    for name, period, qty, price in zip(label, cadence, quantity, unit_price)
                ][:MAX_LINES]
                draft = {"revision": revision, "valid_until": valid_until[:10], "terms": terms[:2000]}
                return editor(request, record, draft, lines, entered=entered, error=problem, status=400)
            if proposed != lines or (valid_until, terms) != (current["valid_until"], current["terms"]):
                db.execute("""
                    INSERT INTO quote_drafts(opportunity_id, valid_until, terms) VALUES (?, ?, ?)
                    ON CONFLICT(opportunity_id) DO UPDATE SET revision = quote_drafts.revision + 1,
                        valid_until = excluded.valid_until, terms = excluded.terms, updated_at = CURRENT_TIMESTAMP
                """, (opportunity_id, valid_until, terms))
                db.execute("DELETE FROM quote_lines WHERE opportunity_id = ?", (opportunity_id,))
                for position, line in enumerate(proposed, start=1):
                    db.execute("""
                        INSERT INTO quote_lines(opportunity_id, position, label, cadence, quantity, unit_price)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (opportunity_id, position, line["label"], line["cadence"], line["quantity"], line["unit_price"]))
                totals = totals_by_cadence(proposed)
                detail = " · ".join(f"{CADENCES[key]} : {totals[key]:,} F CFA HT".replace(",", " ")
                                    for key in CADENCES if key in totals)
                activity(db, opportunity_id, "Brouillon d’offre enregistré", detail)
        return RedirectResponse(f"/crm/{opportunity_id}/offre?saved=1", status_code=303)

    return router
