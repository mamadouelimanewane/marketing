"""Recherche privée dans les fonctions et dossiers de l’espace Torodo."""
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request

from .prospect_import import normalize
from .source_catalogue import COUNTRIES


GROUPS = {"features": "Fonctions", "products": "Produits", "companies": "Entreprises",
          "pipeline": "Pipeline et actions", "customers": "Cycle client"}
# Labels and paths describe available features. Keywords cover common phrasings in the search box.
FEATURES = (
    ("Lancer un produit", "/launches", "Inventaire et cibles de lancement.", "demarrer nouveau marche"),
    ("Définir un profil client", "/profiles", "Cibles, pays, décideurs et signaux d’achat.", "persona icp segment cible"),
    ("Prospecter avec les agents", "/agents", "Missions de recherche et priorités commerciales.", "agent ia prospect recherche qualification web"),
    ("Chercher dans la base entreprises", "/entreprises", "Annuaire, filtres et import de listes.", "societe prospects csv importer uemoa annuaires"),
    ("Gérer les prochaines actions", "/crm#actions-pipeline", "Échéances et suivi dans le pipeline.", "relance tache action opportunite"),
    ("Préparer une campagne", "/campaigns/modeles", "Modèles de courriel et demandes d’accord.", "brouillon campagne prospection consentement invitation batch demande accord"),
    ("Relire les brouillons", "/campaigns", "File de relecture et destinataires.", "visa envoi gmail whatsapp brouillon reponse"),
    ("Suivre les démonstrations", "/demos", "Ouvertures, activations et expirations.", "demo demonstration essai presentation"),
    ("Planifier un rendez-vous", "/assistant", "Agenda des présentations, décisions et lancements.", "assistant calendrier tache jalon rendezvous reunion"),
    ("Préparer un devis", "/offres", "Offres chiffrées et versions figées.", "prix tarif devis offre commercial"),
    ("Suivre les contrats", "/contrats", "Conditions, signatures consignées et justificatifs.", "contrat signature accord"),
    ("Suivre les abonnements", "/abonnements", "Mises en service, renouvellements et résiliations.", "abonnement recurrent renouvellement resiliation retention echeance"),
    ("Suivre la mise en service", "/mise-en-service", "Checklists, référents, dates cibles et blocages.", "onboarding configuration activation formation recette deploiement"),
    ("Ouvrir le coffre de justificatifs", "/justificatifs", "Pièces privées des contrats et abonnements.", "coffre fichier piece document preuve pdf signature"),
    ("Préparer une facture", "/facturation", "Brouillons issus des contrats et des abonnements.", "finance facture facturation echeance montant taxe tva"),
    ("Suivre les impayés", "/facturation?status=overdue", "Factures échues, soldes et brouillons de relance.", "impaye relance retard recu paiement abonnement"),
    ("Suivre les encaissements", "/facturation/encaissements", "Tableau des règlements et export des factures et impayés.", "finance comptabilite export csv reglement paiement arretes"),
    ("Consulter le journal comptable", "/facturation/journal", "Écritures de vente et de trésorerie par produit.", "journal comptable ecriture debit credit comptabilite"),
    ("Consulter le grand livre", "/facturation/livres", "Détail et soldes des écritures par compte.", "grand livre solde comptabilite"),
    ("Consulter la balance", "/facturation/livres?vue=balance", "Soldes et mouvements au débit et au crédit.", "balance comptable ouverture cloture"),
    ("Préparer la clôture mensuelle", "/facturation/cloture", "Contrôles de la balance, écarts bancaires et visa.", "cloture mensuelle periode controle ecart banque"),
    ("Consulter les états financiers", "/facturation/etats", "Bilan, résultat et trésorerie des mois clôturés.", "bilan compte resultat tableau flux tresorerie etats financiers"),
    ("Suivre les dépenses et fournisseurs", "/facturation/fournisseurs", "Factures, dettes et règlements fournisseurs.", "achat depense charge fournisseur dette paiement"),
    ("Rapprocher un relevé bancaire", "/facturation/rapprochement", "Import CSV, contrôle des virements et écarts.", "banque rapprochement bancaire releve import csv"),
    ("Tester Wave Checkout", "/paiements/wave-test", "Notifications fictives et rapprochement des règlements.", "wave mobile money paiement partiel simulation"),
    ("Planifier la facturation récurrente", "/abonnements", "Brouillons des abonnements actifs.", "facturation recurrente prelevement echeance mensuel annuel"),
    ("Simuler un règlement", "/facturation?mode=simulation", "Rapprochement fictif, paiements partiels et solde.", "simulation paiement encaissement rapprochement baobab"),
    ("Vérifier le visa d’envoi", "/visa", "Clé d’accès du propriétaire et confirmation.", "visa approbation cle passkey autorisation verrou"),
    ("Vérifier les connexions", "/integrations", "Connexions Gmail, WhatsApp et activité des agents.", "canal messagerie google oauth whatsapp meta"),
)
SCOPED_FEATURES = {"/agents", "/entreprises", "/offres", "/crm", "/campaigns", "/demos",
                   "/assistant", "/profiles", "/contrats", "/abonnements", "/facturation", "/facturation/encaissements", "/facturation/journal", "/facturation/livres",
                   "/facturation/fournisseurs",
                   "/mise-en-service", "/justificatifs"}
