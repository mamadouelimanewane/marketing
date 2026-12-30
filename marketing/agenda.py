"""Agenda de préparation commerciale du CRM privé."""

import calendar
from datetime import date, time, timedelta
import re
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse


SCHEMA = """
CREATE TABLE IF NOT EXISTS agenda_items (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('meeting', 'work', 'campaign', 'decision')),
    status TEXT NOT NULL CHECK (status IN ('proposed', 'confirmed', 'done', 'cancelled')),
    starts_on TEXT NOT NULL DEFAULT '',
    ends_on TEXT NOT NULL DEFAULT '',
    starts_at TEXT NOT NULL DEFAULT '',
    participant TEXT NOT NULL DEFAULT '',
    preparation TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '',
    resource TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0
)
"""
KINDS = {"meeting": "Présentation", "work": "Travail produit", "campaign": "Campagne", "decision": "Décision"}
STATUSES = {"proposed": "À confirmer", "confirmed": "Planifié", "done": "Terminé", "cancelled": "Annulé"}
MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
FIELDS = {
    "title": 120, "kind": 12, "status": 12, "starts_on": 10, "ends_on": 10, "starts_at": 5,
    "participant": 200, "preparation": 4000, "next_action": 500, "resource": 900,
}
SELECT = """SELECT a.*, p.name AS product_name
            FROM agenda_items a JOIN products p ON p.id = a.product_id"""
ORDER = " ORDER BY a.starts_on, a.starts_at, a.id"


def month_start(value):
    if not value:
        return date.today().replace(day=1)
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", value):
        raise HTTPException(400, "Choisissez un mois de 2000 à 2099.")
    return date.fromisoformat(value + "-01")


def valid_resource(value):
    if not value:
        return True
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return False
    try:
        url = urlsplit(value)
        if value.startswith("/") and not value.startswith("//"):
            return not url.scheme and not url.netloc
        return (url.scheme == "https" and bool(url.hostname)
                and not url.username and not url.password and url.port in {None, 443})
    except ValueError:
        return False


