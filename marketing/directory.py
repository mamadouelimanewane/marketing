import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .outreach_copy import normalize_email


SCHEMA = """
CREATE TABLE IF NOT EXISTS contact_details (
    contact_id INTEGER PRIMARY KEY REFERENCES outreach_contacts(id),
    source_note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contact_phones (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id),
    channel TEXT NOT NULL CHECK(channel IN ('phone', 'whatsapp')),
    phone TEXT NOT NULL,
    source_note TEXT NOT NULL,
    UNIQUE(channel, phone)
);
CREATE TABLE IF NOT EXISTS channel_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    sender_email TEXT NOT NULL,
    whatsapp_phone TEXT NOT NULL
);
"""

CHANNELS = {"email": "Courriel", "phone": "Téléphone", "whatsapp": "WhatsApp"}


def normalize_phone(value):
    compact = re.sub(r"[\s().-]", "", value)
    return compact if re.fullmatch(r"\+[1-9][0-9]{7,14}", compact) else None


def routes(store, render, require_csrf):
    router = APIRouter()

    def show(request, selected=0, error=None):
        with store.connect() as db:
            prospects = db.execute("SELECT id, name, country FROM prospects ORDER BY name").fetchall()
            contacts = db.execute("""
                SELECT p.id AS prospect_id, p.name, 'email' AS channel, c.email AS address, c.opposed_at,
                    COALESCE(n.source_note, '') AS source_note,
                    (SELECT GROUP_CONCAT(s.name, ' · ') FROM outreach_permissions a JOIN products s ON s.id = a.product_id
                     WHERE a.contact_id = c.id AND (a.expires_on IS NULL OR a.expires_on >= date('now', 'localtime')))
                     AS authorized_products
                FROM outreach_contacts c JOIN prospects p ON p.id = c.prospect_id
                LEFT JOIN contact_details n ON n.contact_id = c.id
                UNION ALL
                SELECT p.id, p.name, h.channel, h.phone, NULL, h.source_note, NULL
                FROM contact_phones h JOIN prospects p ON p.id = h.prospect_id ORDER BY name, channel, address
            """).fetchall()
            settings = db.execute("SELECT * FROM channel_settings WHERE id = 1").fetchone()
        return render(request, "directory.html", {
            "prospects": prospects, "contacts": contacts, "channels": CHANNELS, "selected": selected,
            "settings": settings, "error": error,
        }, 400 if error else 200)

    @router.get("/contacts")
    def contacts(request: Request, prospect: int = 0):
        return show(request, prospect)

    @router.post("/contacts")
    def contact(request: Request, token: str = Form(), prospect_id: int = Form(),
                channel: str = Form(), address: str = Form(), source_note: str = Form()):
        require_csrf(token)
        normalized = normalize_email(address) if channel == "email" else normalize_phone(address)
        note = source_note.strip()
        if channel not in CHANNELS or normalized is None or not 1 <= len(note) <= 450:
            return show(request, prospect_id, "Vérifiez le type de contact, la coordonnée et sa provenance.")
        error = None
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM prospects WHERE id = ?", (prospect_id,)).fetchone():
                raise HTTPException(404, "Organisation introuvable.")
            if channel == "email":
                db.execute("INSERT OR IGNORE INTO outreach_contacts(prospect_id, email) VALUES (?, ?)",
                           (prospect_id, normalized))
                row = db.execute("SELECT id, prospect_id FROM outreach_contacts WHERE email = ?", (normalized,)).fetchone()
                if row["prospect_id"] == prospect_id:
                    db.execute("INSERT OR IGNORE INTO contact_details(contact_id, source_note) VALUES (?, ?)", (row["id"], note))
                else:
                    error = "Cette adresse est déjà liée à une autre organisation."
            else:
                db.execute("INSERT OR IGNORE INTO contact_phones(prospect_id, channel, phone, source_note) VALUES (?, ?, ?, ?)",
                           (prospect_id, channel, normalized, note))
                row = db.execute("SELECT prospect_id FROM contact_phones WHERE channel = ? AND phone = ?",
                                 (channel, normalized)).fetchone()
                if row["prospect_id"] != prospect_id:
                    error = "Ce numéro est déjà lié à une autre organisation pour ce canal."
        if error:
            return show(request, prospect_id, error)
        return RedirectResponse(f"/contacts?prospect={prospect_id}", status_code=303)

    @router.post("/contacts/channels")
    def channels(request: Request, token: str = Form(), sender_email: str = Form(default=""),
                 whatsapp_phone: str = Form(default="")):
        require_csrf(token)
        email = normalize_email(sender_email) if sender_email.strip() else ""
        number = normalize_phone(whatsapp_phone) if whatsapp_phone.strip() else ""
        if email is None or number is None:
            return show(request, error="Vérifiez l’adresse expéditrice ou le numéro international WhatsApp.")
        with store.connect() as db:
            db.execute("""
                INSERT INTO channel_settings(id, sender_email, whatsapp_phone) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET sender_email = excluded.sender_email, whatsapp_phone = excluded.whatsapp_phone
            """, (email, number))
        return RedirectResponse("/contacts#canaux", status_code=303)

    return router