STOP_WORDS = {"a", "au", "aux", "comment", "d", "de", "des", "du", "en", "et", "faire", "je",
              "l", "la", "le", "les", "mon", "ou", "pour", "sur", "un", "une", "veux"}
PREVIEW = 4
PER_GROUP = 20


ACCENTS = tuple(
    (char, base)
    for base, variants in (("a", "ÀàÂâÄä"), ("c", "Çç"), ("e", "ÉéÈèÊêËë"),
                           ("i", "ÎîÏï"), ("o", "ÔôÖö"), ("u", "ÙùÛûÜü"), ("y", "Ÿÿ"))
    for char in variants
)


def normalized_records():
    # Stage the replacements to stay within SQLite's parser depth, including
    # when Turso prepares the query with all the optional tables present.
    steps, previous = [], "records"
    for start in range(0, len(ACCENTS), 8):
        name = f"norm_{start}"
        columns = []
        for column in ("name", "searchable"):
            expression = f"lower({column})" if start == 0 else column
            for char, base in ACCENTS[start:start + 8]:
                expression = f"replace({expression}, '{char}', '{base}')"
            columns.append(f"{expression} AS {column}")
        steps.append(f"{name} AS MATERIALIZED (SELECT group_key, title, detail, country, href, "
                     + ", ".join(columns) + f" FROM {previous})")
        previous = name
    return ", ".join(steps), previous


def feature_url(path, product):
    root, _, tail = path.partition("#")
    if not product or root.split("?", 1)[0] not in SCOPED_FEATURES:
        return path
    root += ("&" if "?" in root else "?") + urlencode({"product": product})
    return root + ("#" + tail if tail else "")


def find_features(terms, exact, product):
    matched = []
    for label, path, detail, keywords in FEATURES:
        title = normalize(label)
        words = f"{title} {normalize(detail)} {normalize(keywords)}"
        if all(term in words for term in terms):
            matched.append({"group_key": "features", "title": label, "detail": detail,
                            "href": feature_url(path, product), "rank": (exact not in title, not title.startswith(exact), label)})
    return sorted(matched, key=lambda entry: entry["rank"])


def records_sql(tables, kind):
    queries = []
    if kind in ("", "products"):
        queries.append("""
            SELECT 'products' AS group_key, p.name AS title, p.stage AS detail, '' AS country,
                   '/products/' || p.id AS href, p.name AS name, p.name AS searchable
            FROM products p WHERE (:product = 0 OR p.id = :product)
        """)
    if kind in ("", "companies"):
        queries.append("""
            SELECT 'companies', pr.name, 'Prospect CRM', pr.country,
                   '/prospects/' || pr.id, pr.name_key, pr.name_key
            FROM prospects pr
        """)
        if "directory_companies" in tables:
            queries.append("""
                SELECT 'companies', d.name, 'Base entreprises', d.country,
                       '/entreprises/' || d.id || CASE WHEN :product <> 0 THEN '?product=' || :product ELSE '' END,
                       d.name_key, d.name_key
                FROM directory_companies d LEFT JOIN prospects linked ON linked.id = d.prospect_id
                WHERE linked.id IS NULL OR linked.name_key <> d.name_key
            """)
    if kind in ("", "pipeline"):
        queries.extend(("""
            SELECT 'pipeline', pr.name, 'Opportunité · ' || p.name, pr.country, '/crm/' || o.id,
                   pr.name_key, pr.name_key || ' ' || p.name || ' opportunite pipeline'
            FROM opportunities o JOIN prospects pr ON pr.id = o.prospect_id JOIN products p ON p.id = o.product_id
            WHERE (:product = 0 OR o.product_id = :product)
        """, """
            SELECT 'pipeline', t.title, 'Action due le ' || t.due_on || ' · ' || pr.name || ' · ' || p.name,
                   pr.country, '/crm/' || o.id || '#actions', t.title,
                   t.title || ' ' || pr.name_key || ' ' || p.name || ' action tache'
            FROM crm_tasks t JOIN opportunities o ON o.id = t.opportunity_id
            JOIN prospects pr ON pr.id = o.prospect_id JOIN products p ON p.id = o.product_id
            WHERE t.completed_at IS NULL AND o.stage NOT IN ('won','lost') AND (:product = 0 OR o.product_id = :product)
        """))
    if kind in ("", "customers"):
        if "quote_drafts" in tables:
            queries.append("""
                SELECT 'customers', pr.name, 'Devis · ' || p.name, pr.country, '/crm/' || o.id || '/offre',
                       pr.name_key, pr.name_key || ' ' || p.name || ' offre devis'
                FROM quote_drafts q JOIN opportunities o ON o.id = q.opportunity_id
                JOIN prospects pr ON pr.id = o.prospect_id JOIN products p ON p.id = o.product_id
                WHERE (:product = 0 OR o.product_id = :product)
            """)
        if {"customer_contracts", "quote_versions"}.issubset(tables):
            queries.append("""
                SELECT 'customers', c.title, v.organization || ' · ' || v.product_name, pr.country, '/contrats/' || c.id,
                       c.title, c.title || ' ' || v.organization || ' ' || v.product_name
                       || ' contrat'
                FROM customer_contracts c JOIN quote_versions v ON v.id = c.quote_version_id
                JOIN opportunities o ON o.id = c.opportunity_id JOIN prospects pr ON pr.id = o.prospect_id
                WHERE (:product = 0 OR o.product_id = :product)
            """)
        if {"customer_subscriptions", "customer_contracts", "quote_versions"}.issubset(tables):
            queries.append("""
                SELECT 'customers', v.organization, 'Abonnement · ' || v.product_name, pr.country, '/abonnements/' || s.id,
                       v.organization, v.organization || ' ' || v.product_name || ' abonnement'
                FROM customer_subscriptions s JOIN customer_contracts c ON c.id = s.contract_id
                JOIN quote_versions v ON v.id = c.quote_version_id
                JOIN opportunities o ON o.id = c.opportunity_id JOIN prospects pr ON pr.id = o.prospect_id
                WHERE (:product = 0 OR o.product_id = :product)
            """)
        if "billing_drafts" in tables:
            label = "'Brouillon de facture'"
            invoice_join = ""
            if "billing_issued_invoices" in tables:
                label = "COALESCE('Facture ' || i.reference, 'Brouillon de facture')"
                invoice_join = "LEFT JOIN billing_issued_invoices i ON i.bill_id = b.id"
            queries.append(f"""
                SELECT 'customers', b.organization, {label} || ' · ' || b.product_name, pr.country,
                       '/facturation/' || b.id, b.organization,
                       b.organization || ' ' || b.product_name || ' facturation ' || {label}
                FROM billing_drafts b JOIN customer_contracts c ON c.id = b.contract_id
                {invoice_join}
                JOIN opportunities o ON o.id = c.opportunity_id JOIN prospects pr ON pr.id = o.prospect_id
                WHERE b.mode = 'draft' AND (:product = 0 OR b.product_id = :product)
            """)
    return queries


