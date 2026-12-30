from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .crm_storage import CLOSED, active_capacities
from .outreach_copy import KINDS
from .outreach_routes import parse_date, text_field
from .outreach_storage import OutreachProblem, context_row, observation_row
from .whatsapp_storage import CURRENT, WhatsAppStorage, approved, contacts_for, current, initialize, issue, sender_number
from . import owner_visa


def routes(store, render, require_csrf):
    def prepare_schema():
        initialize(store)

    router = APIRouter(prefix="/crm/{opportunity_id}/whatsapp", dependencies=[Depends(prepare_schema)])
    whatsapp = WhatsAppStorage(store)

    def location(opportunity_id, draft_id=None):
        root = f"/crm/{opportunity_id}/whatsapp"
        return root if draft_id is None else f"{root}/{draft_id}"

    def redirect(opportunity_id, draft_id=None):
        return RedirectResponse(location(opportunity_id, draft_id), status_code=303)

    def view(request, opportunity_id, draft_id=None, *, error=None, status=200, entered=None):
        with store.connect() as db:
            context = context_row(db, opportunity_id)
            if context is None:
                raise HTTPException(404, "Opportunité introuvable.")
            contacts = contacts_for(db, context)
            observations = db.execute("""
                SELECT id, fact FROM prospect_observations WHERE prospect_id = ? ORDER BY last_seen DESC, id DESC
            """, (context["prospect_id"],)).fetchall()
            capacities = active_capacities(db, context["product_id"])
            sender = sender_number(db)
            data = {
                "context": context, "sender": sender, "closed": context["stage"] in CLOSED, "kinds": KINDS,
                "today": date.today().isoformat(), "error": error, "workspace": location(opportunity_id),
                "contacts": contacts, "observations": observations, "capacities": capacities,
            }
            if draft_id is None:
                data["drafts"] = db.execute(CURRENT + " WHERE d.opportunity_id = ? ORDER BY d.id DESC",
                                            (opportunity_id,)).fetchall()
                return render(request, "whatsapp_workspace.html", data, status)
            try:
                version = current(db, context, draft_id)
            except OutreachProblem as exc:
                raise HTTPException(404, str(exc)) from exc
            contact = next((row for row in contacts if row["id"] == version["contact_id"]), None)
            problem = issue(db, context, version, contact, sender)
            data.update({
                "draft": location(opportunity_id, draft_id), "version": version, "entered": entered or version,
                "contact": contact, "observation": observation_row(db, context, version["observation_id"]),
                "issue": problem, "approved": not problem and approved(version, contact, sender),
            })
        return render(request, "whatsapp_draft.html", data, status)

    @router.get("")
    def workspace(request: Request, opportunity_id: int):
        return view(request, opportunity_id)

    @router.post("/permissions")
    def permission(request: Request, opportunity_id: int, token: str = Form(), contact_id: int = Form(gt=0),
                   recorded_on: str = Form(), basis: str = Form(), expires_on: str = Form(""), attest: bool = Form(False)):
        require_csrf(token)
        try:
            if not attest:
                raise OutreachProblem("Confirmez que le destinataire a fourni son numéro et accepté cet échange WhatsApp.")
            recorded = parse_date(recorded_on)
            expiry = parse_date(expires_on) if expires_on else None
            if recorded > date.today() or (expiry and expiry < recorded):
                raise OutreachProblem("Vérifiez la date de l’accord et son expiration.")
            whatsapp.permission(opportunity_id, contact_id, recorded.isoformat(), expiry.isoformat() if expiry else None,
                                text_field(basis, 600))
        except OutreachProblem as error:
            return view(request, opportunity_id, error=str(error), status=400)
        return redirect(opportunity_id)

    @router.post("/oppositions")
    def oppose(request: Request, opportunity_id: int, token: str = Form(), contact_id: int = Form(gt=0), reason: str = Form()):
        require_csrf(token)
        try:
            whatsapp.oppose(opportunity_id, contact_id, text_field(reason, 600))
        except OutreachProblem as error:
            return view(request, opportunity_id, error=str(error), status=400)
        return redirect(opportunity_id)

    @router.post("/drafts")
    def generate(request: Request, opportunity_id: int, token: str = Form(), kind: str = Form(),
                 observation_id: int = Form(gt=0), capability_id: int = Form(0, ge=0), contact_id: int = Form(0, ge=0)):
        require_csrf(token)
        try:
            if kind not in KINDS:
                raise OutreachProblem("Choisissez le type de message.")
            draft_id = whatsapp.save(opportunity_id, contact_id or None, observation_id, capability_id or None, kind=kind)
        except OutreachProblem as error:
            return view(request, opportunity_id, error=str(error), status=400)
        return redirect(opportunity_id, draft_id)

    @router.get("/{draft_id}")
    def draft(request: Request, opportunity_id: int, draft_id: int):
        return view(request, opportunity_id, draft_id)

    @router.post("/{draft_id}/edit")
    def edit(request: Request, opportunity_id: int, draft_id: int, token: str = Form(), version_id: int = Form(gt=0),
             body: str = Form(), observation_id: int = Form(gt=0), capability_id: int = Form(0, ge=0), contact_id: int = Form(0, ge=0)):
        require_csrf(token)
        try:
            whatsapp.save(opportunity_id, contact_id or None, observation_id, capability_id or None, draft_id=draft_id,
                          expected=version_id, body=text_field(body, 1600))
        except OutreachProblem as error:
            entered = {"body": body[:1600], "observation_id": observation_id, "capability_id": capability_id, "contact_id": contact_id}
            return view(request, opportunity_id, draft_id, error=str(error), status=400, entered=entered)
        return redirect(opportunity_id, draft_id)

    @router.post("/{draft_id}/review")
    def review(request: Request, opportunity_id: int, draft_id: int, token: str = Form(), version_id: int = Form(gt=0),
               action: str = Form(), attest: bool = Form(False),
               visa_ticket: str = Form(""), visa_assertion: str = Form("")):
        require_csrf(token)
        if action not in {"approve", "open", "sent", "cancel"}:
            raise HTTPException(400, "Action inconnue.")
        try:
            if not attest:
                raise OutreachProblem("Confirmez explicitement cette action.")
            if action in {"approve", "open"}:
                owner_visa.require_visa(store, request, "whatsapp:" + action, opportunity_id, draft_id, version_id,
                                        visa_ticket, visa_assertion)
            message = whatsapp.review(opportunity_id, draft_id, version_id, action)
        except OutreachProblem as error:
            return view(request, opportunity_id, draft_id, error=str(error), status=409)
        if message:
            url = f"https://wa.me/{message['phone'][1:]}?{urlencode({'text': message['body']})}"
            return render(request, "whatsapp_handoff.html", {**message, "url": url, "draft": location(opportunity_id, draft_id)})
        return redirect(opportunity_id, draft_id)

    return router
