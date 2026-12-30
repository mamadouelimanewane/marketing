from base64 import urlsafe_b64encode
from hashlib import sha256
import os
import re
import secrets
from time import time
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import gmail_transport as gmail
from . import owner_visa
from .crm_storage import activity
from .directory import normalize_phone
from .demo_routes import format_time, guest_origin
from .outreach_copy import normalize_email
from .outreach_storage import (OutreachProblem, OutreachStorage, active_review, contact_for, gmail_pending,
                               last_review, pending_issue, record_send, require_context)


def approved_message(db, opportunity_id, draft_id, version_id, sender):
    context = require_context(db, opportunity_id)
    version = OutreachStorage.require_version(db, draft_id, opportunity_id, version_id)
    contact = contact_for(db, context, version["contact_id"])
    review = last_review(db, version["id"])
    issue = pending_issue(db, context, version, contact)
    if issue:
        raise OutreachProblem(issue)
    if not active_review(review, contact):
        raise OutreachProblem("Validez la version exacte avant chaque envoi Gmail.")
    if gmail.connected_sender(db) != sender:
        raise OutreachProblem("Le compte Gmail expéditeur a changé ou n’est pas connecté.")
    return context, version, contact, review


def send_approved(store, opportunity_id, draft_id, version_id, sender, *, request, ticket, assertion):
    with store.connect() as db:
        approved_message(db, opportunity_id, draft_id, version_id, sender)
    owner_visa.require_visa(store, request, "gmail:send", opportunity_id, draft_id, version_id, ticket, assertion, sender)
    token = gmail.access_token(store, sender)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _, _, _, review = approved_message(db, opportunity_id, draft_id, version_id, sender)
        if gmail_pending(db, draft_id):
            raise OutreachProblem("Un envoi existe déjà ou doit être vérifié dans Gmail.")
        attempt = db.execute("""
            INSERT INTO gmail_attempts(draft_id, review_id, sender, state) VALUES (?, ?, ?, 'pending')
        """, (draft_id, review["id"], sender)).lastrowid
    failure = None
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            context, version, contact, current = approved_message(db, opportunity_id, draft_id, version_id, sender)
            if current["id"] != review["id"]:
                raise OutreachProblem("La validation a changé. Vérifiez le brouillon.")
            identifier = gmail.send_message(token, sender, contact["email"], version["subject"], version["body"])
        except (OutreachProblem, gmail.ProviderProblem) as error:
            uncertain = isinstance(error, gmail.ProviderProblem) and error.uncertain
            db.execute("UPDATE gmail_attempts SET state = ? WHERE id = ?",
                       ("uncertain" if uncertain else "rejected", attempt))
            failure = "Vérifiez les messages envoyés dans Gmail avant de réessayer." if uncertain else str(error)
        else:
            db.execute("UPDATE gmail_attempts SET state = 'sent', message_id = ? WHERE id = ?", (identifier, attempt))
            record_send(db, context, version, current, "Gmail")
    if failure:
        raise OutreachProblem(failure)


