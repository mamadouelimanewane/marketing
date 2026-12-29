"""Préparation locale de plans de lancement par produit, public et territoire."""

import json
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .crm_storage import active_capacities
from .prospect_storage import list_sources
from .prospect_import import normalize
from .source_catalogue import COUNTRIES


SCHEMA = """
CREATE TABLE IF NOT EXISTS launch_plans (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    settings TEXT NOT NULL,
    plan TEXT NOT NULL,
    profile_id INTEGER REFERENCES client_profiles(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(product_id, settings, plan)
);
"""

SECTORS = {
    "agriculture": ("Agriculture", r"agricol|agricultur|parcell|recolt|maraich|cooperativ",
                    "Coopératives et exploitations agricoles", "Responsable de production", "Gérant ou responsable de coopérative",
                    "Suivi des parcelles et des récoltes", "une parcelle et un lot fictifs",
                    "Tester un suivi mobile et la reprise du travail après une coupure de connexion.",
                    ("sn-ancar", "ci-anader")),
    "procurement": ("Marchés publics", r"appeldoffres|appel d offres|marches publics|soumission",
                    "PME qui répondent à des marchés", "Chargé des dossiers", "Dirigeant",
                    "Préparation des dossiers d’appel d’offres", "un marché et ses pièces fictives",
                    "Tester une veille par secteur et une checklist sur un marché exemple.",
                    ("marchepublic", "sn-arcop", "sn-appel", "ci-dgmp", "bj-dnc", "tg-passe", "bf-dgcmef", "ml-dgmp")),
    "health": ("Santé", r"sante|cliniqu|hopit|dentist",
               "Cliniques et centres de soins", "Responsable de l’accueil", "Direction de l’établissement",
               "Organisation du parcours administratif", "un accueil et une facturation fictifs",
               "Mesurer les besoins de reprise de données et de droits par rôle sur une démo sans dossier réel.",
               ("sn-esante", "sn-appel")),
    "accounting": ("Comptabilité", r"comptab|cabinet 360|ohada|fiscalit",
                   "Cabinets d’expertise comptable", "Chef de mission", "Associé gérant",
                   "Suivi des pièces, échéances et revues", "un dossier client fictif",
                   "Tester la reprise d’un dossier depuis un tableur et identifier les pièces manquantes.",
                   ("sn-experts-comptables",)),
    "commerce": ("Commerce et mode", r"boutiqu|robe|commerce|cosmetiqu|catalogue|stock",
                 "Commerces et revendeurs", "Responsable des commandes", "Propriétaire",
                 "Gestion de l’assortiment et des commandes", "une commande et un stock fictifs",
                 "Tester une commande sur mobile, les variantes et le choix livraison ou retrait.",
                 ("sn-fashion-week", "sn-fidak", "sn-asepex")),
    "generic": ("Autre activité", "",
                "Organisations ayant le besoin décrit", "Utilisateur métier", "Responsable du budget",
                "Organisation du travail métier", "un dossier fictif",
                "Choisir une opération fréquente et la mesurer sur un parcours court.",
                ("sn-fidak", "sn-asepex")),
}
DIRECTORY_SECTORS = {
    "agriculture": {"Agriculture"},
    "procurement": {"BTP", "Architecture", "Ingénierie"},
    "health": {"Santé"},
    "accounting": {"Comptabilité"},
    "commerce": {"Artisanat", "Commerce/Chambre consulaire", "Commerce/Export"},
    "generic": {"Patronat", "Commerce/Chambre consulaire"},
}
CHANNELS = {"web": "Page de présentation", "email": "Courriel autorisé", "facebook": "Facebook",
            "whatsapp": "WhatsApp autorisé", "event": "Événements et partenaires"}
SCOPES = {"local": "Ville ou quartier", "country": "Pays", "region": "Afrique de l’Ouest"}
AGES = {"unspecified": "Adultes, tranche à préciser", "18-24": "18–24 ans", "25-44": "25–44 ans", "45-64": "45–64 ans", "65+": "65 ans et plus"}
BUDGETS = {"unknown": "Budget à découvrir", "entry": "Budget serré", "standard": "Budget intermédiaire", "premium": "Budget élevé"}
ZONES = {
    ("SN", "dakar"): "Proposer un rendez-vous court à Dakar et demander dans quelle commune le pilote serait utilisé.",
    ("SN", "thies"): "Proposer une prise en main avec une organisation de Thiès et vérifier les besoins de formation sur place.",
    ("CI", "abidjan"): "Proposer un entretien à Abidjan et valider les pratiques locales, le support et les modalités de facturation.",
}


def infer_sector(text):
    normalized = normalize(text)
    return next((key for key, item in SECTORS.items() if item[1] and re.search(item[1], normalized)), "generic")


