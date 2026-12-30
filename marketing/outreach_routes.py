from datetime import date
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from .crm_storage import CLOSED
from .gmail_transport import connected_sender
from . import owner_visa
from .outreach_copy import KINDS, PERMISSION_TYPES, normalize_email
from .outreach_storage import QUEUE_STATES, OutreachProblem, OutreachStorage
from .source_catalogue import SIGNALS


def parse_date(text):
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError
        return date.fromisoformat(text)
    except ValueError as error:
        raise OutreachProblem("Indiquez une date valide.") from error


def text_field(text, limit):
    clean = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean or len(clean) > limit or "\x00" in clean:
        raise OutreachProblem(f"Renseignez un texte de 1 à {limit} caractères.")
    return clean


def routes(store, render, require_csrf):
    router = APIRouter()
    outreach = OutreachStorage(store)

    def location(opportunity_id, draft_id=None):
        workspace = f"/crm/{opportunity_id}/outreach"
        return workspace if draft_id is None else f"{workspace}/{draft_id}"

    def redirect(opportunity_id, draft_id=None):
        return RedirectResponse(location(opportunity_id, draft_id), status_code=303)

    def workspace_view(request, opportunity_id, error=None, status=200):
        workspace = outreach.workspace(opportunity_id)
        if workspace is None:
            raise HTTPException(404, "Opportunité introuvable.")
        context, contacts, observations, capacities, drafts = workspace
        return render(request, "outreach.html", {
            "context": context, "contacts": contacts, "observations": observations, "capacities": capacities,
            "drafts": drafts, "kinds": KINDS, "permission_types": PERMISSION_TYPES, "signals": SIGNALS,
            "closed": context["stage"] in CLOSED, "today": date.today().isoformat(), "error": error,
        }, status)

    def draft_view(request, opportunity_id, draft_id, error=None, status=200, entered=None,
                   permission_fields=None, permission_saved=False):
        workspace = outreach.workspace(opportunity_id)
        detail = outreach.detail(opportunity_id, draft_id)
        if workspace is None or detail is None:
            raise HTTPException(404, "Brouillon introuvable.")
        context, contacts, observations, capacities, _ = workspace
        version, review, contact, observation, history, issue, approved = detail
        with store.connect() as db:
            gmail_sender = connected_sender(db)
            gmail_attempt = db.execute("""
                SELECT state, message_id FROM gmail_attempts WHERE draft_id = ? ORDER BY id DESC LIMIT 1
            """, (draft_id,)).fetchone()
        return render(request, "outreach_draft.html", {
            "context": context, "contacts": contacts, "observations": observations, "capacities": capacities,
            "version": version, "review": review, "contact": contact, "observation": observation, "history": history,
            "issue": issue, "approved": approved and issue is None, "entered": entered or version,
            "signals": SIGNALS, "kind": KINDS[version["kind"]], "permission_types": PERMISSION_TYPES,
            "closed": context["stage"] in CLOSED, "error": error, "gmail_sender": gmail_sender,
            "gmail_attempt": gmail_attempt, "today": date.today().isoformat(),
            "permission_fields": permission_fields, "permission_saved": permission_saved,
        }, status)

    @router.get("/campaigns")
    def queue(request: Request, product: int = 0, page: int = 1, state: str = "all"):
        if product < 0 or not 1 <= page <= 100000 or state not in QUEUE_STATES:
            raise HTTPException(400, "Filtre invalide.")
        drafts, more = outreach.queue(product, page, state)
        return render(request, "campaigns.html", {
            "drafts": drafts, "products": store.catalogue(), "selected_product": product,
            "kinds": KINDS, "page": page, "more": more, "state": state, "queue_states": QUEUE_STATES,
        })

    @router.get("/crm/{opportunity_id}/outreach")
    def workspace(request: Request, opportunity_id: int):
        return workspace_view(request, opportunity_id)

    @router.post("/crm/{opportunity_id}/outreach/permissions")
    def permission(request: Request, opportunity_id: int, token: str = Form(), email: str = Form(),
                   kind: str = Form(), recorded_on: str = Form(), basis: str = Form(), expires_on: str = Form(default=""),
                   draft_id: int = Form(default=0)):
        require_csrf(token)
        if draft_id and outreach.detail(opportunity_id, draft_id) is None:
            raise HTTPException(404, "Brouillon introuvable.")
        try:
            address = normalize_email(email)
            if address is None or kind not in PERMISSION_TYPES:
                raise OutreachProblem("Vérifiez l’adresse professionnelle et le type d’autorisation.")
            recorded = parse_date(recorded_on)
            expiry = parse_date(expires_on) if expires_on else None
            if recorded > date.today() or (expiry and expiry < recorded):
                raise OutreachProblem("La date du justificatif et l’expiration doivent être cohérentes.")
            outreach.permission(opportunity_id, address, kind, recorded.isoformat(),
                                expiry.isoformat() if expiry else None, text_field(basis, 600))
        except OutreachProblem as error:
            if draft_id:
                return draft_view(request, opportunity_id, draft_id, str(error), 400, permission_fields={
                    "email": email[:254], "kind": kind, "recorded_on": recorded_on[:10],
                    "expires_on": expires_on[:10], "basis": basis[:600],
                })
            return workspace_view(request, opportunity_id, str(error), 400)
        if draft_id:
            return RedirectResponse(location(opportunity_id, draft_id) + "?permission_saved=true", status_code=303)
        return redirect(opportunity_id)

    @router.post("/crm/{opportunity_id}/outreach/oppositions")
    def oppose(request: Request, opportunity_id: int, token: str = Form(), email: str = Form(), reason: str = Form()):
        require_csrf(token)
        try:
            address = normalize_email(email)
            if address is None:
                raise OutreachProblem("Vérifiez l’adresse visée par l’opposition.")
            outreach.oppose(opportunity_id, address, text_field(reason, 600))
        except OutreachProblem as error:
            return workspace_view(request, opportunity_id, str(error), 400)
        return redirect(opportunity_id)

    @router.post("/crm/{opportunity_id}/outreach/drafts")
    def generate(request: Request, opportunity_id: int, token: str = Form(), kind: str = Form(),
                 observation_id: int = Form(), capability_id: int = Form(default=0), contact_id: int = Form(default=0)):
        require_csrf(token)
        try:
            if kind not in KINDS or observation_id < 1 or min(capability_id, contact_id) < 0:
                raise OutreachProblem("Choisissez le type de brouillon et la preuve à utiliser.")
            draft_id = outreach.generate(opportunity_id, kind, contact_id or None, observation_id, capability_id or None)
        except OutreachProblem as error:
            return workspace_view(request, opportunity_id, str(error), 400)
        return redirect(opportunity_id, draft_id)

    @router.get("/crm/{opportunity_id}/outreach/{draft_id}")
    def draft(request: Request, opportunity_id: int, draft_id: int, permission_saved: bool = False):
        return draft_view(request, opportunity_id, draft_id, permission_saved=permission_saved)

    @router.post("/crm/{opportunity_id}/outreach/{draft_id}/edit")
    def edit(request: Request, opportunity_id: int, draft_id: int, token: str = Form(), version_id: int = Form(),
             subject: str = Form(), body: str = Form(), observation_id: int = Form(),
             capability_id: int = Form(default=0), contact_id: int = Form(default=0)):
        require_csrf(token)
        try:
            checked_subject = text_field(subject, 160)
            if "\n" in checked_subject or observation_id < 1 or min(capability_id, contact_id) < 0:
                raise OutreachProblem("Renseignez l’objet sur une ligne et choisissez une preuve du prospect.")
            outreach.edit(opportunity_id, draft_id, version_id, contact_id or None, observation_id,
                          capability_id or None, checked_subject, text_field(body, 6000))
        except OutreachProblem as error:
            return draft_view(request, opportunity_id, draft_id, str(error), 400, entered={
                "id": version_id, "contact_id": contact_id, "observation_id": observation_id,
                "capability_id": capability_id, "subject": subject[:240], "body": body[:6500],
            })
        return redirect(opportunity_id, draft_id)

    @router.post("/crm/{opportunity_id}/outreach/{draft_id}/review")
    def review(request: Request, opportunity_id: int, draft_id: int, token: str = Form(), version_id: int = Form(),
               action: str = Form(), attest: bool = Form(default=False),
               visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        if action not in {"approve", "revoke", "export", "sent"}:
            raise HTTPException(400, "Action inconnue.")
        if action in {"approve", "sent"} and not attest:
            return draft_view(request, opportunity_id, draft_id, "Confirmez explicitement cette action.", 400)
        if action in {"approve", "export"}:
            owner_visa.require_visa(store, request, "email:" + action, opportunity_id, draft_id, version_id,
                                    visa_ticket, visa_assertion)
        try:
            message = outreach.review_action(opportunity_id, draft_id, version_id, action)
        except OutreachProblem as error:
            return draft_view(request, opportunity_id, draft_id, str(error), 409)
        if message:
            recipient, subject, body = message
            return PlainTextResponse(f"À : {recipient}\r\nObjet : {subject}\r\n\r\n{body}\r\n", headers={
                "Content-Disposition": f'attachment; filename="campagne-{draft_id}-v{version_id}.txt"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            })
        return redirect(opportunity_id, draft_id)

    return router