def find_records(db, terms, exact, product, kind):
    tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    queries = records_sql(tables, kind)
    if not queries:
        return []
    match_terms = " AND ".join(f"instr(searchable, :term{index}) > 0" for index in range(len(terms)))
    limit = PER_GROUP if kind else PREVIEW
    normalization, normalized = normalized_records()
    return db.execute(f"""
        WITH records(group_key, title, detail, country, href, name, searchable) AS (
            {" UNION ALL ".join(queries)}
        ), {normalization}, matched AS (
            SELECT group_key, title, detail, country, href,
                   COUNT(*) OVER (PARTITION BY group_key) AS total,
                   ROW_NUMBER() OVER (
                       PARTITION BY group_key
                       ORDER BY (name = :exact) DESC, (instr(name, :exact) = 1) DESC, title COLLATE NOCASE, href
                   ) AS position
            FROM {normalized} WHERE {match_terms}
        )
        SELECT * FROM matched WHERE position <= :limit ORDER BY group_key, position
    """, {"exact": exact, "product": product, "limit": limit,
          **{f"term{index}": term for index, term in enumerate(terms)}}).fetchall()


def routes(store, render, _require_csrf):
    router = APIRouter()

    @router.get("/recherche")
    def search(request: Request, q: str = Query("", max_length=150), kind: str = "", product: int = 0):
        if (kind and kind not in GROUPS) or not 0 <= product < 10**12:
            raise HTTPException(400, "Filtre de recherche invalide.")
        query = q.strip()
        exact = normalize(query)
        terms = tuple(dict.fromkeys(term for term in exact.split() if term not in STOP_WORDS)) or tuple(exact.split())
        if len(terms) > 12:
            raise HTTPException(400, "Utilisez jusqu’à douze termes de recherche.")
        entries = {key: [] for key in GROUPS}
        totals = dict.fromkeys(GROUPS, 0)
        if not kind or kind == "features":
            features = find_features(terms, exact, product)
            totals["features"] = len(features)
            entries["features"] = features if kind or not terms else features[:PREVIEW]
        if terms and kind != "features":
            with store.connect() as db:
                for row in find_records(db, terms, exact, product, kind):
                    key = row["group_key"]
                    entries[key].append(row)
                    totals[key] = row["total"]
        return render(request, "workspace_search.html", {
            "query": query, "has_terms": bool(terms), "kind": kind, "product": product, "products": store.catalogue(),
            "search_groups": GROUPS, "entries": entries, "totals": totals, "countries": COUNTRIES,
            "search_link": lambda scope: "/recherche?" + urlencode({"q": query, "product": product, "kind": scope}),
            "directory_link": "/entreprises?" + urlencode({"q": query, "product": product}),
        })

    return router