def generate_plan(product, capacities, settings, sources):
    sector = settings["sector"]
    if sector == "auto":
        hints = " ".join((product["name"], product["value"], product["audience"], settings["brief"],
                          *(item["claim"] for item in capacities)))
        sector = infer_sector(hints)
    label, _, audience, user, buyer, problem, demo, adaptation, defaults = SECTORS[sector]
    audience = settings["segment"] or (audience if settings["audience"] == "b2b"
                                       else "Clients adultes intéressés par cet usage")
    if settings["audience"] == "b2c":
        user, buyer = "Utilisateur final", "Client final"
    country = settings["country"]
    area = settings["area"]
    scope = settings["scope"]
    territory = f"{area}, {COUNTRIES[country]}" if scope == "local" else COUNTRIES[country]
    if scope == "region":
        territory = f"Afrique de l’Ouest, avec un premier pilote au {COUNTRIES[country]}" if country == "SN" else (
            f"Afrique de l’Ouest, avec {COUNTRIES[country]} comme marché pilote"
        )
        geography = "Préparer une variante par pays et comparer la demande dans le marché pilote avant d’étendre le lancement."
    elif scope == "local":
        geography = ZONES.get((country, normalize(area)), f"Tester le parcours avec des utilisateurs de {area} et confirmer les besoins locaux.")
    else:
        geography = f"Valider les usages dans une première localité de ce marché ({COUNTRIES[country]}), puis dans une zone différente."

    angle = {
        "entry": "Proposer un essai court et mesurer le coût total avec le client.",
        "standard": "Comparer l’effort de mise en place avec le bénéfice observable lors du pilote.",
        "premium": "Évaluer les besoins de support, d’intégration et de déploiement avec le décideur.",
        "unknown": "Interroger le segment sur le budget et les modalités d’achat avant de fixer une offre.",
    }[settings["budget"]]
    age_focus = {
        "unspecified": "Vérifier les habitudes de recherche et l’accessibilité du parcours auprès du public adulte.",
        "18-24": "Tester une démonstration courte sur mobile et comparer les demandes volontaires obtenues.",
        "25-44": "Tester un scénario concret et une prise de rendez-vous depuis un mobile.",
        "45-64": "Comparer un support écrit étape par étape et une prise en main accompagnée.",
        "65+": "Tester la lisibilité des supports et une option d’accompagnement, selon les retours des participants.",
    }[settings["age"]]
    selected = set(settings["sources"])
    selected.update(defaults)
    selected.add("linkedin")
    relevant = [item for item in sources if item["country"] in {country, ""}
                and item["directory_status"] == "vérifié" and item["sector"] in DIRECTORY_SECTORS[sector]]
    relevant.sort(key=lambda item: (item["country"] != country, item["name"].casefold()))
    selected.update(item["slug"] for item in relevant[:4])
    if "facebook" in settings["channels"]:
        selected.add("facebook")
    if country == "SN":
        selected.add("sn-ansd")
    selected = [item for item in sources if item["slug"] in selected and item["country"] in {"", country}]

    fact = f"Capacité vérifiée : {capacities[0]['claim']}." if capacities else "Nous préparons un parcours d’essai et recueillons les besoins."
    product_name = product["name"]
    question = f"Comment gérez-vous aujourd’hui ce sujet dans votre zone ({area or COUNTRIES[country]}) et quelle amélioration serait prioritaire ?"
    intro = f"{product_name} · {problem}. Pilote prévu pour {territory}. {fact}"
    samples = {
        "web": f"{intro}\n{angle}\nDemander une démonstration.",
        "facebook": f"{intro}\n{geography}\nSi vous souhaitez contribuer au test, demandez une démonstration.",
        "email": f"Bonjour,\nJe travaille sur {product_name} et souhaite échanger sur ce sujet : {problem.lower()}.\n"
                 f"{question}\nSeriez-vous disponible pour un court échange ?\nMamadou",
        "whatsapp": f"Bonjour, ici Mamadou. Pour notre échange sur {product_name}, je peux montrer {demo}. Quel créneau vous convient ?",
        "event": f"Présentation de {product_name} pour {audience.lower()}. Parcours proposé : {demo}. {geography}",
    }
    return {
        "sector": label, "territory": territory, "audience": audience, "user": user, "buyer": buyer,
        "question": question, "angle": angle, "geography": geography, "age_focus": age_focus, "problem": problem,
        "demo": demo, "adaptation": adaptation, "claims": [dict(item) for item in capacities],
        "sources": [{key: item[key] for key in ("slug", "name")} for item in selected],
        "samples": [{"channel": name, "text": samples[key]} for key, name in CHANNELS.items() if key in settings["channels"]],
        "measures": ("Demandes de démo autorisées", "Démos activées", "Retours sur le budget", "Conversions confirmées"),
    }


