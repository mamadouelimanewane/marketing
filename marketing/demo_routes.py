from datetime import datetime, timezone
import json
import os
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .crm_storage import CLOSED
from .demo_scenarios import SCENARIOS
from .demo_storage import DemoProblem, DemoStorage, now_epoch


def guest_origin(base_url=None):
    value = (base_url or os.environ.get("MARKETING_GUEST_BASE_URL", "http://127.0.0.1:8766")).rstrip("/")
    try:
        parts = urlsplit(value)
        loopback = parts.hostname in {"127.0.0.1", "localhost"}
        hostname = parts.hostname or ""
        if (not re.fullmatch(r"[a-zA-Z0-9.-]+", hostname) or parts.port == 0
                or parts.username or parts.password or parts.path or parts.query or parts.fragment
                or (parts.scheme != "https" and not (parts.scheme == "http" and loopback))):
            raise ValueError
        return value, parts.hostname, parts.scheme == "https", loopback
    except ValueError as error:
        raise RuntimeError("MARKETING_GUEST_BASE_URL doit être une origine HTTPS ou une origine HTTP locale.") from error


def format_time(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if value else "—"


def valid_days(days):
    if not 1 <= days <= 30:
        raise DemoProblem("La durée doit être comprise entre 1 et 30 jours.")
    return days


def compact(value, size):
    text = " ".join(value.split())
    if len(text) > size:
        raise DemoProblem(f"Le texte est limité à {size} caractères.")
    return text


def routes(store, render, require_csrf):
    router = APIRouter()
    demos = DemoStorage(store)

    def guest_available():
        return store.path is not None or bool(os.environ.get("MARKETING_GUEST_BASE_URL"))

    def view(request, template, values, status=200):
        return render(request, template, {"format_time": format_time, "now": now_epoch(),
                                          "scenarios": SCENARIOS, "guest_available": guest_available(), **values}, status)

    def show(request, demo_id, invite=None, error=None):
        demo = demos.get(demo_id)
        if demo is None:
            raise HTTPException(404, "Démo introuvable.")
        origin, _, _, local = guest_origin()
        return view(request, "demo_admin.html", {
            "demo": demo, "invite": f"{origin}/open#{invite}" if invite else None, "local": local,
            "closed": demo["stage"] in CLOSED, "error": error,
        }, 400 if error else 200)

    @router.get("/demos")
    def index(request: Request, product: int = 0):
        if product < 0:
            raise HTTPException(400, "Produit invalide.")
        return view(request, "demos.html", {
            "demos": demos.list(product), "products": store.catalogue(), "selected_product": product,
        })

    def opportunity_page(request, opportunity_id, error=None):
        with store.connect() as db:
            context = db.execute("""
                SELECT o.*, p.name AS product_name, a.name AS prospect_name FROM opportunities o
                JOIN products p ON p.id = o.product_id JOIN prospects a ON a.id = o.prospect_id WHERE o.id = ?
            """, (opportunity_id,)).fetchone()
        if context is None:
            raise HTTPException(404, "Opportunité introuvable.")
        return view(request, "demo_setup.html", {
            "context": context, "demos": demos.for_opportunity(opportunity_id),
            "closed": context["stage"] in CLOSED, "error": error,
        }, 400 if error else 200)

    @router.get("/crm/{opportunity_id}/demos")
    def opportunity(request: Request, opportunity_id: int):
        return opportunity_page(request, opportunity_id)

    @router.post("/crm/{opportunity_id}/demos")
    def create(request: Request, opportunity_id: int, token: str = Form(), scenario: str = Form(),
               days: int = Form(), title: str = Form(default=""), objective: str = Form(default=""),
               step_one: str = Form(default=""), step_two: str = Form(default=""), step_three: str = Form(default="")):
        require_csrf(token)
        if not guest_available():
            return opportunity_page(request, opportunity_id, "Configurez d’abord le service invité de cet espace.")
        try:
            if scenario not in SCENARIOS:
                raise DemoProblem("Sélectionnez un scénario.")
            steps = tuple(compact(step, 100) for step in (step_one, step_two, step_three))
            if any(steps) and not all(steps):
                raise DemoProblem("Renseignez les trois étapes personnalisées ou utilisez le parcours proposé.")
            demo_id, invite = demos.create(opportunity_id, scenario, compact(title, 120), compact(objective, 450),
                                           steps if all(steps) else None, valid_days(days))
        except DemoProblem as error:
            return opportunity_page(request, opportunity_id, str(error))
        return show(request, demo_id, invite)

    @router.get("/demos/{demo_id}")
    def demo(request: Request, demo_id: int):
        return show(request, demo_id)

    @router.get("/demos/{demo_id}/presentation")
    def presentation(request: Request, demo_id: int):
        demo = demos.get(demo_id)
        if demo is None:
            raise HTTPException(404, "Démo introuvable.")
        return view(request, "demo_presentation.html", {
            "demo": demo, "records": json.loads(demo["fixture"])["records"],
            "steps": [demo["step_one"], demo["step_two"], demo["step_three"]],
        })

    @router.post("/demos/{demo_id}")
    def change(request: Request, demo_id: int, token: str = Form(), action: str = Form(),
               days: int = Form(default=7)):
        require_csrf(token)
        try:
            if action == "revoke":
                demos.revoke(demo_id)
                return RedirectResponse(f"/demos/{demo_id}", status_code=303)
            if action == "rotate":
                if not guest_available():
                    return show(request, demo_id, error="Configurez d’abord le service invité de cet espace.")
                return show(request, demo_id, demos.rotate(demo_id, valid_days(days)))
            raise DemoProblem("Action inconnue.")
        except DemoProblem as error:
            return show(request, demo_id, error=str(error))

    return router
