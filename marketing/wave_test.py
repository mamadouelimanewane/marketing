"""Simulateur privé du rapprochement Wave Checkout, sans réseau ni clé marchande."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import billing


BASE = "/paiements/wave-test"
Scenario = Literal["standard", "retard"]
SCENARIOS = {"standard": billing.WAVE_SAMPLE_KEY, "retard": billing.WAVE_OVERDUE_KEY}
COMPLETED = "checkout.session.completed"
FAILED = "checkout.session.payment_failed"
OUTCOMES = {"success": "Paiement confirmé", "failed": "Paiement refusé",
            "amount_mismatch": "Montant différent", "currency_mismatch": "Devise différente",
            "reference_mismatch": "Référence différente"}
SESSION_STATES = {"open": "À tester", "paid": "Rapprochée", "closed": "Annulée"}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS wave_test_sessions (
        id TEXT PRIMARY KEY,
        bill_id INTEGER NOT NULL REFERENCES billing_drafts(id),
        client_reference TEXT NOT NULL UNIQUE,
        amount INTEGER NOT NULL CHECK(amount > 0),
        currency TEXT NOT NULL CHECK(currency = 'XOF'),
        state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','paid','closed')),
        transaction_id TEXT UNIQUE,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS wave_open_session ON wave_test_sessions(bill_id) WHERE state = 'open'""",
    """CREATE TABLE IF NOT EXISTS wave_test_events (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES wave_test_sessions(id),
        event_type TEXT NOT NULL,
        payload TEXT NOT NULL,
        outcome TEXT NOT NULL,
        retries INTEGER NOT NULL DEFAULT 0,
        received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE INDEX IF NOT EXISTS wave_test_event_scope ON wave_test_events(session_id, received_at)""",
)


def ensure_schema(db):
    billing.ensure_schema(db)
    for statement in SCHEMA:
        db.execute(statement)


def signature_for(body, secret, timestamp):
    message = str(timestamp).encode("ascii") + body
    return hmac.digest(secret, message, "sha256").hex()


