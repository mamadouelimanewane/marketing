from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
import sqlite3
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .agenda import routes as agenda_routes
from .accounting_books import routes as accounting_books_routes
from .accounting_closing import routes as accounting_closing_routes
from .accounting_journal import routes as accounting_journal_routes
from .accounting_statements import routes as accounting_statements_routes
from .agents import routes as agent_routes
from .bank_reconciliation import routes as bank_reconciliation_routes
from .billing import routes as billing_routes
from .billing_followup import routes as billing_followup_routes
from .billing_reports import routes as billing_report_routes
from .campaign_models import routes as campaign_model_routes
from .crm_routes import routes as crm_routes
from .companies import routes as company_routes
from .demo_routes import routes as demo_routes
from .directory import routes as directory_routes
from .integrations import routes as integration_routes
from .onboarding import routes as onboarding_routes
from .outreach_routes import routes as outreach_routes
from .owner_visa import routes as owner_visa_routes
from .prospect_routes import routes as prospect_routes
from .quotes import routes as quote_routes
from .recurring import routes as recurring_routes
from .sales_cycle import routes as sales_cycle_routes
from .scanner import scan, ScanError
from .source_files import routes as source_file_routes
from .storage import Storage
from .supplier_expenses import routes as supplier_expense_routes
from .strategy import routes as strategy_routes
from .vault import routes as vault_routes
from .wave_test import routes as wave_test_routes
from .whatsapp_routes import routes as whatsapp_routes
from .workspace_search import routes as workspace_search_routes


HERE = Path(__file__).resolve().parent
STAGES = ("À vérifier", "Prototype", "Bêta", "Disponible", "Suspendu")
FIELDS = {"name": 100, "stage": 30, "value": 1200, "audience": 500,
          "markets": 250, "pricing": 250, "demo_url": 500}


