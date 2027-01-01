"""Préparation des brouillons récurrents à partir des abonnements actifs."""
from datetime import date

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import billing, sales_cycle_store as cycle
from .crm_storage import activity
from .sales_cycle import contract_for, subscription_for


SCHEMA = """
CREATE TABLE IF NOT EXISTS billing_recurrences (
    subscription_id INTEGER PRIMARY KEY REFERENCES customer_subscriptions(id),
    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    payment_days INTEGER NOT NULL CHECK(payment_days BETWEEN 0 AND 90),
    next_number INTEGER NOT NULL CHECK(next_number >= 0),
    next_on TEXT,
    revision INTEGER NOT NULL DEFAULT 1
)
"""
BATCH_SIZE = 25


def ensure_schema(db):
    billing.ensure_schema(db)
    db.execute(SCHEMA)


def first_period_at_or_after(subscription, bound):
    """Return the anchored month/year and its date, including the initial period."""
    start = date.fromisoformat(subscription["starts_on"])
    earliest = date.fromisoformat(bound)
    if start >= earliest:
        return 0, start.isoformat()
    months = (earliest.year - start.year) * 12 + earliest.month - start.month
    width = 12 if subscription["cadence"] == "year" else 1
    number = months // width
    due = cycle.renewal_on(start.isoformat(), subscription["cadence"], number, subscription["ends_on"])
    if due and due < bound:
        number += 1
        due = cycle.renewal_on(start.isoformat(), subscription["cadence"], number, subscription["ends_on"])
    return number, due


def setup_for(db, subscription_id):
    row = db.execute("SELECT * FROM billing_recurrences WHERE subscription_id = ?", (subscription_id,)).fetchone()
    return row if row else {"enabled": 0, "payment_days": 30, "revision": 0, "next_on": None}


def prepare_due_drafts(store, *, today=None, subscription_id=0):
    current_day = (today or date.today()).isoformat()
    created = 0
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        due = db.execute("""
            SELECT r.subscription_id, r.payment_days, r.next_number, r.next_on, r.revision,
                   COALESCE((SELECT MAX(substr(e.created_at, 1, 10)) FROM subscription_events e
                             WHERE e.subscription_id = s.id AND e.action = 'resume'), '') AS resumed_on
            FROM billing_recurrences r JOIN customer_subscriptions s ON s.id = r.subscription_id
            JOIN customer_contracts c ON c.id = s.contract_id
            WHERE r.enabled = 1 AND s.status = 'active' AND c.signature_on IS NOT NULL
                AND r.next_on <= ? AND (c.ends_on = '' OR r.next_on <= c.ends_on)
                AND (? = 0 OR s.id = ?)
            ORDER BY r.next_on, s.id LIMIT ?
        """, (current_day, subscription_id, subscription_id, BATCH_SIZE)).fetchall()
        for setting in due:
            current = subscription_for(db, setting["subscription_id"])
            number, period = setting["next_number"], setting["next_on"]
            if setting["resumed_on"] and period < setting["resumed_on"]:
                number, period = first_period_at_or_after(current, setting["resumed_on"])
            if period and period <= current_day:
                existing = db.execute("SELECT 1 FROM billing_drafts WHERE source_key = ?",
                                      (billing.recurring_source(current["id"], period),)).fetchone()
                contract = contract_for(db, current["contract_id"])
                billing.prepare_draft(db, contract, current["cadence"], period, current,
                                      planned_on=date.fromisoformat(period), payment_days=setting["payment_days"])
                created += int(existing is None)
                number += 1
                period = cycle.renewal_on(current["starts_on"], current["cadence"], number, current["ends_on"])
            db.execute("""
                UPDATE billing_recurrences SET next_number = ?, next_on = ?, revision = revision + 1
                WHERE subscription_id = ?
            """, (number, period, current["id"]))
    return created


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/abonnements/{subscription_id}/recurrence")

    @router.get("")
    def settings(request: Request, subscription_id: int, prepared: int | None = None):
        with store.connect() as db:
            ensure_schema(db)
            current = subscription_for(db, subscription_id)
            settings = setup_for(db, subscription_id)
        return render(request, "billing_recurring.html", {
            "current": current, "settings": settings, "cadences": billing.CADENCES,
            "states": cycle.SUBSCRIPTION_STATUSES, "prepared": prepared,
        })

    @router.post("")
    def save(subscription_id: int, token: str = Form(), revision: int = Form(ge=0),
             enabled: bool = Form(False), payment_days: int = Form(ge=0, le=90)):
        require_csrf(token)
        today = date.today().isoformat()
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = subscription_for(db, subscription_id)
            settings = setup_for(db, subscription_id)
            if revision != settings["revision"]:
                raise HTTPException(409, "La planification a changé. Rechargez la page avant de modifier les paramètres.")
            if enabled and current["status"] != "active":
                raise HTTPException(409, "L’abonnement doit être actif pour activer la préparation récurrente.")
            if not settings["revision"] or (bool(settings["enabled"]), settings["payment_days"]) != (enabled, payment_days):
                if enabled and settings["enabled"]:
                    number, due = settings["next_number"], settings["next_on"]
                elif enabled:
                    number, due = first_period_at_or_after(current, today)
                    if not due:
                        raise HTTPException(409, "Il ne reste aucune période à préparer dans ce contrat.")
                else:
                    number, due = 0, None
                db.execute("""
                    INSERT INTO billing_recurrences(subscription_id, enabled, payment_days, next_number, next_on)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(subscription_id) DO UPDATE SET
                        enabled = excluded.enabled, payment_days = excluded.payment_days,
                        next_number = excluded.next_number, next_on = excluded.next_on,
                        revision = billing_recurrences.revision + 1
                """, (subscription_id, int(enabled), payment_days, number, due))
                activity(db, current["opportunity_id"], "Préparation récurrente mise à jour",
                         f"Échéance à {payment_days} jour(s)" if enabled else "Planification désactivée")
        return RedirectResponse(f"/abonnements/{subscription_id}/recurrence", status_code=303)

    @router.post("/preparer")
    def prepare(subscription_id: int, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            subscription_for(db, subscription_id)
        count = prepare_due_drafts(store, subscription_id=subscription_id)
        return RedirectResponse(f"/abonnements/{subscription_id}/recurrence?prepared={count}", status_code=303)

    return router
