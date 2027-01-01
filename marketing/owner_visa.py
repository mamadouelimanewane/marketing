"""Autorisation personnelle et à usage unique des gestes de sortie du CRM."""

from datetime import datetime, timezone
import json
import re
import secrets

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse
from webauthn import (generate_authentication_options, generate_registration_options,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      UserVerificationRequirement)


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS owner_visa_credential (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        origin TEXT NOT NULL, credential_id TEXT NOT NULL, public_key TEXT NOT NULL,
        sign_count INTEGER NOT NULL, created_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS owner_visa_challenges (
        ticket TEXT PRIMARY KEY, challenge TEXT NOT NULL, origin TEXT NOT NULL,
        purpose TEXT NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER
    )""",
)
CONTRACT_SIGNATURE = "contract:record-signature"
RECEIPT_EXPORT = "billing:receipt-export"
REMINDER_EXPORT = "billing:reminder-export"
BILLING_EXPORT = "billing:accounting-export"
JOURNAL_EXPORT = "billing:journal-export"
BANK_MATCH = "billing:bank-match"
BANK_UNMATCH = "billing:bank-unmatch"
BOOKS_EXPORT = "billing:books-export"
CLOSE_MONTH = "billing:close-month"
REOPEN_MONTH = "billing:reopen-month"
CLOSURE_EXPORT = "billing:closure-export"
STATEMENTS_EXPORT = "billing:statements-export"
SUPPLIER_POST = "billing:supplier-post"
SUPPLIER_REVERSE = "billing:supplier-reverse"
SUPPLIER_PAYMENT = "billing:supplier-payment"
SUPPLIER_PAYMENT_REVERSE = "billing:supplier-payment-reverse"
SNAPSHOT_PURPOSES = {BILLING_EXPORT, JOURNAL_EXPORT, BOOKS_EXPORT, CLOSE_MONTH, CLOSURE_EXPORT, STATEMENTS_EXPORT}
PURPOSES = {"email:approve", "email:export", "gmail:send", "whatsapp:approve", "whatsapp:open",
            CONTRACT_SIGNATURE, RECEIPT_EXPORT, REMINDER_EXPORT, BANK_MATCH, BANK_UNMATCH, REOPEN_MONTH,
            SUPPLIER_POST, SUPPLIER_REVERSE, SUPPLIER_PAYMENT, SUPPLIER_PAYMENT_REVERSE}
SETUP = "register"
TTL = 120
REQUIRED = UserVerificationRequirement.REQUIRED
HEADERS = {"Cache-Control": "no-store"}


def now():
    return int(datetime.now(timezone.utc).timestamp())


def ensure_schema(db):
    for query in SCHEMA:
        db.execute(query)


def identity(request, store):
    host = request.url.hostname
    if not host or not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise HTTPException(400, "Adresse Torodo invalide.")
    scheme = "https" if store.path is None else request.url.scheme
    if scheme != "https" and not (scheme == "http" and host in {"localhost", "127.0.0.1"}):
        raise HTTPException(400, "Le visa personnel exige une connexion HTTPS.")
    port = request.url.port
    authority = host if port is None or (scheme, port) in {("https", 443), ("http", 80)} else f"{host}:{port}"
    return host, f"{scheme}://{authority}"


def scoped(action, opportunity, draft, version, sender="", *, snapshot=""):
    if action in SNAPSHOT_PURPOSES:
        if not re.fullmatch(r"[0-9a-f]{64}", snapshot):
            raise HTTPException(400, "Rouvrez le dossier avant de confirmer cette action.")
        return json.dumps([action, snapshot], separators=(",", ":"))
    if action not in PURPOSES or not all(0 < value < 10**12 for value in (opportunity, draft, version)):
        raise HTTPException(400, "Action de visa inconnue.")
    return json.dumps([action, opportunity, draft, version, sender if action == "gmail:send" else ""],
                      ensure_ascii=True, separators=(",", ":"))


def enrolled(db):
    return db.execute("SELECT * FROM owner_visa_credential WHERE id = 1").fetchone()


def require_ticket(db, ticket, assertion, origin, purpose, timestamp):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", ticket) or not 1 <= len(assertion) <= 16000:
        raise HTTPException(403, "Confirmez cette action avec la clé d’accès du propriétaire.")
    record = db.execute("""
        SELECT challenge FROM owner_visa_challenges
        WHERE ticket = ? AND origin = ? AND purpose = ? AND used_at IS NULL AND expires_at > ?
    """, (ticket, origin, purpose, timestamp)).fetchone()
    if not record:
        raise HTTPException(403, "Ce visa est expiré, déjà utilisé ou destiné à une autre action.")
    return base64url_to_bytes(record["challenge"])


def consume(db, ticket, timestamp):
    changed = db.execute("UPDATE owner_visa_challenges SET used_at = ? WHERE ticket = ? AND used_at IS NULL",
                         (timestamp, ticket))
    if changed.rowcount != 1:
        raise HTTPException(403, "Ce visa a déjà été utilisé.")


def require_visa(store, request, action, opportunity, draft, version, ticket, assertion, sender="", *, snapshot=""):
    rp, origin = identity(request, store)
    purpose = scoped(action, opportunity, draft, version, sender, snapshot=snapshot)
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        key = enrolled(db)
        if key is None or key["origin"] != origin:
            raise HTTPException(403, "Enregistrez la clé du propriétaire dans Visa d’envoi sur l’adresse principale de Torodo.")
        timestamp = now()
        challenge = require_ticket(db, ticket, assertion, origin, purpose, timestamp)
        try:
            result = verify_authentication_response(
                credential=assertion, expected_challenge=challenge, expected_rp_id=rp, expected_origin=origin,
                credential_public_key=base64url_to_bytes(key["public_key"]), credential_current_sign_count=key["sign_count"],
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, TypeError, KeyError) as error:
            raise HTTPException(403, "Le propriétaire doit confirmer le visa avec sa clé d’accès.") from error
        if bytes_to_base64url(result.credential_id) != key["credential_id"]:
            raise HTTPException(403, "Cette clé d’accès n’est pas celle du propriétaire.")
        consume(db, ticket, timestamp)
        db.execute("UPDATE owner_visa_credential SET sign_count = ? WHERE id = 1", (result.new_sign_count,))


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/visa")

    @router.get("")
    def settings(request: Request):
        _, origin = identity(request, store)
        with store.connect() as db:
            ensure_schema(db)
            key = enrolled(db)
        return render(request, "owner_visa.html", {"configured": key is not None,
                                                  "key_location": key["origin"] if key else origin,
                                                  "matching_origin": not key or key["origin"] == origin})

    @router.post("/challenge")
    def challenge(request: Request, token: str = Form(), action: str = Form(), opportunity: int = Form(0),
                  draft: int = Form(0), version: int = Form(0), sender: str = Form("", max_length=254),
                  snapshot: str = Form("", max_length=64)):
        require_csrf(token)
        rp, origin = identity(request, store)
        purpose = SETUP if action == SETUP else scoped(action, opportunity, draft, version, sender, snapshot=snapshot)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            key = enrolled(db)
            if purpose == SETUP:
                if key:
                    raise HTTPException(409, "Une clé du propriétaire est déjà enregistrée.")
                options = generate_registration_options(
                    rp_id=rp, rp_name="Torodo · Visa d’envoi", user_name="proprietaire-torodo",
                    user_display_name="Propriétaire de Torodo",
                    authenticator_selection=AuthenticatorSelectionCriteria(user_verification=REQUIRED),
                    timeout=60_000,
                )
            else:
                if key is None or key["origin"] != origin:
                    raise HTTPException(403, "Le propriétaire doit d’abord activer sa clé dans Visa d’envoi.")
                options = generate_authentication_options(
                    rp_id=rp, allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(key["credential_id"]))],
                    user_verification=REQUIRED, timeout=60_000,
                )
            timestamp = now()
            db.execute("DELETE FROM owner_visa_challenges WHERE expires_at <= ? AND used_at IS NULL", (timestamp,))
            ticket = secrets.token_urlsafe(24)
            db.execute("""
                INSERT INTO owner_visa_challenges(ticket, challenge, origin, purpose, expires_at)
                VALUES (?, ?, ?, ?, ?)
            """, (ticket, bytes_to_base64url(options.challenge), origin, purpose, timestamp + TTL))
        return JSONResponse({"ticket": ticket, "options": json.loads(options_to_json(options))}, headers=HEADERS)

    @router.post("/register")
    def register(request: Request, token: str = Form(), visa_ticket: str = Form(), visa_assertion: str = Form()):
        require_csrf(token)
        rp, origin = identity(request, store)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            if enrolled(db):
                raise HTTPException(409, "Une clé du propriétaire est déjà enregistrée.")
            timestamp = now()
            challenge = require_ticket(db, visa_ticket, visa_assertion, origin, SETUP, timestamp)
            try:
                result = verify_registration_response(
                    credential=visa_assertion, expected_challenge=challenge, expected_rp_id=rp, expected_origin=origin,
                    require_user_verification=True,
                )
            except (WebAuthnException, ValueError, TypeError, KeyError) as error:
                raise HTTPException(403, "La création de la clé d’accès n’a pas été confirmée.") from error
            db.execute("""
                INSERT INTO owner_visa_credential(id, origin, credential_id, public_key, sign_count, created_at)
                VALUES (1, ?, ?, ?, ?, ?)
            """, (origin, bytes_to_base64url(result.credential_id), bytes_to_base64url(result.credential_public_key),
                  result.sign_count, timestamp))
            consume(db, visa_ticket, timestamp)
        return JSONResponse({"activated": True}, headers=HEADERS)

    return router
