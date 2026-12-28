from datetime import date, timedelta
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from marketing.app import create_app


class CRMTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.client = self.enterContext(TestClient(create_app(self.root / "test.db"), base_url="http://localhost"))
        self.token = re.search(r'name="token" value="([^"]+)"', self.client.get("/").text).group(1)
        self.yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.future = (date.today() + timedelta(days=5)).isoformat()

    def post(self, path, **data):
        return self.client.post(path, data={"token": self.token, **data})

    def sample_prospects(self):
        rows = {"lignes": [
            {"attributaire": "Études Test", "url": "https://arcop.sn/resultat-a",
             "annee": date.today().year - 3, "reference": "A", "objet": "Études et préparation d’un projet"},
            {"attributaire": "Entreprise Exemple", "url": "https://arcop.sn/resultat-b",
             "annee": date.today().year, "reference": "B", "objet": "Attribution de travaux"},
        ]}
        preview = self.client.post("/prospects/import", data={"source_id": 1, "token": self.token},
                                   files={"file": ("attributions.json", json.dumps(rows), "application/json")})
        self.assertEqual(self.post(preview.url.path, action="confirm").status_code, 200)

    def sample_capability(self):
        (self.root / "README.md").write_text("Le logiciel prépare une liste des pièces à rassembler.", encoding="utf-8")
        self.post("/products/1/scan", root=str(self.root), files="README.md")
        self.post("/products/1/evidence/1", claim="Préparation de la liste des pièces", action="approve")

    def open_opportunity(self, profile=1):
        return self.post("/crm", prospect_id=1, profile_id=profile, kind="followup",
                         title="Vérifier la fréquence de soumission", due=self.yesterday)

    def test_score_uses_organization_evidence_age_and_product_approval(self):
        self.sample_prospects()
        self.sample_capability()
        self.assertEqual(self.open_opportunity().url.path, "/crm/1")
        self.assertEqual(self.open_opportunity().url.path, "/crm/1")
        score = {
            "fit_level": "confirmed", "fit_observation": 1, "fit_reason": "La publication précise l’activité ciblée.",
            "signal_observation": 1, "signal_reason": "Ce marché établit une participation historique.",
            "capacity_evidence": 1, "capability_reason": "La checklist répond à la préparation des pièces.",
            "hypothesis": "Vérifier si la préparation prend plusieurs jours.",
        }
        self.assertEqual(self.post("/crm/1/qualification", **{**score, "fit_observation": 2}).status_code, 400)
        result = self.post("/crm/1/qualification", **score)
        self.assertIn("75/100", result.text)
        self.assertIn("plafond 10 pour les signaux", result.text)
        self.assertIn("https://arcop.sn/resultat-a", result.text)
        self.assertIn("Vérifier si la préparation prend plusieurs jours.", result.text)
        self.post("/products/1/evidence/1", action="withdraw")
        self.post("/products/1/evidence/1", action="approve", claim="Nouvelle capacité à requalifier")
        self.assertIn("50/100", self.client.get("/crm/1").text)
        self.assertIn("sa preuve a été archivée", self.client.get("/crm/1").text)

    def test_launches_are_product_specific_and_pipeline_tracks_due_work(self):
        self.assertIn("Dakar Fashion Week", self.client.get("/launches").text)
        cabinet = self.post("/launches/cabinet")
        self.assertIn("Cabinets d’expertise comptable OHADA", cabinet.text)
        profile_id = int(re.search(r'id="profil-(\d+)"', cabinet.text).group(1))
        self.post("/launches/cabinet")
        self.sample_prospects()
        self.sample_capability()
        self.open_opportunity()
        self.assertEqual(self.open_opportunity(profile_id).url.path, "/crm/2")
        self.assertEqual(self.post("/crm/2/qualification", fit_level="unknown", capacity_evidence=1,
                                  capability_reason="Preuve d’un autre produit.").status_code, 400)
        board = self.client.get("/crm?product=2")
        self.assertIn("Cabinet 360", board.text)
        self.assertEqual(board.text.count('href="/crm/2#actions"'), 1)
        self.assertNotIn('href="/crm/1#actions"', board.text)
        task = {"kind": "followup", "title": "Prévoir un entretien", "due": self.yesterday}
        self.post("/crm/1/tasks", **task)
        self.post("/crm/1/tasks", **task)
        self.assertEqual(self.client.get("/crm?product=1").text.count('href="/crm/1#actions"'), 2)
        self.post("/crm/1/tasks/3", action="reschedule", due=self.future)
        self.assertEqual(self.client.get("/crm?product=1").text.count('href="/crm/1#actions"'), 1)
        self.assertEqual(self.post("/crm/2/tasks/1", action="complete").status_code, 400)
        self.post("/crm/1/tasks/1", action="complete")
        self.assertEqual(self.client.get("/crm?product=1").text.count('href="/crm/1#actions"'), 0)
        self.assertEqual(self.post("/crm/1/stage", stage="lost", revision=0).status_code, 400)
        lost = self.post("/crm/1/stage", stage="lost", revision=0, reason="Budget ajourné")
        self.assertIn("Budget ajourné", lost.text)
        self.assertIn("actions ouvertes sont suspendues", lost.text)
        self.assertEqual(self.post("/crm/1/stage", stage="discussion", revision=0).status_code, 400)
        self.assertEqual(self.post("/crm/1/stage", stage="discussion", revision=1).status_code, 200)
        self.post("/crm/1/notes", text="Le prospect souhaite un rendez-vous en janvier.")
        self.assertIn("Le prospect souhaite un rendez-vous", self.client.get("/crm/1").text)

    def test_profiles_can_be_created_and_edited_with_per_country_sources(self):
        fields = {"product_id": 1, "country": "SN", "name": "Petits fournisseurs",
                  "priority": "À tester", "organizations": "Entreprises de fournitures",
                  "user_role": "Chargé des offres", "decision_role": "Gérant",
                  "signal": "Résultat d’attribution", "question": "Quel est votre besoin ?",
                  "sources": ["facebook", "sn-appel"]}
        result = self.post("/profiles/new", **fields)
        self.assertIn("Petits fournisseurs", result.text)
        self.assertNotEqual(result.url.fragment, "")
        profile_id = result.url.fragment.removeprefix("profil-")
        bad = self.post(f"/profiles/{profile_id}/edit", **{**fields, "sources": "ci-dgmp"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("doivent correspondre au pays", bad.text)
        updated = self.post(f"/profiles/{profile_id}/edit", **{**fields, "name": "Fournisseurs locaux"})
        self.assertIn("Fournisseurs locaux", updated.text)
        self.assertIn("Facebook", updated.text)