def read_signed_event(body, header, secret, now):
    if not 0 < len(body) <= 65536 or len(header) > 2048:
        raise HTTPException(400, "Notification de test invalide.")
    timestamps, signatures = [], []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamps.append(value)
        elif key == "v1" and re.fullmatch(r"[0-9a-f]{64}", value):
            signatures.append(value)
    if len(timestamps) != 1 or not re.fullmatch(r"[1-9][0-9]{0,11}", timestamps[0]):
        raise HTTPException(403, "Signature Wave de test invalide.")
    timestamp = int(timestamps[0])
    expected = signature_for(body, secret, timestamp)
    if abs(now - timestamp) > 300 or not any(hmac.compare_digest(expected, value) for value in signatures):
        raise HTTPException(403, "Signature Wave de test invalide ou expirée.")
    try:
        event = json.loads(body.decode("utf-8"))
        if (not isinstance(event, dict) or not isinstance(event.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", event["id"])
                or event.get("type") not in (COMPLETED, FAILED) or not isinstance(event.get("data"), dict)):
            raise ValueError
    except (ValueError, UnicodeError) as error:
        raise HTTPException(400, "Format de notification Wave invalide.") from error
    return event


def scenario_query(scenario):
    return "?scenario=retard" if scenario == "retard" else ""


def sample_bill(db, scenario):
    row = db.execute("SELECT id FROM billing_drafts WHERE source_key = ? AND mode = 'simulation'",
                     (SCENARIOS[scenario],)).fetchone()
    return billing.bill_for(db, row["id"]) if row else None


def require_sample(db, scenario):
    bill = sample_bill(db, scenario)
    if not bill or not bill["simulated_on"]:
        raise HTTPException(409, "Ouvrez d’abord le scénario Wave fictif.")
    return bill


def session_for(db, bill, session_id):
    session = db.execute("SELECT * FROM wave_test_sessions WHERE bill_id = ? AND id = ?",
                         (bill["id"], session_id)).fetchone()
    if not session:
        raise HTTPException(404, "Session Wave fictive introuvable.")
    return session


def payment_day(value):
    try:
        if not isinstance(value, str) or not value.endswith("Z"):
            return ""
        moment = datetime.fromisoformat(value)
        if moment > datetime.now(timezone.utc) + timedelta(minutes=5):
            return ""
    except ValueError:
        return ""
    return moment.date().isoformat()


def match_payment(db, event, session, bill):
    data = event["data"]
    if event["type"] == FAILED:
        return "Refus consigné" if data.get("payment_status") == "failed" else "État du paiement incohérent"
    if (data.get("checkout_status"), data.get("payment_status")) != ("complete", "succeeded"):
        return "État du paiement incohérent"
    if data.get("client_reference") != session["client_reference"]:
        return "Référence du dossier différente"
    if data.get("currency") != session["currency"] or data.get("currency") != bill["currency"]:
        return "Devise différente"
    if data.get("amount") != str(session["amount"]):
        return "Montant différent"
    transaction = data.get("transaction_id")
    received = payment_day(data.get("when_completed"))
    if (not isinstance(transaction, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", transaction)
            or not bill["planned_on"] <= received <= date.today().isoformat()):
        return "Transaction ou date manquante"
    existing = db.execute("SELECT id FROM wave_test_sessions WHERE transaction_id = ?", (transaction,)).fetchone()
    if existing:
        return "Transaction déjà rapprochée" if existing["id"] == session["id"] else "Transaction liée à une autre session"
    if session["state"] != "open":
        return "Session déjà traitée ou annulée"
    if session["amount"] > bill["balance"]:
        return "Le solde du dossier est insuffisant"
    db.execute("""
        INSERT INTO billing_simulated_receipts(bill_id, channel, reference, reference_key, amount, received_on, evidence)
        VALUES (?, 'mobile', ?, ?, ?, ?, 'Notification Wave Checkout simulée et vérifiée')
    """, (bill["id"], transaction, transaction.casefold(), session["amount"], received))
    db.execute("UPDATE wave_test_sessions SET state = 'paid', transaction_id = ? WHERE id = ?",
               (transaction, session["id"]))
    billing.bump_revision(db, bill["id"])
    return "Règlement rapproché"


def reconcile(db, body, header, secret, now, *, scenario="standard"):
    """Validate a signed event and apply it within the caller's transaction."""
    event = read_signed_event(body, header, secret, now)
    raw = body.decode("utf-8")
    session_key = event["data"].get("id")
    if not isinstance(session_key, str):
        raise HTTPException(400, "La notification ne désigne aucune session Wave.")
    bill = require_sample(db, scenario)
    session = session_for(db, bill, session_key)
    previous = db.execute("SELECT payload, outcome FROM wave_test_events WHERE id = ?", (event["id"],)).fetchone()
    if previous:
        if previous["payload"] != raw:
            raise HTTPException(409, "Cet identifiant désigne déjà une autre notification.")
        db.execute("UPDATE wave_test_events SET retries = retries + 1 WHERE id = ?", (event["id"],))
        return previous["outcome"]
    outcome = match_payment(db, event, session, bill)
    db.execute("""
        INSERT INTO wave_test_events(id, session_id, event_type, payload, outcome) VALUES (?, ?, ?, ?, ?)
    """, (event["id"], session["id"], event["type"], raw, outcome))
    return outcome


def simulated_event(session, outcome):
    data = {"id": session["id"], "amount": str(session["amount"]), "currency": "XOF",
            "payment_status": "succeeded", "checkout_status": "complete", "client_reference": session["client_reference"],
            "transaction_id": "TEST-" + session["id"], "when_completed": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if outcome == "failed":
        data.update(payment_status="failed", checkout_status="failed", last_payment_error={"code": "insufficient-funds"})
    elif outcome == "amount_mismatch":
        data["amount"] = str(session["amount"] + 1)
    elif outcome == "currency_mismatch":
        data["currency"] = "EUR"
    elif outcome == "reference_mismatch":
        data["client_reference"] = "AUTRE-DOSSIER-FICTIF"
    event = {"id": "EV_TEST_" + secrets.token_hex(10), "type": FAILED if outcome == "failed" else COMPLETED, "data": data}
    return json.dumps(event, separators=(",", ":")).encode("utf-8")


def dispatch(db, body, *, scenario="standard"):
    # Only the private simulator emits these notifications. No Wave server or wallet is contacted.
    secret, now = secrets.token_bytes(32), int(time.time())
    return reconcile(db, body, f"t={now},v1={signature_for(body, secret, now)}", secret, now, scenario=scenario)


def routes(store, render, require_csrf):
    router = APIRouter(prefix=BASE)

    @router.get("")
    def page(request: Request, scenario: Scenario = "standard"):
        with store.connect() as db:
            ensure_schema(db)
            bill = sample_bill(db, scenario)
            if bill:
                sessions = db.execute("""
                    SELECT * FROM wave_test_sessions WHERE bill_id = ? ORDER BY created_at DESC, id LIMIT 30
                """, (bill["id"],)).fetchall()
                events = db.execute("""
                    SELECT e.id, e.session_id, e.outcome, e.retries, e.received_at
                    FROM wave_test_events e JOIN wave_test_sessions s ON s.id = e.session_id
                    WHERE s.bill_id = ? ORDER BY e.received_at DESC, e.id LIMIT 30
                """, (bill["id"],)).fetchall()
            else:
                sessions, events = [], []
        return render(request, "wave_test.html", {"bill": bill, "sessions": sessions,
                      "events": events, "outcomes": OUTCOMES, "states": SESSION_STATES, "base": BASE,
                      "scenario": scenario, "query": scenario_query(scenario)})

    @router.post("")
    def start(token: str = Form(), scenario: Scenario = "standard"):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            if not sample_bill(db, scenario):
                product = db.execute("SELECT id FROM products WHERE name = 'Cabinet 360'").fetchone()
                if not product:
                    raise HTTPException(404, "Cabinet 360 n’est pas dans le portefeuille.")
                today = date.today()
                period = today if scenario == "standard" else today - timedelta(days=15)
                organization = "Cabinet fictif du Baobab · Wave"
                if scenario == "retard":
                    organization += " · Facture échue"
                lines = [{"label": "Abonnement mensuel · essai Wave", "cadence": "month", "quantity": 1, "unit_price": 60000}]
                db.execute("""
                    INSERT INTO billing_drafts(product_id, mode, source_key, organization, product_name, currency, cadence,
                        period_on, lines, subtotal, planned_on, due_on, tax_amount, tax_basis, note, simulated_on)
                    VALUES (?, 'simulation', ?, ?, 'Cabinet 360', 'XOF', 'month',
                        ?, ?, 60000, ?, ?, 0, 'Hypothèse du scénario', 'Simulation Wave hors ligne', CURRENT_TIMESTAMP)
                """, (product["id"], SCENARIOS[scenario], organization, period.isoformat(), json.dumps(lines, ensure_ascii=False),
                      period.isoformat(), (period + timedelta(days=14)).isoformat()))
        return RedirectResponse(BASE + scenario_query(scenario), status_code=303)

    @router.post("/sessions")
    def create_session(token: str = Form(), amount: str = Form(), scenario: Scenario = "standard"):
        require_csrf(token)
        amount = billing.money(amount, positive=True)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = require_sample(db, scenario)
            if amount > bill["balance"]:
                raise HTTPException(409, "Le montant dépasse le reste dû fictif.")
            open_session = db.execute("SELECT amount FROM wave_test_sessions WHERE bill_id = ? AND state = 'open'",
                                      (bill["id"],)).fetchone()
            if open_session and amount != open_session["amount"]:
                raise HTTPException(409, "Terminez ou annulez la session de test déjà ouverte.")
            if not open_session:
                db.execute("INSERT INTO wave_test_sessions(id, bill_id, client_reference, amount, currency) VALUES (?, ?, ?, ?, 'XOF')",
                           ("cos-test-" + secrets.token_hex(8), bill["id"], f"torodo-test-{bill['id']}-{secrets.token_hex(8)}", amount))
        return RedirectResponse(BASE + scenario_query(scenario), status_code=303)

    @router.post("/sessions/{session_id}/notification")
    def notify(session_id: str, token: str = Form(), outcome: str = Form(), scenario: Scenario = "standard"):
        require_csrf(token)
        if outcome not in OUTCOMES:
            raise HTTPException(400, "Choisissez un événement Wave fictif.")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            session = session_for(db, require_sample(db, scenario), session_id)
            if session["state"] != "open":
                raise HTTPException(409, "La session fictive est déjà traitée.")
            dispatch(db, simulated_event(session, outcome), scenario=scenario)
        return RedirectResponse(BASE + scenario_query(scenario), status_code=303)

    @router.post("/sessions/{session_id}/annuler")
    def cancel(session_id: str, token: str = Form(), scenario: Scenario = "standard"):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            session = session_for(db, require_sample(db, scenario), session_id)
            if session["state"] == "open":
                db.execute("UPDATE wave_test_sessions SET state = 'closed' WHERE id = ?", (session_id,))
        return RedirectResponse(BASE + scenario_query(scenario), status_code=303)

    @router.post("/evenements/{event_id}/rejouer")
    def replay(event_id: str, token: str = Form(), scenario: Scenario = "standard"):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            bill = require_sample(db, scenario)
            result = db.execute("""
                SELECT e.payload FROM wave_test_events e JOIN wave_test_sessions s ON s.id = e.session_id
                WHERE e.id = ? AND s.bill_id = ?
            """, (event_id, bill["id"])).fetchone()
            if not result:
                raise HTTPException(404, "Notification Wave fictive introuvable.")
            dispatch(db, result["payload"].encode("utf-8"), scenario=scenario)
        return RedirectResponse(BASE + scenario_query(scenario), status_code=303)

    return router
