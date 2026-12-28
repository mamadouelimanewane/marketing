"""Pistes de lancement issues de l’inventaire Gravity du 28 décembre 2026."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Launch:
    name: str
    repository: str
    evidence: str
    profile: str
    audience: str
    user: str
    buyer: str
    signal: str
    question: str
    sources: tuple[str, ...]
    idea: str


LAUNCHES = {
    "appel": Launch(
        "Appeldoffres", "marchepublic", "README.md",
        "PME soumissionnaires du BTP", "PME sénégalaises qui suivent et préparent des réponses à des marchés.",
        "Chargé des dossiers", "Dirigeant de la PME",
        "Consultations pertinentes ou soumission publiée, avec référence et date.",
        "À quelle étape perdez-vous le plus de temps entre la veille et le dépôt ?",
        ("marchepublic", "sn-arcop", "sn-appel"),
        "Tester une liste courte par spécialité, puis une checklist de dossier sur un marché récent.",
    ),
    "robes": Launch(
        "Boutique de robes", "", "Projet décrit par Mamadou. Dépôt et mode de vente à confirmer.",
        "Ateliers et boutiques de robes à Dakar", "Boutiques et ateliers qui publient un catalogue et prennent des commandes en ligne.",
        "Vendeur ou responsable des commandes", "Gérante ou propriétaire de la boutique",
        "Catalogue actif, vente par messagerie ou prise de commandes publiquement indiquée.",
        "Qui exploite le logiciel : ta propre boutique ou des boutiques clientes ? Comment gèrent-elles tailles et commandes ?",
        ("sn-fashion-week", "facebook", "sn-fidak"),
        "Tester tailles, disponibilités et commande mobile. Si c’est ta propre boutique, tester aussi une collection et un formulaire entrant auprès du grand public.",
    ),
    "sante": Launch(
        "Gravity Santé", "gravity-sante-audit", "README.md · gestion de clinique décrite",
        "Cliniques privées et centres de soins", "Cliniques privées multi-services et centres de soins. Hôpitaux à étudier ensuite.",
        "Accueil, facturation et personnel soignant", "Direction de la clinique ou responsable informatique",
        "Ouverture de site, extension de services ou demande publique de numérisation.",
        "Quel parcours gagnerait le plus à être repris de l’accueil à la facturation ?",
        ("sn-esante", "sn-appel", "sn-medecins"),
        "Tester une démo accueil → consultation → facturation avec des dossiers fictifs, puis vérifier les besoins de migration et de droits par rôle.",
    ),
    "cabinet": Launch(
        "Cabinet 360", "expert/cabinet-expert-ohada", "README.md · ERP pour cabinets d’expertise comptable OHADA",
        "Cabinets d’expertise comptable OHADA", "Cabinets sénégalais qui gèrent plusieurs dossiers clients et coordonnent des collaborateurs.",
        "Chef de mission ou collaborateur", "Associé gérant",
        "Équipe de plusieurs collaborateurs, recrutement de chefs de mission ou croissance du portefeuille documentée.",
        "Comment l’équipe suit-elle les pièces reçues, les échéances et la revue des dossiers ?",
        ("sn-experts-comptables", "linkedin"),
        "Tester la reprise d’un dossier fictif depuis un tableur, la liste des pièces manquantes et la revue par l’associé.",
    ),
    "lex": Launch(
        "LexPremium", "Avocat", "LexPremium_Brochure_Commerciale_2026.md · positionnement juridique",
        "Cabinets d’avocats avec équipe", "Cabinets sénégalais qui partagent le suivi des dossiers et des échéances.",
        "Collaborateur ou secrétariat", "Associé ou responsable du cabinet",
        "Pluralité de collaborateurs ou ouverture de bureau, indiquée par le cabinet.",
        "Quel délai ou document est le plus difficile à partager dans l’équipe ?",
        ("sn-avocats", "linkedin"),
        "Tester le parcours d’ouverture d’un dossier fictif et le rappel d’une échéance, avec une revue des accès par rôle.",
    ),
    "livi": Launch(
        "LiviPro", "livipro", "README.md · exécution logistique et vente B2B",
        "Grossistes et distributeurs", "Grossistes et distributeurs sénégalais qui assurent des tournées et de la vente terrain.",
        "Dispatcher ou superviseur terrain", "Directeur des opérations ou propriétaire",
        "Réseau de distribution, nouveau dépôt ou flotte décrits publiquement.",
        "Combien de litiges portent sur une livraison, un encaissement ou un retour ?",
        ("sn-fidak", "sn-asepex", "linkedin"),
        "Tester une tournée avec preuve de livraison et retour de marchandise, notamment sur connexion instable.",
    ),
    "jamaal": Launch(
        "JAMAAL", "jamaal", "README.md · parfums et cosmétiques, réseau de revendeurs au Sénégal",
        "Revendeurs de parfums et cosmétiques", "Revendeurs indépendants et boutiques de beauté qui commercialisent déjà des gammes au Sénégal.",
        "Revendeur ou vendeur", "Responsable de la boutique",
        "Gamme lancée, boutique professionnelle ou réseau de distribution annoncé.",
        "Qu’est-ce qui freine le réassort et la vente chez les revendeurs ?",
        ("facebook", "sn-fidak"),
        "Tester un catalogue partageable et un parcours de réassort rapide pour les revendeurs.",
    ),
    "staprocom": Launch(
        "STAPROCOM Boutique", "staprocom-boutique", "README.md · boutique en ligne avec stock",
        "Commerces avec un stock physique", "Commerces de détail et distributeurs qui veulent publier une partie de leur assortiment.",
        "Gestionnaire de stock ou caisse", "Responsable du commerce",
        "Assortiment public et point de vente ou stock annoncé.",
        "À quelle fréquence le stock publié diverge-t-il de la disponibilité en magasin ?",
        ("facebook", "sn-fidak", "sn-asepex"),
        "Tester avec une seule catégorie de produits, en mesurant les erreurs de disponibilité et le temps de mise en ligne.",
    ),
    "noor-eat": Launch(
        "NOOR EAT", "noor-eat", "README.md · plateforme de livraison de repas",
        "Restaurants qui organisent des livraisons", "Restaurants indépendants et petits réseaux avec commandes à distance au Sénégal.",
        "Responsable des commandes", "Gérant du restaurant",
        "Menu public et service de livraison annoncé.",
        "Quelles commandes sont difficiles à confirmer ou livrer aux heures de pointe ?",
        ("facebook", "sn-fidak"),
        "Tester une zone de livraison et un menu court, en mesurant le délai de confirmation et les commandes annulées.",
    ),
}

INVENTORY = (
    ("Pistes de lancement documentées", "marchepublic, gravity-sante-audit, expert/cabinet-expert-ohada, Avocat, livipro, jamaal, staprocom-boutique, noor-eat"),
    ("Santé et immobilier à préciser", "dentiste1 (Dentiste Lite), oumydia (Noor Immo), zillow-clone (Diwaan Immo)"),
    ("Institutionnel et projets sur mesure", "apix, apix-pap, apix-pap-backend, artp, aspt, culte-senegal, maritalia-digital, sapco"),
    ("Autres produits et prototypes à vérifier", "livreur, noordrive, publisis (Noormarket), onboard"),
    ("Supports, archives et variantes à rapprocher", "docavocat, jamaal_video, jamaal-github-publish, jamaal-online-fix, jamaal-publish-clean, marchepublic_archive_monorepo, mon-clone, sapcodocs, InfraSenegal-Presentation, mi"),
    ("Outils, caches et dossiers de travail", "marketing, BLA-controle, audit-images-staprocom, node-compile-cache, .infra-demo, .maritalia-doc-work"),
)