def create_app(database: Path | None = None, *, store=None, allowed_hosts=("localhost", "127.0.0.1"),
               csrf_secret=None) -> FastAPI:
    store = store or Storage(database or Path(os.environ.get("MARKETING_DB", HERE.parent / "data" / "marketing.db")))
    remote = store.path is None
    csrf = csrf_secret or secrets.token_urlsafe(32)
    templates = Jinja2Templates(directory=str(HERE / "templates"))

    @asynccontextmanager
    async def lifespan(_app):
        if not remote:
            store.initialize()
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def render(request, template, context, status=200, *, form_action="'self'"):
        return templates.TemplateResponse(
            request=request, name=template, context={"csrf": csrf, "remote_workspace": remote, **context}, status_code=status,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                     "Content-Security-Policy": (
                         f"default-src 'self'; base-uri 'none'; form-action {form_action}; frame-ancestors 'none'"
                     ),
                     "X-Content-Type-Options": "nosniff"},
        )

    def require_csrf(token):
        if not token.isascii() or not secrets.compare_digest(token, csrf):
            raise HTTPException(403, "Action refusée. Rechargez la page.")

    app.include_router(prospect_routes(store, render, require_csrf))
    app.include_router(company_routes(store, render, require_csrf))
    app.include_router(source_file_routes(store, render, require_csrf))
    app.include_router(crm_routes(store, render, require_csrf))
    app.include_router(quote_routes(store, render, require_csrf))
    app.include_router(sales_cycle_routes(store, render, require_csrf))
    app.include_router(onboarding_routes(store, render, require_csrf))
    app.include_router(vault_routes(store, render, require_csrf))
    app.include_router(accounting_books_routes(store, render, require_csrf))
    app.include_router(accounting_closing_routes(store, render, require_csrf))
    app.include_router(accounting_journal_routes(store, render, require_csrf))
    app.include_router(accounting_statements_routes(store, render, require_csrf))
    app.include_router(supplier_expense_routes(store, render, require_csrf))
    app.include_router(bank_reconciliation_routes(store, render, require_csrf))
    app.include_router(billing_report_routes(store, render, require_csrf))
    app.include_router(billing_routes(store, render, require_csrf))
    app.include_router(billing_followup_routes(store, render, require_csrf))
    app.include_router(recurring_routes(store, render, require_csrf))
    app.include_router(wave_test_routes(store, render, require_csrf))
    app.include_router(agenda_routes(store, render, require_csrf))
    app.include_router(agent_routes(store, render, require_csrf))
    app.include_router(demo_routes(store, render, require_csrf))
    app.include_router(strategy_routes(store, render, require_csrf))
    app.include_router(directory_routes(store, render, require_csrf))
    app.include_router(integration_routes(store, render, require_csrf))
    app.include_router(outreach_routes(store, render, require_csrf))
    app.include_router(campaign_model_routes(store, render, require_csrf))
    app.include_router(owner_visa_routes(store, render, require_csrf))
    app.include_router(whatsapp_routes(store, render, require_csrf))
    app.include_router(workspace_search_routes(store, render, require_csrf))

    def product_page(request, product_id, selected_scan=None, error=None, status=200,
                     entered_profile=None, entered_selection=None):
        product, scans, current, selected, files, previous = store.dossier(product_id, selected_scan)
        if product is None or (selected_scan is not None and selected is None):
            raise HTTPException(404, "Fiche ou analyse introuvable.")
        prior = {row["path"]: row["digest"] for row in previous}
        for row in files:
            if row["digest"] and row["path"] in prior:
                row["change"] = "Inchangé" if row["digest"] == prior[row["path"]] else "Modifié"
        return render(request, "product.html", {
            "product": product, "profile": entered_profile or product, "stages": STAGES,
            "scans": scans, "current": current, "selected": selected, "files": files,
            "error": error, "entered_selection": entered_selection,
        }, status)

    @app.get("/")
    def dashboard(request: Request):
        return render(request, "dashboard.html", {"products": store.catalogue()})

    @app.post("/products")
    def add_product(request: Request, name: str = Form(), token: str = Form()):
        require_csrf(token)
        name = name.strip()
        if not 1 <= len(name) <= FIELDS["name"]:
            return render(request, "dashboard.html", {
                "products": store.catalogue(), "error": "Le nom doit contenir de 1 à 100 caractères.",
            }, 400)
        try:
            product_id = store.add_product(name)
        except sqlite3.IntegrityError:
            return render(request, "dashboard.html", {
                "products": store.catalogue(), "error": "Ce produit existe déjà.",
            }, 409)
        return RedirectResponse(f"/products/{product_id}", status_code=303)

    @app.get("/products/{product_id}")
    def view_product(request: Request, product_id: int, revision: int | None = None):
        return product_page(request, product_id, revision)

    @app.post("/products/{product_id}/profile")
    async def edit_product(request: Request, product_id: int):
        form = await request.form()
        require_csrf(str(form.get("token", "")))
        if store.dossier(product_id)[0] is None:
            raise HTTPException(404)
        profile = {key: str(form.get(key, "")).strip() for key in FIELDS}
        error = None
        if not profile["name"] or any(len(profile[key]) > limit for key, limit in FIELDS.items()):
            error = "Vérifiez le nom et la longueur des champs."
        elif profile["stage"] not in STAGES:
            error = "Sélectionnez un statut de maturité."
        elif profile["demo_url"]:
            try:
                url = urlsplit(profile["demo_url"])
                if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
                    error = "Saisissez une URL HTTP ou HTTPS sans identifiants."
            except ValueError:
                error = "URL de démonstration invalide."
        if error:
            return product_page(request, product_id, error=error, status=400, entered_profile=profile)
        try:
            store.update_product(product_id, profile)
        except sqlite3.IntegrityError:
            return product_page(request, product_id, error="Ce produit existe déjà.",
                                status=409, entered_profile=profile)
        return RedirectResponse(f"/products/{product_id}", status_code=303)

    @app.post("/products/{product_id}/scan")
    def scan_product(request: Request, product_id: int, root: str = Form(),
                     files: str = Form(), token: str = Form()):
        require_csrf(token)
        if remote:
            raise HTTPException(409, "Les dépôts du PC s’analysent dans la version Windows.")
        if store.dossier(product_id)[0] is None:
            raise HTTPException(404)
        try:
            if len(root) > 1024 or len(files) > 6000:
                raise ScanError("Sélection trop longue.")
            resolved_root, findings = scan(root, files)
        except ScanError as error:
            return product_page(request, product_id, error=str(error), status=400,
                                entered_selection={"root": root[:1024], "files": files[:6000]})
        if not any(finding.digest for finding in findings):
            return product_page(request, product_id, error="Aucun fichier admissible : "
                                + " · ".join(f"{item.path} — {item.status}" for item in findings),
                                status=400, entered_selection={"root": root, "files": files})
        store.save_scan(product_id, resolved_root, findings)
        return RedirectResponse(f"/products/{product_id}#analyse", status_code=303)

    @app.post("/products/{product_id}/evidence/{evidence_id}")
    def review_evidence(request: Request, product_id: int, evidence_id: int, action: str = Form(),
                        claim: str = Form(default=""), token: str = Form()):
        require_csrf(token)
        claim = claim.strip()
        if action not in {"approve", "withdraw"} or (action == "approve" and not 1 <= len(claim) <= 240):
            return product_page(request, product_id, error="Décrivez la capacité en 240 caractères maximum.",
                                status=400)
        if not store.review(product_id, evidence_id, claim if action == "approve" else None):
            return product_page(request, product_id, error="Cette preuve ne fait pas partie de l’analyse active.",
                                status=409)
        return RedirectResponse(f"/products/{product_id}#preuve-{evidence_id}", status_code=303)

    return app


app = create_app()
