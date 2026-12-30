"""Scénarios guidés et jeux de données entièrement fictifs."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scenario:
    title: str
    example: str
    records: tuple[tuple[str, str, str], ...]
    steps: tuple[str, str, str]


SCENARIOS = {
    "procurement": Scenario("Préparer un marché public", "Dossier fictif AO-DEMO-001",
                            (("Avis", "AO-DEMO-001", "Aménagement d’un parc fictif"),
                             ("Acheteur", "Commune Démo", "Autorité fictive"),
                             ("Pièce", "Référence technique de démonstration", "À vérifier")),
                            ("Repérer le marché", "Vérifier les pièces du dossier", "Passer en revue la préparation")),
    "health": Scenario("Tester le parcours administratif d’une clinique", "Dossier fictif CL-DEMO-001",
                       (("Structure", "Clinique Démo", "Établissement fictif"),
                        ("Dossier", "Patient Fictif 001", "Accueil administratif"),
                        ("Facture", "FAC-DEMO-001", "Exemple sans donnée médicale")),
                       ("Ouvrir le dossier d’accueil", "Vérifier le rendez-vous fictif", "Relire la facture fictive")),
    "accounting": Scenario("Suivre un dossier de cabinet", "Client fictif CAB-DEMO-001",
                           (("Client", "Société Exemple", "Dossier fictif"),
                            ("Pièce", "Justificatif de démonstration", "Pièce simulée"),
                            ("Revue", "Mission Démo", "À relire")),
                           ("Ouvrir le dossier client", "Pointer une pièce fictive", "Préparer la revue")),
    "cabinet360": Scenario(
        "Cabinet 360 · de la collecte des pièces à la revue",
        "Mission fictive C360-DEMO-001 · révision des comptes de Société Démo Baobab",
        (("Client", "Société Démo Baobab", "Organisation fictive"),
         ("Mission", "Révision des comptes · décembre N", "Collaborateur Démo → Chef de mission Démo → Associé Démo"),
         ("Pièce reçue", "Balance générale · DEMO-BAL", "À contrôler"),
         ("Pièce manquante", "Relevé bancaire de décembre · DEMO-RLV", "Bloque la revue"),
         ("Échéance", "Clôture du dossier · 15 janvier N+1", "Affectée au chef de mission"),
         ("Décision de revue", "Demander le relevé et vérifier le rapprochement", "Associé Démo")),
        ("Ouvrir la mission et affecter le chef de mission",
         "Pointer la balance reçue et relever la pièce manquante",
         "Préparer la revue et noter la décision de l’associé"),
    ),
    "commerce": Scenario("Tester une vente et sa préparation", "Commande fictive CMD-DEMO-001",
                         (("Article", "Modèle Exemple", "Deux variantes fictives"),
                          ("Stock", "Référence DEMO-001", "Disponible en simulation"),
                          ("Commande", "CMD-DEMO-001", "À préparer")),
                         ("Choisir un article", "Vérifier la disponibilité", "Relire la commande")),
    "agriculture": Scenario("Suivre une parcelle et la récolte", "Parcelle fictive AGR-DEMO-001",
                            (("Parcelle", "Parcelle Démo A", "Exploitation fictive"),
                             ("Culture", "Culture Exemple", "Cycle fictif"),
                             ("Lot", "AGR-DEMO-001", "Récolte simulée")),
                            ("Ouvrir la fiche parcelle", "Relever le suivi fictif", "Relire le lot de récolte")),
    "custom": Scenario("Tester un cas d’usage", "Dossier fictif TEST-DEMO-001",
                       (("Organisation", "Organisation Démo", "Structure fictive"),
                        ("Dossier", "TEST-DEMO-001", "Dossier simulé"),
                        ("Résultat", "Exemple de sortie", "À relire")),
                       ("Explorer le dossier fictif", "Effectuer l’action principale", "Vérifier le résultat")),
}
