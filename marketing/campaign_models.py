"""Modèles commerciaux et prévisualisation privée d’une liste CSV."""

import csv
import io
import json
import re
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

from . import campaign_audiences
from .prospect_import import ImportProblem, normalize, web_url


TEMPLATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    product_id INTEGER PRIMARY KEY REFERENCES products(id),
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0
)
"""
MODEL_TABLES = {"presentation": "campaign_models", "accord": "campaign_consent_models"}
SCHEMA = TEMPLATE_SCHEMA.format(table=MODEL_TABLES["presentation"])
CONSENT_DEFAULT = (
    "Votre accord pour une présentation de Cabinet 360 · {{entreprise}}",
    "Bonjour,\n\n"
    "Je suis Mamadou, le développeur de Cabinet 360, un logiciel en préparation pour le suivi des dossiers en cabinet comptable.\n\n"
    "Acceptez-vous que je vous adresse par courriel une courte présentation de Cabinet 360 pour {{entreprise}} ? "
    "Si oui, vous pouvez répondre « Oui, j’accepte de recevoir la présentation de Cabinet 360 ».\n\n"
    "Si le sujet relève d’une autre personne dans votre cabinet, vous pouvez simplement m’indiquer sa fonction. "
    "Sans réponse positive, je ne vous adresserai ni présentation ni relance.\n\n"
    "Bien cordialement,\nMamadou",
)
CSV_BYTES = 4 * 1024 * 1024
CSV_ROWS = 10_000
NAME_FIELDS = {"entreprise", "organisation", "nom", "nom de l entreprise", "raison sociale"}
VARIABLES = {"entreprise", "preuve"}
DEFAULTS = {
    "Cabinet 360": (
        "Cabinet 360 · suivi des dossiers chez {{entreprise}}",
        "Bonjour,\n\n"
        "Je suis Mamadou et je prépare le lancement de Cabinet 360 pour les cabinets d’expertise comptable. "
        "J’aimerais comprendre comment l’équipe de {{entreprise}} suit les pièces manquantes, "
        "les échéances et le passage en revue par l’associé.\n\n"
        "{{preuve}}\n\n"
        "Seriez-vous d’accord pour un échange de 15 minutes autour d’un dossier fictif ? "
        "Je pourrai vous présenter le parcours envisagé et recueillir votre avis sur le pilote.\n\n"
        "Si vous préférez ne pas être recontacté, vous pouvez me le signaler.\n\n"
        "Bien cordialement,\nMamadou",
    ),
    "Appeldoffres": (
        "Appeldoffres · les marchés publics pour {{entreprise}}",
        "Bonjour,\n\n"
        "Je suis Mamadou et je développe Appeldoffres pour les entreprises qui suivent les marchés publics "
        "et préparent des dossiers de réponse.\n\n"
        "{{preuve}}\n\n"
        "Si ce sujet concerne {{entreprise}}, comment votre équipe repère-t-elle les consultations pertinentes "
        "et rassemble-t-elle les pièces avant le dépôt ? "
        "Seriez-vous d’accord pour un échange de 15 minutes à partir d’un avis public ?\n\n"
        "Si vous préférez ne pas être recontacté, vous pouvez me le signaler.\n\n"
        "Bien cordialement,\nMamadou",
    ),
}


def audience(data):
    if len(data) > CSV_BYTES:
        raise ImportProblem("Le CSV dépasse 4 Mio.")
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("cp1252", errors="replace")
    if "\x00" in content:
        raise ImportProblem("Enregistrez le fichier au format CSV UTF-8.")
    first = content.split("\n", 1)[0]
    delimiter = max((";", ",", "\t"), key=first.count)
    reader = csv.reader(io.StringIO(content, newline=""), delimiter=delimiter, strict=True)
    headings = [normalize(cell) for cell in next(reader, [])]
    names = [index for index, heading in enumerate(headings) if heading in NAME_FIELDS]
    if len(names) != 1 or len(headings) != len(set(headings)):
        raise ImportProblem("Ajoutez une seule colonne « entreprise » et utilisez des en-têtes distincts.")
    columns = {key: headings.index(label) for key, label in (
        ("pays", "pays"), ("fait", "fait source"), ("source", "url source"),
    ) if label in headings}

    records = {}
    duplicates = incomplete = 0
    for line, row in enumerate(reader, 2):
        if not any(field.strip() for field in row):
            continue
        if len(row) != len(headings) or len(records) + duplicates >= CSV_ROWS:
            raise ImportProblem(f"Ligne {line} incomplète ou limite de {CSV_ROWS:,} organisations dépassée.")
        name = " ".join(row[names[0]].split())
        values = {key: " ".join(row[index].split()) for key, index in columns.items()}
        country, fact, url = (values.get(field, "") for field in ("pays", "fait", "source"))
        if not normalize(name) or "@" in name or len(name) > 220 or len(country) > 70 or len(fact) > 450:
            raise ImportProblem(f"Vérifiez le nom, le pays ou le fait à la ligne {line}.")
        key = normalize(name), normalize(country)
        if key in records:
            duplicates += 1
            continue
        if url:
            try:
                url, _ = web_url(url, "URL de la preuve")
                if not url.startswith("https://"):
                    raise ImportProblem("Lien HTTPS attendu.")
            except ImportProblem as error:
                raise ImportProblem(f"Ligne {line} : lien de preuve HTTPS public attendu.") from error
        if bool(fact) != bool(url):
            incomplete += 1
        records[key] = {"entreprise": name, "pays": country, "preuve": f"{fact}\nSource : {url}" if fact and url else ""}
    if not records:
        raise ImportProblem("Le CSV ne contient aucune organisation.")
    return {"records": list(records.values()), "duplicates": duplicates, "incomplete": incomplete}


def check_model(subject, body):
    if not subject or not body or len(subject) > 250 or len(body) > 5400 or "\n" in subject or "\r" in subject:
        return "Renseignez un objet sur une ligne et le texte du modèle."
    if "{{entreprise}}" not in subject + body or "{{preuve}}" in subject:
        return "Utilisez {{entreprise}} dans l’objet ou le texte. Réservez {{preuve}} au texte."
    rest = re.sub(r"\{\{([a-z]+)\}\}", lambda match: "" if match[1] in VARIABLES else match[0], subject + body)
    if "{{" in rest or "}}" in rest:
        return "Variables disponibles : {{entreprise}} et {{preuve}}."
    return ""


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/campaigns/modeles")

    def model(db, product_id, mode):
        product = db.execute("SELECT id, name FROM products WHERE id = ?", (product_id,)).fetchone()
        if not product:
            raise HTTPException(404, "Produit introuvable.")
        consent = mode == "accord"
        current_table = MODEL_TABLES[mode]
        if consent and product["name"] not in campaign_audiences.DIRECTORIES:
            raise HTTPException(404, "Ce produit ne dispose pas d’un modèle de demande d’accord.")
        db.execute(TEMPLATE_SCHEMA.format(table=current_table))
        current = db.execute(f"SELECT subject, body, revision FROM {current_table} WHERE product_id = ?",
                             (product_id,)).fetchone()
        if current is None:
            subject, body = CONSENT_DEFAULT if consent else DEFAULTS.get(
                product["name"], ("{{entreprise}} · " + product["name"], "")
            )
            current = {"subject": subject, "body": body, "revision": -1}
        return product, current

    def editor_context(product, values, mode, vague, **additional):
        return {"product": product, "values": values, "consent": mode == "accord", "vague": vague,
                "has_selection": product["name"] in campaign_audiences.DIRECTORIES, **additional}

    @router.get("")
    def index(request: Request, product: int = 0):
        products = store.catalogue()
        with store.connect() as db:
            db.execute(SCHEMA)
            saved_ids = {row["product_id"] for row in db.execute("SELECT product_id FROM campaign_models").fetchall()}
        featured = [p for p in products if p["name"] in DEFAULTS or p["id"] in saved_ids]
        if product:
            return RedirectResponse(f"/campaigns/modeles/{product}", status_code=303)
        return render(request, "campaign_models.html", {"products": products, "featured": featured})

    @router.get("/exemple.csv")
    def example():
        return PlainTextResponse("entreprise;pays;fait_source;url_source\r\nEntreprise Exemple;Sénégal;;\r\n",
                                 media_type="text/csv", headers={
                                     "Content-Disposition": 'attachment; filename="torodo-entreprises.csv"',
                                     "Cache-Control": "no-store",
                                 })

    @router.get("/{product_id}")
    def editor(request: Request, product_id: int, saved: bool = False, vague: bool = False,
               modele: Literal["presentation", "accord"] = "presentation"):
        previews = None
        with store.connect() as db:
            product, current = model(db, product_id, modele)
            if vague and product["name"] in campaign_audiences.DIRECTORIES:
                company_ids, _ = campaign_audiences.selection(db, product_id)
                rows = campaign_audiences.directory_rows(db, product["name"])
                previews = campaign_audiences.preview_records(rows, company_ids)
        return render(request, "campaign_model.html",
                      editor_context(product, current, modele, vague, saved=saved, previews=previews))

    @router.post("/{product_id}")
    def save(request: Request, product_id: int, token: str = Form(), revision: int = Form(ge=-1),
             subject: str = Form(), body: str = Form(), vague: bool = False,
             modele: Literal["presentation", "accord"] = "presentation"):
        require_csrf(token)
        entered = {"subject": subject.strip(), "body": body.strip(), "revision": revision}
        error = check_model(entered["subject"], entered["body"])
        with store.connect() as db:
            table = MODEL_TABLES[modele]
            db.execute(TEMPLATE_SCHEMA.format(table=table))
            db.execute("BEGIN IMMEDIATE")
            product, current = model(db, product_id, modele)
            if revision != current["revision"]:
                raise HTTPException(409, "Ce modèle a été modifié. Rouvrez-le avant de continuer.")
            if not error:
                db.execute(f"""
                    INSERT INTO {table}(product_id, subject, body, revision) VALUES (?, ?, ?, 0)
                    ON CONFLICT(product_id) DO UPDATE SET subject = excluded.subject, body = excluded.body,
                        revision = {table}.revision + 1
                """, (product_id, entered["subject"], entered["body"]))
        if error:
            return render(request, "campaign_model.html",
                          editor_context(product, entered, modele, vague, error=error), 400)
        return RedirectResponse(f"/campaigns/modeles/{product_id}?saved=1&modele={modele}&vague={int(vague)}",
                                status_code=303)

    def available_directory(db, product_id):
        product = db.execute("SELECT id, name FROM products WHERE id = ?", (product_id,)).fetchone()
        if not product or product["name"] not in campaign_audiences.DIRECTORIES:
            raise HTTPException(404, "Sélection de campagne indisponible pour ce produit.")
        return product, campaign_audiences.directory_rows(db, product["name"])

    @router.get("/{product_id}/selection")
    def choose_audience(request: Request, product_id: int):
        with store.connect() as db:
            product, rows = available_directory(db, product_id)
            selected, revision = campaign_audiences.selection(db, product_id)
        countries = dict.fromkeys((row["country"], row["country_name"]) for row in rows)
        return render(request, "campaign_selection.html", {
            "product": product, "rows": rows, "countries": sorted(countries, key=lambda country: normalize(country[1])),
            "selected": set(selected), "revision": revision,
            "recommendation": campaign_audiences.recommend(rows),
        })

    @router.post("/{product_id}/selection")
    def set_audience(product_id: int, token: str = Form(), revision: int = Form(ge=-1),
                     selected_company: list[int] = Form(default=[])):
        require_csrf(token)
        with store.connect() as db:
            db.execute(campaign_audiences.SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            _, rows = available_directory(db, product_id)
            chosen = set(selected_company)
            if not rows or len(chosen) != len(selected_company) or not chosen.issubset({row["id"] for row in rows}):
                raise HTTPException(400, "La sélection contient une fiche indisponible ou répétée.")
            _, current = campaign_audiences.selection(db, product_id)
            if revision != current:
                raise HTTPException(409, "Cette sélection a été modifiée. Rouvrez-la avant de continuer.")
            values = campaign_audiences.unique_selection(rows, selected_company)
            db.execute("""
                INSERT INTO campaign_audiences(product_id, company_ids, revision) VALUES (?, ?, 0)
                ON CONFLICT(product_id) DO UPDATE SET company_ids = excluded.company_ids,
                    revision = campaign_audiences.revision + 1
            """, (product_id, json.dumps(values)))
        return RedirectResponse(f"/campaigns/modeles/{product_id}?vague=1", status_code=303)

    @router.post("/{product_id}/clientele")
    def parse(product_id: int, token: str = Form(), file: UploadFile = File()):
        require_csrf(token)
        with store.connect() as db:
            if not db.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone():
                raise HTTPException(404, "Produit introuvable.")
        try:
            return audience(file.file.read(CSV_BYTES + 1))
        except (csv.Error, ImportProblem) as error:
            raise HTTPException(400, str(error)) from error

    return router