def routes(store, render, require_csrf):
    router = APIRouter()

    def view(request, error=None, note=None, status=200):
        with store.connect() as db:
            settings = gmail.sender_settings(db)
            sender = gmail.connected_sender(db)
            whatsapp = db.execute("SELECT * FROM whatsapp_setup WHERE id = 1").fetchone()
            worker = db.execute("SELECT * FROM worker_status WHERE id = 1").fetchone()
        return render(request, "integrations.html", {
            "sender": sender, "settings": settings, "client": bool(gmail.client_config(store)),
            "whatsapp": whatsapp, "whatsapp_token": bool(os.environ.get("MARKETING_WHATSAPP_TOKEN")),
            "worker": worker, "format_time": format_time,
            "guest_url": None if store.path is None and not os.environ.get("MARKETING_GUEST_BASE_URL") else guest_origin()[0],
            "error": error, "note": note,
        }, status, form_action="'self' https://accounts.google.com")

    @router.get("/integrations")
    def settings(request: Request):
        return view(request)

    @router.post("/integrations/whatsapp/number")
    def whatsapp_number(request: Request, token: str = Form(), number: str = Form()):
        require_csrf(token)
        phone = normalize_phone(number)
        if phone is None:
            return view(request, error="Renseignez le numéro WhatsApp Business au format international.", status=400)
        with store.connect() as db:
            db.execute("""
                INSERT INTO channel_settings(id, sender_email, whatsapp_phone) VALUES (1, '', ?)
                ON CONFLICT(id) DO UPDATE SET whatsapp_phone = excluded.whatsapp_phone
            """, (phone,))
        return RedirectResponse("/integrations#whatsapp", status_code=303)

    @router.post("/integrations/gmail/connect")
    def connect(request: Request, token: str = Form()):
        require_csrf(token)
        client = gmail.client_config(store)
        with store.connect() as db:
            settings = gmail.sender_settings(db)
        if not client or not settings or not settings["sender_email"]:
            return view(request, error="Ajoutez le fichier client OAuth de l’application et confirmez l’expéditeur.", status=400)
        oauth_state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        now = int(time())
        with store.connect() as db:
            db.execute("DELETE FROM gmail_oauth_pending WHERE expires_at <= ?", (now,))
            db.execute("""
                INSERT INTO gmail_oauth_pending(state, expires_at, verifier, sender_email, client_id)
                VALUES (?, ?, ?, ?, ?)
            """, (oauth_state, now + 600, verifier, settings["sender_email"], client["client_id"]))
        query = urlencode({
            "client_id": client["client_id"], "redirect_uri": gmail.callback_uri(store), "response_type": "code",
            "scope": f"openid email {gmail.SEND_SCOPE}", "access_type": "offline", "prompt": "consent",
            "state": oauth_state, "code_challenge": challenge, "code_challenge_method": "S256",
            "login_hint": settings["sender_email"],
        })
        return RedirectResponse(f"{gmail.AUTH_URL}?{query}", status_code=303, headers={"Cache-Control": "no-store"})

    @router.get("/integrations/gmail/callback")
    def callback(request: Request, code: str = "", state: str = ""):
        if not state or len(state) > 64:
            return view(request, error="Autorisation Google absente ou expirée. Relancez la connexion.", status=400)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT * FROM gmail_oauth_pending WHERE state = ?", (state,)).fetchone()
            db.execute("DELETE FROM gmail_oauth_pending WHERE state = ?", (state,))
        client = gmail.client_config(store)
        if (not attempt or int(time()) >= attempt["expires_at"] or not code or not client
                or client["client_id"] != attempt["client_id"]):
            return view(request, error="Autorisation Google absente ou expirée. Relancez la connexion.", status=400)
        expected = attempt["sender_email"]
        try:
            credentials = gmail.provider_json(gmail.TOKEN_URL, data={
                **client, "code": code, "code_verifier": attempt["verifier"], "redirect_uri": gmail.callback_uri(store),
                "grant_type": "authorization_code",
            }, form=True)
            if not credentials.get("refresh_token") or gmail.SEND_SCOPE not in credentials.get("scope", "").split():
                raise gmail.ProviderProblem("Google n’a pas accordé l’autorisation d’envoi Gmail hors connexion.")
            identity = gmail.provider_json(gmail.PROFILE_URL, credentials.get("access_token"))
            if normalize_email(identity.get("email", "")) != expected or identity.get("email_verified") is not True:
                raise gmail.ProviderProblem("Le compte Google doit correspondre à l’expéditeur déclaré.")
            gmail.save_credential(store, expected, credentials["refresh_token"])
        except (OSError, gmail.ProviderProblem) as error:
            message = str(error) if isinstance(error, gmail.ProviderProblem) else "Protection du jeton Gmail indisponible."
            return view(request, error=message, status=400)
        return RedirectResponse("/integrations", status_code=303, headers={"Cache-Control": "no-store"})

    @router.post("/integrations/gmail/verify")
    def verify_gmail(request: Request, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            sender = gmail.connected_sender(db)
        if not sender:
            return view(request, error="Autorisez Gmail avant de vérifier la connexion.", status=409)
        try:
            identity = gmail.provider_json(gmail.PROFILE_URL, gmail.access_token(store, sender))
            if normalize_email(identity.get("email", "")) != sender or identity.get("email_verified") is not True:
                raise gmail.ProviderProblem("Google n’a pas confirmé l’identité de l’expéditeur.")
        except gmail.ProviderProblem as error:
            return view(request, error=str(error), status=409)
        return view(request, note="Accès Gmail renouvelé et expéditeur vérifié. Aucun courriel envoyé.")

    @router.post("/integrations/gmail/send")
    def send(request: Request, token: str = Form(), opportunity_id: int = Form(), draft_id: int = Form(),
             version_id: int = Form(), sender: str = Form(), attest: bool = Form(default=False),
             visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        if not attest:
            raise HTTPException(400, "Confirmez l’envoi de ce texte exact à ce destinataire.")
        try:
            send_approved(store, opportunity_id, draft_id, version_id, sender,
                          request=request, ticket=visa_ticket, assertion=visa_assertion)
        except (OutreachProblem, gmail.ProviderProblem) as error:
            return view(request, error=str(error), status=409)
        return RedirectResponse(f"/crm/{opportunity_id}/outreach/{draft_id}", status_code=303)

    @router.post("/integrations/whatsapp")
    def whatsapp(request: Request, token: str = Form(), business_id: str = Form(),
                 phone_id: str = Form(), graph_version: str = Form(), action: str = Form()):
        require_csrf(token)
        if (not re.fullmatch(r"\d{5,32}", business_id) or not re.fullmatch(r"\d{5,32}", phone_id)
                or not re.fullmatch(r"v[1-9]\d{0,2}\.\d", graph_version)
                or action not in {"save", "verify"}):
            return view(request, error="Renseignez les identifiants Meta et la version Graph.", status=400)
        with store.connect() as db:
            db.execute("""
                INSERT INTO whatsapp_setup(id, business_id, phone_id, graph_version) VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET business_id = excluded.business_id, phone_id = excluded.phone_id,
                    graph_version = excluded.graph_version, verified_number = NULL, verified_at = NULL
                WHERE whatsapp_setup.business_id <> excluded.business_id OR whatsapp_setup.phone_id <> excluded.phone_id
                    OR whatsapp_setup.graph_version <> excluded.graph_version
            """, (business_id, phone_id, graph_version))
            settings = gmail.sender_settings(db)
        if action == "save":
            return RedirectResponse("/integrations", status_code=303)
        provider_token = os.environ.get("MARKETING_WHATSAPP_TOKEN")
        if not provider_token or not settings or not settings["whatsapp_phone"]:
            return view(request, error="Le numéro déclaré et le jeton du compte Meta sont nécessaires.", status=400)
        try:
            records = gmail.provider_json(
                f"https://graph.facebook.com/{graph_version}/{business_id}/phone_numbers"
                "?fields=id,display_phone_number&limit=50", provider_token,
            )
            phone = next((item for item in records.get("data", []) if item.get("id") == phone_id), {})
            display = str(phone.get("display_phone_number") or "").strip()
            verified = normalize_phone(display if display.startswith("+") else "+" + display)
            if verified != settings["whatsapp_phone"]:
                raise gmail.ProviderProblem("Meta ne confirme pas ce numéro dans le compte Business indiqué.")
        except gmail.ProviderProblem as error:
            return view(request, error=str(error), status=409)
        with store.connect() as db:
            db.execute("""
                UPDATE whatsapp_setup SET verified_at = CURRENT_TIMESTAMP, verified_number = ?
                WHERE id = 1 AND business_id = ? AND phone_id = ? AND graph_version = ?
                    AND EXISTS (SELECT 1 FROM channel_settings WHERE id = 1 AND whatsapp_phone = ?)
            """, (verified, business_id, phone_id, graph_version, verified))
        return view(request, note="Le numéro professionnel a été vérifié auprès de Meta.")

    return router
