from datetime import date
import json
import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

from .prospect_import import (CSV_COLUMNS, CSV_LIMIT, SNAPSHOT_LIMIT, ImportProblem, blocked_source,
                              normalize, parse_csv, parse_snapshot, web_url)
from .prospect_storage import ProspectStorage
from .source_catalogue import APP_SOURCE, CATEGORIES, COUNTRIES, SIGNALS


def routes(store, render, require_csrf):
    router = APIRouter()
    prospects = ProspectStorage(store)

    def view(request, template, values, status=200):
        return render(request, template, {"countries": COUNTRIES,
                                          "categories": CATEGORIES, "signals": SIGNALS, **values}, status)

    @router.get("/profiles")
    def client_profiles(request: Request):
        return view(request, "profiles.html", {"profiles": prospects.profiles(),
                    "sources": {source["slug"]: source for source in prospects.sources()}})

    @router.get("/sources")
    def sources_page(request: Request, country: str = "", category: str = ""):
        sources = [source for source in prospects.sources()
                   if (not country or source["country"] == country)
                   and (not category or source["category"] == category)]
        return view(request, "sources.html", {"sources": sources, "country": country, "category": category})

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
        return view(request, "prospect.html", {"prospect": prospect, "observations": observations})

    return router
