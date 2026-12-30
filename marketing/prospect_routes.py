from datetime import date
import json
import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

from .companies import linked_companies
from .crm_storage import CRMStorage, PIPELINE, TASK_TYPES
from .launch_catalogue import GRAVITY_PORTFOLIO, INVENTORY, LAUNCHES
from .prospect_import import (CSV_COLUMNS, CSV_LIMIT, SNAPSHOT_LIMIT, ImportProblem, blocked_source,
                              normalize, parse_csv, parse_snapshot, web_url)
from .prospect_storage import ProspectStorage
from .source_catalogue import APP_SOURCE, CATEGORIES, COUNTRIES, SIGNALS
from .source_directory import read_directory


def routes(store, render, require_csrf):
    router = APIRouter()
    prospects = ProspectStorage(store)
    crm = CRMStorage(store)
    profile_fields = {"name": 160, "organizations": 600, "user_role": 160, "decision_role": 160,
                      "signal": 600, "question": 600}
    priorities = ("Pilote prioritaire", "À tester", "Exploratoire")

    def view(request, template, values, status=200):
        return render(request, template, {"countries": COUNTRIES,
                                          "categories": CATEGORIES, "signals": SIGNALS, **values}, status)

    @router.get("/profiles")
    def client_profiles(request: Request, product: int = 0, country: str = ""):
        if product < 0 or (country and country not in COUNTRIES):
            raise HTTPException(400, "Filtre invalide.")
        return view(request, "profiles.html", {
            "profiles": prospects.profiles(product, country), "products": store.catalogue(),
            "selected_product": product, "country": country,
            "sources": {source["slug"]: source for source in prospects.sources()},
        })

    def profile_page(request, profile_id=None, product_id=0, values=None, error=None):
        profile = prospects.profile(profile_id) if profile_id is not None else None
        if profile_id is not None and profile is None:
            raise HTTPException(404, "Profil client introuvable.")
        return view(request, "client_profile.html", {
            "profile": values or profile or {"product_id": product_id, "country": "SN", "sources": []},
            "profile_id": profile_id, "products": store.catalogue(), "sources": prospects.sources(),
            "priorities": priorities, "error": error,
        }, 400 if error else 200)

    async def save_profile(request, profile_id=None):
        form = await request.form()
        require_csrf(str(form.get("token", "")))
        fields = {key: str(form.get(key, "")).strip() for key in profile_fields}
        fields["priority"] = str(form.get("priority", ""))
        fields["sources"] = list(dict.fromkeys(str(value) for value in form.getlist("sources")))
        original = prospects.profile(profile_id) if profile_id is not None else None
        if profile_id is not None and original is None:
            raise HTTPException(404, "Profil client introuvable.")
        chosen_product = str(form.get("product_id", ""))
        fields["product_id"] = original["product_id"] if original else (
            int(chosen_product) if chosen_product.isdecimal() and len(chosen_product) < 12 else 0
        )
        fields["country"] = original["country"] if original else str(form.get("country", ""))
        available = {source["slug"] for source in prospects.sources()
                     if source["country"] in {"", fields["country"]}}
        error = None
        if fields["product_id"] not in {row["id"] for row in store.catalogue()} or fields["country"] not in COUNTRIES:
            error = "Choisissez un produit et un pays."
        elif fields["priority"] not in priorities or any(
            not 1 <= len(fields[key]) <= limit for key, limit in profile_fields.items()
        ):
            error = "Renseignez le profil, le signal et la question dans les limites affichées."
        elif not set(fields["sources"]).issubset(available):
            error = "Les sources doivent correspondre au pays du profil ou couvrir plusieurs pays."
        if error:
            return profile_page(request, profile_id, values=fields, error=error)
        try:
            saved = prospects.save_profile(fields, profile_id)
        except sqlite3.IntegrityError:
            return profile_page(request, profile_id, values=fields,
                                error="Ce nom de profil existe déjà pour ce produit et ce pays.")
        return RedirectResponse(f"/profiles?product={fields['product_id']}#profil-{saved}", status_code=303)

    @router.get("/profiles/new")
    def new_profile(request: Request, product: int = 0):
        return profile_page(request, product_id=product)

    @router.post("/profiles/new")
    async def create_profile(request: Request):
        return await save_profile(request)

    @router.get("/profiles/{profile_id}/edit")
    def edit_profile(request: Request, profile_id: int):
        return profile_page(request, profile_id)

    @router.post("/profiles/{profile_id}/edit")
    async def update_profile(request: Request, profile_id: int):
        return await save_profile(request, profile_id)

    @router.get("/launches")
    def launches(request: Request):
        catalogue = {product["name"].casefold(): product["id"] for product in store.catalogue()}
        sources = {source["slug"]: source for source in prospects.sources()}
        profiles = {(row["product_id"], row["name"].casefold()): row for row in prospects.profiles(country="SN")}
        configured = {}
        for key, launch in LAUNCHES.items():
            product_id = catalogue.get(launch.name.casefold())
            profile = profiles.get((product_id, launch.profile.casefold()))
            if profile and profile["sources"] and set(profile["sources"]).issubset(sources):
                configured[key] = {"product_id": product_id, "profile": profile}
        return view(request, "launches.html", {"launches": LAUNCHES, "inventory": INVENTORY,
                    "sources": sources, "configured": configured, "portfolio_size": len(GRAVITY_PORTFOLIO),
                    "portfolio_ready": sum(key in configured for key in GRAVITY_PORTFOLIO)})

    @router.post("/launches/gravity")
    def prepare_gravity_portfolio(token: str = Form()):
        require_csrf(token)
        try:
            prospects.prepare_launches(GRAVITY_PORTFOLIO)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse("/launches#portefeuille-gravity", status_code=303)

    @router.post("/launches/{key}")
    def prepare_launch(key: str, token: str = Form()):
        require_csrf(token)
        if key not in LAUNCHES:
            raise HTTPException(404, "Piste de lancement introuvable.")
        try:
            product_id = prospects.prepare_launch(key)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/profiles?product={product_id}", status_code=303)

    def sources_page(request, country="", category="", q="", imported=0, directory_error=None):
        search = normalize(q[:150])
        sources = [source for source in prospects.sources()
                   if (not country or source["country"] == ("" if country == "regional" else country))
                   and (not category or source["category"] == category
                        or (category == "association" and source["directory_status"]))
                   and search in normalize(" ".join(source[key] or "" for key in ("name", "sector", "acronym")))]
        return view(request, "sources.html", {"sources": sources, "country": country, "category": category,
                    "q": q, "imported": imported, "directory_error": directory_error}, 400 if directory_error else 200)

    @router.get("/sources")
    def browse_sources(request: Request, country: str = "", category: str = "", q: str = "", imported: int = 0):
        return sources_page(request, country, category, q, imported)

    @router.post("/sources/annuaire")
    def add_directory(request: Request, csv_file: UploadFile = File(), markdown_file: UploadFile = File(),
                      token: str = Form()):
        require_csrf(token)
        try:
            entries = read_directory(csv_file.file, markdown_file.file)
            names = [(item.filename or "").replace("\\", "/").rsplit("/", 1)[-1][:160]
                     for item in (csv_file, markdown_file)]
            prospects.add_directory(entries, " + ".join(names), date.today().isoformat())
        except ImportProblem as error:
            return sources_page(request, category="association", directory_error=str(error))
        return RedirectResponse(f"/sources?category=association&imported={len(entries)}", status_code=303)

    @router.post("/sources")
    def add_source(request: Request, name: str = Form(), country: str = Form(default=""),
                   url: str = Form(), usage: str = Form(), token: str = Form()):
        require_csrf(token)
        sources = prospects.sources()
        try:
            name, usage = name.strip(), usage.strip()
            if not 1 <= len(name) <= 140 or not 1 <= len(usage) <= 600 or country not in COUNTRIES:
                raise ImportProblem("Renseignez le nom, le pays et les conditions de réutilisation.")
            valid_url, _ = web_url(url.strip(), "Source")
            if blocked_source(valid_url, sources):
                raise ImportProblem("Cette publication figure déjà parmi les sources de consultation.")
            prospects.add_source(name, country, valid_url, usage, date.today().isoformat())
        except (ImportProblem, sqlite3.IntegrityError) as error:
            message = str(error) if isinstance(error, ImportProblem) else "Cette URL est déjà enregistrée."
            return view(request, "sources.html", {
                "sources": sources, "country": "", "category": "", "error": message,
                "entered": {"name": name, "country": country, "url": url, "usage": usage},
            }, 400)
        return RedirectResponse("/sources", status_code=303)

    @router.get("/prospects")
    def prospect_list(request: Request, country: str = "", source: int = 0,
                      q: str = "", page: int = 1):
        if page < 1 or page > 100000 or len(q) > 150 or (country and country not in COUNTRIES):
            raise HTTPException(400, "Filtre invalide.")
        records, total = prospects.list_prospects(country, source, normalize(q), page)
        filters = urlencode({"country": country, "source": source, "q": q})
        return view(request, "prospects.html", {
            "records": records, "sources": prospects.sources(), "total": total, "country": country,
            "selected_source": source, "q": q, "page": page, "filters": filters,
        })

    @router.get("/prospects/import")
    def import_page(request: Request, source: int = 0):
        return view(request, "import.html", {"sources": prospects.sources(), "selected_source": source})

    @router.get("/prospects/template.csv")
    def csv_template():
        return PlainTextResponse(
            "\ufeff" + ";".join(CSV_COLUMNS) + "\r\n",
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="modele-prospects.csv"'},
        )

    @router.post("/prospects/import")
    def preview(request: Request, source_id: int = Form(), file: UploadFile = File(),
                token: str = Form(), country: str = Form(default="SN"), offset: int = Form(default=0),
                limit: int = Form(default=100)):
        require_csrf(token)
        sources = prospects.sources()
        source = next((item for item in sources if item["id"] == source_id), None)
        try:
            if not source or source["mode"] != "import":
                raise ImportProblem("Sélectionnez une source qui accepte l’import.")
            if (file.filename or "").lower().endswith(".json"):
                if source["slug"] != APP_SOURCE:
                    raise ImportProblem("Le format JSON est réservé aux fichiers publics d’Appeldoffres.")
                rows, issues, rejected, total = parse_snapshot(
                    file.file.read(SNAPSHOT_LIMIT + 1), country, offset, limit, source, sources,
                )
                kind = "JSON"
            else:
                rows, issues, rejected = parse_csv(file.file.read(CSV_LIMIT + 1), source, sources)
                total = len(rows) + rejected
                kind = "CSV"
            if not rows and not issues:
                raise ImportProblem("Aucune ligne dans la sélection.")
            batch_id = prospects.stage(source_id, kind, rows, issues, rejected, total)
        except ImportProblem as error:
            return view(request, "import.html", {
                "sources": sources, "selected_source": source_id, "error": str(error),
            }, 400)
        return RedirectResponse(f"/prospects/import/{batch_id}", status_code=303)

    @router.get("/prospects/import/{batch_id}")
    def show_preview(request: Request, batch_id: int):
        record, outcomes, stats = prospects.batch(batch_id)
        if record is None:
            raise HTTPException(404, "Import introuvable ou aperçu expiré.")
        return view(request, "import_review.html", {
            "batch": record, "rows": outcomes, "stats": stats, "issues": json.loads(record["issues"]),
        })

    @router.post("/prospects/import/{batch_id}")
    def confirm_import(batch_id: int, token: str = Form(), action: str = Form()):
        require_csrf(token)
        if action == "discard":
            prospects.discard(batch_id)
            return RedirectResponse("/prospects/import", status_code=303)
        if action != "confirm":
            raise HTTPException(400, "Action inconnue.")
        if not prospects.commit(batch_id):
            raise HTTPException(409, "Import indisponible ou aperçu expiré.")
        return RedirectResponse(f"/prospects/import/{batch_id}", status_code=303)

    @router.get("/prospects/{prospect_id}")
    def detail(request: Request, prospect_id: int):
        prospect, observations = prospects.dossier(prospect_id)
        if prospect is None:
            raise HTTPException(404, "Prospect introuvable.")
        profiles, opportunities = crm.for_prospect(prospect_id, prospect["country"])
        return view(request, "prospect.html", {
            "prospect": prospect, "observations": observations, "profiles": profiles,
            "opportunities": opportunities, "stages": PIPELINE, "task_types": TASK_TYPES,
            "today": date.today().isoformat(), "directory_companies": linked_companies(store, prospect_id),
        })

    return router