def routes(store, render, require_csrf):
    router = APIRouter()

    def load(product_id, plan_id=None):
        with store.connect() as db:
            product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            sources = sorted(list_sources(db), key=lambda item: item["name"].casefold())
            saved = db.execute("SELECT * FROM launch_plans WHERE product_id = ? ORDER BY id DESC", (product_id,)).fetchall()
        if product is None:
            raise HTTPException(404, "Produit introuvable.")
        selected = next((row for row in saved if row["id"] == plan_id), None) if plan_id is not None else None
        if plan_id is not None and selected is None:
            raise HTTPException(404, "Plan introuvable.")
        return product, sources, saved, selected

    def show(request, product_id, plan_id=None, error=None, entered=None):
        product, sources, saved, row = load(product_id, plan_id)
        settings = entered or (json.loads(row["settings"]) if row else {
            "country": "SN", "scope": "local", "area": "Dakar", "sector": "auto", "audience": "b2b",
            "age": "unspecified", "budget": "unknown", "channels": ["web", "email"], "sources": [],
        })
        return render(request, "strategy.html", {
            "product": product, "sources": sources, "plans": [
                {"id": item["id"], "territory": json.loads(item["plan"])["territory"]} for item in saved
            ], "row": row, "settings": settings, "plan": json.loads(row["plan"]) if row else None,
            "countries": COUNTRIES, "sectors": SECTORS, "scopes": SCOPES, "ages": AGES,
            "budgets": BUDGETS, "channels": CHANNELS, "error": error,
        }, 400 if error else 200)

    @router.get("/products/{product_id}/strategy")
    def form(request: Request, product_id: int, plan: int | None = None):
        return show(request, product_id, plan)

    @router.post("/products/{product_id}/strategy")
    async def prepare(request: Request, product_id: int):
        form = await request.form()
        require_csrf(str(form.get("token", "")))
        product, sources, _, _ = load(product_id)
        settings = {key: " ".join(str(form.get(key, "")).split()) for key in (
            "country", "scope", "area", "sector", "audience", "age", "budget", "brief", "segment",
        )}
        settings["channels"] = sorted({str(value) for value in form.getlist("channels")})
        settings["sources"] = sorted({str(value) for value in form.getlist("sources")})
        allowed = {item["slug"] for item in sources if item["country"] in {"", settings["country"]}}
        if (settings["country"] not in COUNTRIES or settings["scope"] not in SCOPES
                or settings["sector"] not in {*SECTORS, "auto"} or settings["age"] not in AGES
                or settings["budget"] not in BUDGETS or settings["audience"] not in {"b2b", "b2c"}
                or len(settings["brief"]) > 700 or len(settings["segment"]) > 115 or len(settings["area"]) > 80
                or (settings["scope"] == "local" and not settings["area"])
                or not settings["channels"] or not set(settings["channels"]).issubset(CHANNELS)
                or not set(settings["sources"]).issubset(allowed)):
            return show(request, product_id, error="Vérifiez la zone, le segment, les canaux et le pays des sources.", entered=settings)
        if settings["scope"] != "local":
            settings["area"] = ""
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            plan = generate_plan(product, active_capacities(db, product_id), settings, sources)
            packed = tuple(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in (settings, plan))
            db.execute("INSERT OR IGNORE INTO launch_plans(product_id, settings, plan) VALUES (?, ?, ?)",
                       (product_id, *packed))
            plan_id = db.execute("SELECT id FROM launch_plans WHERE product_id = ? AND settings = ? AND plan = ?",
                                 (product_id, *packed)).fetchone()["id"]
        return RedirectResponse(f"/products/{product_id}/strategy?plan={plan_id}#plan", status_code=303)

    @router.post("/products/{product_id}/strategy/{plan_id}/profile")
    def save_profile(product_id: int, plan_id: int, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM launch_plans WHERE id = ? AND product_id = ?", (plan_id, product_id)).fetchone()
            if row is None:
                raise HTTPException(404, "Plan introuvable.")
            settings, plan = json.loads(row["settings"]), json.loads(row["plan"])
            if settings["audience"] != "b2b":
                raise HTTPException(409, "Le profil CRM est réservé aux organisations. Conservez ce plan comme campagne grand public.")
            if row["profile_id"] is None:
                territory = settings["area"] or SCOPES[settings["scope"]]
                suffix = f" · {territory[:45]} · plan {plan_id}"
                name = plan["audience"][:160 - len(suffix)].rstrip() + suffix
                profile_id = db.execute("""
                    INSERT INTO client_profiles(product_id, slug, country, name, priority, organizations,
                        user_role, decision_role, signal, question, sources) VALUES (?, ?, ?, ?, 'À tester', ?, ?, ?, ?, ?, ?)
                """, (product_id, f"plan-{plan_id}", settings["country"], name, plan["audience"], plan["user"],
                      plan["buyer"], f"Observation publiée liée au besoin : {plan['problem'].lower()}.",
                      plan["question"], json.dumps([item["slug"] for item in plan["sources"]]))).lastrowid
                db.execute("UPDATE launch_plans SET profile_id = ? WHERE id = ?", (profile_id, plan_id))
            else:
                profile_id = row["profile_id"]
        return RedirectResponse(f"/profiles?product={product_id}#profil-{profile_id}", status_code=303)

    return router