def validation_error(values):
    if not values["title"] or any(len(values[key]) > size for key, size in FIELDS.items()):
        return "Vérifiez le titre et la longueur des champs."
    if values["kind"] not in KINDS or values["status"] not in STATUSES:
        return "Choisissez un type et un statut."
    start, end, hour = (values[key] for key in ("starts_on", "ends_on", "starts_at"))
    try:
        for day in filter(None, (start, end)):
            if not re.fullmatch(r"20\d\d-\d\d-\d\d", day):
                raise ValueError
            date.fromisoformat(day)
        if hour:
            if not re.fullmatch(r"\d\d:\d\d", hour):
                raise ValueError
            time.fromisoformat(hour)
    except ValueError:
        return "Vérifiez les dates et l’heure."
    if (end or hour or values["status"] == "confirmed") and not start:
        return "Renseignez une date de début."
    if end and end < start:
        return "La date de fin doit suivre la date de début."
    if values["kind"] == "meeting" and values["status"] == "confirmed" and end not in ("", start):
        return "Pour confirmer une présentation, indiquez un seul jour."
    if not valid_resource(values["resource"]):
        return "Le lien doit pointer vers Torodo ou une adresse HTTPS."
    return ""


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/assistant")

    @router.get("")
    def agenda(request: Request, month: str = "", product: int = 0):
        first = month_start(month)
        first_iso = first.isoformat()
        last_day = calendar.monthrange(first.year, first.month)[1]
        last = first.replace(day=last_day)
        products = store.catalogue()
        if product and not any(item["id"] == product for item in products):
            raise HTTPException(400, "Choisissez un produit du portefeuille.")
        scope = " AND (? = 0 OR a.product_id = ?)"
        with store.connect() as db:
            db.execute(SCHEMA)
            items = db.execute(SELECT + """
                WHERE a.starts_on <> '' AND a.starts_on <= ?
                  AND COALESCE(NULLIF(a.ends_on, ''), a.starts_on) >= ?
            """ + scope + ORDER, (last.isoformat(), first_iso, product, product)).fetchall()
            undated = db.execute(SELECT + " WHERE a.starts_on = '' AND a.status = 'proposed'"
                                 + scope + ORDER, (product, product)).fetchall()
            upcoming = db.execute(SELECT + """
                WHERE a.status IN ('proposed', 'confirmed') AND a.starts_on <> ''
                  AND COALESCE(NULLIF(a.ends_on, ''), a.starts_on) >= ?
            """ + scope + ORDER + " LIMIT 4", (date.today().isoformat(), product, product)).fetchall()
        starts = {}
        for item in items:
            starts.setdefault(item["starts_on"], []).append(item["id"])
        weeks = [
            [{"number": day.day, "current": day.month == first.month, "ids": starts.get(day.isoformat(), []),
              "today": day == date.today()}
             for day in week]
            for week in calendar.Calendar().monthdatescalendar(first.year, first.month)
        ]
        previous = first - timedelta(days=1)
        following = last + timedelta(days=1)
        return render(request, "agenda.html", {
            "products": products, "product": product, "month": first_iso[:7],
            "month_name": f"{MONTHS[first.month - 1]} {first.year}",
            "previous": urlencode({"month": previous.isoformat()[:7], "product": product}) if previous.year >= 2000 else "",
            "following": urlencode({"month": following.isoformat()[:7], "product": product}) if following.year < 2100 else "",
            "weeks": weeks, "items": items, "upcoming": upcoming, "undated": undated,
            "kinds": KINDS, "statuses": STATUSES,
        })

    def edit_page(request, item_id, *, values=None, error="", status=200):
        existing = None
        if item_id:
            with store.connect() as db:
                db.execute(SCHEMA)
                existing = db.execute(SELECT + " WHERE a.id = ?", (item_id,)).fetchone()
            if existing is None:
                raise HTTPException(404, "Jalon introuvable.")
        return render(request, "agenda_edit.html", {
            "item": values if values is not None else existing if existing is not None else
            {"kind": "meeting", "status": "proposed", "revision": 0},
            "item_id": item_id, "products": store.catalogue(), "kinds": KINDS,
            "statuses": STATUSES, "error": error,
        }, status)

    async def save(request, item_id):
        form = await request.form()
        require_csrf(str(form.get("token", "")))
        values = {key: str(form.get(key, "")).strip() for key in FIELDS}
        product = str(form.get("product_id", ""))
        revision = str(form.get("revision", "0"))
        if not re.fullmatch(r"[1-9][0-9]{0,11}", product) or not re.fullmatch(r"[0-9]{1,12}", revision):
            return edit_page(request, item_id, values=values, error="Produit ou version invalide.", status=400)
        values["product_id"] = int(product)
        values["revision"] = int(revision)
        error = validation_error(values)
        if error:
            return edit_page(request, item_id, values=values, error=error, status=400)
        with store.connect() as db:
            db.execute(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT id FROM products WHERE id = ?", (values["product_id"],)).fetchone():
                raise HTTPException(400, "Choisissez un produit du portefeuille.")
            if item_id:
                values["id"] = item_id
                changed = db.execute("""
                    UPDATE agenda_items SET product_id = :product_id, title = :title, kind = :kind,
                        status = :status, starts_on = :starts_on, ends_on = :ends_on, starts_at = :starts_at,
                        participant = :participant, preparation = :preparation, next_action = :next_action,
                        resource = :resource, revision = revision + 1
                    WHERE id = :id AND revision = :revision
                """, values)
                if not changed.rowcount:
                    if not db.execute("SELECT id FROM agenda_items WHERE id = ?", (item_id,)).fetchone():
                        raise HTTPException(404, "Jalon introuvable.")
                    raise HTTPException(409, "Ce jalon a été modifié. Rouvrez-le depuis l’agenda.")
            else:
                item_id = db.execute("""
                    INSERT INTO agenda_items(product_id, title, kind, status, starts_on, ends_on, starts_at,
                                             participant, preparation, next_action, resource)
                    VALUES (:product_id, :title, :kind, :status, :starts_on, :ends_on, :starts_at,
                            :participant, :preparation, :next_action, :resource)
                """, values).lastrowid
        query = urlencode({"month": values["starts_on"][:7], "product": values["product_id"]})
        return RedirectResponse(f"/assistant?{query}#jalon-{item_id}", status_code=303)

    @router.get("/new")
    def new(request: Request, product: int = 0):
        return edit_page(request, None, values={
            "product_id": product, "kind": "meeting", "status": "proposed", "revision": 0,
        })

    @router.post("/new")
    async def create(request: Request):
        return await save(request, None)

    @router.get("/{item_id}/edit")
    def edit(request: Request, item_id: int):
        return edit_page(request, item_id)

    @router.post("/{item_id}/edit")
    async def update(request: Request, item_id: int):
        return await save(request, item_id)

    return router
