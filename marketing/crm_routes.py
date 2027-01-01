from datetime import date
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .analytics import DIMENSIONS, daily_work, results, subscription_alerts
from .crm_storage import CLOSED, PIPELINE, TASK_TYPES, CRMProblem, CRMStorage
from .qualification import FIT, score_factors
from .source_catalogue import COUNTRIES, SIGNALS


def bounded(text, size, required=False):
    value = text.strip()
    if len(value) > size or (required and not value):
        raise CRMProblem(f"Renseignez le texte attendu dans la limite de {size} caractères.")
    return value


def history_links(value):
    return re.split(r"(https?://[A-Za-z0-9][^\s<>\"']*)", value)


def due_date(value):
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError as error:
        raise CRMProblem("Choisissez une date d’échéance valide.") from error


def task_fields(kind, title, due):
    if kind not in TASK_TYPES:
        raise CRMProblem("Choisissez un type d’action.")
    return kind, bounded(title, 240, required=True), due_date(due)


def routes(store, render, require_csrf):
    router = APIRouter()
    crm = CRMStorage(store)

    def response(opportunity_id, fragment=""):
        return RedirectResponse(f"/crm/{opportunity_id}{fragment}", status_code=303)

    def view(request, opportunity_id, error=None):
        dossier = crm.detail(opportunity_id)
        if dossier is None:
            raise HTTPException(404, "Opportunité introuvable.")
        record, observations, capacities, tasks, history = dossier
        today = date.today()
        return render(request, "opportunity.html", {
            "record": record, "observations": observations, "capacities": capacities, "tasks": tasks,
            "history": history, "history_links": history_links, "score": score_factors(record, today), "fit_levels": FIT,
            "stages": PIPELINE, "task_types": TASK_TYPES, "closed": record["stage"] in CLOSED,
            "signals": SIGNALS, "countries": COUNTRIES, "today": today.isoformat(), "error": error,
        }, 400 if error else 200)

    @router.get("/pilotage")
    def pilotage(request: Request, product: int = 0, group: str = "product"):
        if product < 0 or group not in DIMENSIONS:
            raise HTTPException(400, "Filtre invalide.")
        return render(request, "pilotage.html", {
            **daily_work(store, crm, product), **results(store, product, group),
            "products": store.catalogue(), "selected_product": product, "selected_group": group,
            "dimensions": DIMENSIONS, "stages": PIPELINE, "task_types": TASK_TYPES,
            "subscription_alerts": subscription_alerts(store, product),
        })

    @router.get("/crm")
    def pipeline(request: Request, product: int = 0, stage: str = ""):
        if product < 0 or (stage and stage not in PIPELINE):
            raise HTTPException(400, "Filtre invalide.")
        records, due = crm.board(product, stage)
        return render(request, "crm.html", {
            "records": records, "due": due, "products": store.catalogue(), "stages": PIPELINE,
            "task_types": TASK_TYPES, "selected_product": product, "selected_stage": stage,
            "countries": COUNTRIES, "closed": CLOSED, "today": date.today().isoformat(),
        })

    @router.post("/crm")
    def create(prospect_id: int = Form(), profile_id: int = Form(), kind: str = Form(),
               title: str = Form(), due: str = Form(), token: str = Form()):
        require_csrf(token)
        try:
            opportunity_id = crm.open(prospect_id, profile_id, *task_fields(kind, title, due))
        except CRMProblem as error:
            raise HTTPException(400, str(error)) from error
        return response(opportunity_id)

    @router.get("/crm/{opportunity_id}")
    def detail(request: Request, opportunity_id: int):
        return view(request, opportunity_id)

    @router.post("/crm/{opportunity_id}/qualification")
    def qualification(request: Request, opportunity_id: int, token: str = Form(),
                      fit_level: str = Form(), fit_observation: int = Form(default=0),
                      fit_reason: str = Form(default=""), signal_observation: int = Form(default=0),
                      signal_reason: str = Form(default=""), capacity_evidence: int = Form(default=0),
                      capability_reason: str = Form(default=""), hypothesis: str = Form(default="")):
        require_csrf(token)
        try:
            if fit_level not in FIT or min(fit_observation, signal_observation, capacity_evidence) < 0:
                raise CRMProblem("Vérifiez les évaluations et preuves sélectionnées.")
            if fit_level != "unknown" and (not fit_observation or not fit_reason.strip()):
                raise CRMProblem("L’adéquation doit être justifiée par un fait concernant cette organisation.")
            if (signal_observation and not signal_reason.strip()) or (capacity_evidence and not capability_reason.strip()):
                raise CRMProblem("Expliquez le lien entre chaque preuve retenue et le profil visé.")
            crm.qualify(opportunity_id, {
                "fit_level": fit_level, "fit_observation": fit_observation or None,
                "fit_reason": bounded(fit_reason, 800), "signal_observation": signal_observation or None,
                "signal_reason": bounded(signal_reason, 800), "capacity_evidence": capacity_evidence or None,
                "capability_reason": bounded(capability_reason, 800), "hypothesis": bounded(hypothesis, 1200),
            })
        except CRMProblem as error:
            return view(request, opportunity_id, str(error))
        return response(opportunity_id, "#qualification")

    @router.post("/crm/{opportunity_id}/stage")
    def stage(request: Request, opportunity_id: int, token: str = Form(), stage: str = Form(),
              revision: int = Form(), reason: str = Form(default="")):
        require_csrf(token)
        try:
            if stage not in PIPELINE:
                raise CRMProblem("Étape inconnue.")
            crm.move(opportunity_id, stage, revision, bounded(reason, 800))
        except CRMProblem as error:
            return view(request, opportunity_id, str(error))
        return response(opportunity_id)

    @router.post("/crm/{opportunity_id}/tasks")
    def task(request: Request, opportunity_id: int, token: str = Form(), kind: str = Form(),
             title: str = Form(), due: str = Form()):
        require_csrf(token)
        try:
            crm.add_task(opportunity_id, *task_fields(kind, title, due))
        except CRMProblem as error:
            return view(request, opportunity_id, str(error))
        return response(opportunity_id, "#actions")

    @router.post("/crm/{opportunity_id}/tasks/{task_id}")
    def update_task(request: Request, opportunity_id: int, task_id: int, token: str = Form(),
                    action: str = Form(), due: str = Form(default="")):
        require_csrf(token)
        try:
            if action not in {"complete", "reschedule"}:
                raise CRMProblem("Action inconnue.")
            crm.update_task(opportunity_id, task_id, action, due_date(due) if action == "reschedule" else "")
        except CRMProblem as error:
            return view(request, opportunity_id, str(error))
        return response(opportunity_id, "#actions")

    @router.post("/crm/{opportunity_id}/notes")
    def note(request: Request, opportunity_id: int, token: str = Form(), text: str = Form(), reply: bool = Form(False)):
        require_csrf(token)
        try:
            crm.note(opportunity_id, bounded(text, 1200, required=True), reply=reply)
        except CRMProblem as error:
            return view(request, opportunity_id, str(error))
        return response(opportunity_id, "#historique")

    return router
