import csv
import io
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.companies import HEADERS
from marketing.storage import Storage


class AgentTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.store = Storage(path)
        self.client = self.enterContext(TestClient(create_app(store=self.store), base_url="http://localhost"))
        self.token = re.search(r'name="token" value="([^"]+)"', self.client.get("/agents").text).group(1)

    def post(self, path, **fields):
        return self.client.post(path, data={"token": self.token, **fields})

    def launch(self, mode):
        return self.post("/agents/missions", product_id=1, country="SN", sector="BTP",
                         target="Entreprises de gros œuvre", signal="Attribution publiée", limit=5, mode=mode)

    def test_directory_mission_filters_preserves_sources_and_suggests_a_decision(self):
        catalogue = io.StringIO()
        writer = csv.DictWriter(catalogue, fieldnames=sorted(HEADERS), delimiter=";")
        writer.writeheader()
        writer.writerows([
            {"nom": "Atelier Démo", "pays": "Sénégal", "categorie_secteur": "BTP"},
            {"nom": "Autre marché", "pays": "Côte d’Ivoire", "categorie_secteur": "BTP"},
            {"nom": "Cabinet Démo", "pays": "Sénégal", "categorie_secteur": "Comptabilité"},
        ])
        source = self.client.post("/entreprises/import", data={"token": self.token},
                                  files={"file": ("demo.csv", catalogue.getvalue().encode("utf-8"), "text/csv")})
        self.assertEqual(source.status_code, 200)
        mission = self.launch("directory")
        self.assertEqual(mission.status_code, 200)
        self.assertIn("Atelier Démo", mission.text)
        self.assertIn("demo.csv · Ligne 2", mission.text)
        self.assertIn("Attribution publiée", mission.text)
        self.assertNotIn("Cabinet Démo", mission.text)
        self.assertNotIn("Autre marché", mission.text)
        self.assertIn("Examiner les résultats", self.client.get("/agents?product=1").text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prospects").fetchone()[0], 0)

    def test_web_holds_candidates_until_review_then_prepares_pending_draft(self):
        with patch.dict(os.environ, {"TORODO_OPENAI_API_KEY": ""}):
            self.assertEqual(self.launch("web").status_code, 400)
        record = {"organization": "Horizon Travaux", "sector": "BTP", "country": "SN",
                  "url": "https://marches.example.test/notice-a", "fact": "L’avis cite Horizon Travaux.",
                  "fit": "Une candidature récente pourrait indiquer un besoin."}
        reply = {"status": "completed", "output": [
            {"type": "web_search_call", "status": "completed", "action": {"type": "search", "sources": [
                {"url": record["url"]}, {"url": "https://linkedin.com/company/demo"},
            ]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"companies": [
                record,
                {**record, "organization": "Lien inventé", "url": "https://marches.example.test/faux"},
                {**record, "organization": "Réseau social", "url": "https://linkedin.com/company/demo"},
                {**record, "organization": "Mauvais pays", "country": "CI"},
                record,
            ]})}]},
        ]}
        with patch.dict(os.environ, {"TORODO_OPENAI_API_KEY": "test-local"}):
            queued = self.launch("web")
            self.assertIn("La recherche est planifiée", queued.text)
            self.assertEqual(self.launch("web").url.path, queued.url.path)
            with patch("marketing.agent_web.urlopen", return_value=io.BytesIO(json.dumps(reply).encode())) as api:
                results = self.post(queued.url.path + "/run")
                payload = json.loads(api.call_args.args[0].data)
            self.assertTrue(any(tool["type"] == "web_search" for tool in payload["tools"]))
            self.assertFalse(payload["store"])
        self.assertIn("Horizon Travaux", results.text)
        self.assertIn("https://marches.example.test/notice-a", results.text)
        self.assertIn("Hypothèse de pertinence", results.text)
        self.assertNotIn("Lien inventé", results.text)
        self.assertNotIn("Mauvais pays", results.text)
        self.assertNotIn("Réseau social", results.text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_results").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prospects").fetchone()[0], 0)
        proof = results.url.path + "/results/1"
        self.assertEqual(self.client.post(proof, data={"token": "invalide", "action": "draft"}).status_code, 403)
        draft = self.post(proof, action="draft")
        self.assertEqual(draft.status_code, 200)
        self.assertIn("Validation en attente", draft.text)
        self.assertIn("L’avis cite Horizon Travaux.", draft.text)
        self.assertNotIn("Une candidature récente pourrait indiquer un besoin.", draft.text)
        self.assertNotIn("/integrations/gmail/send", draft.text)
        self.assertEqual(self.post(proof, action="draft").url.path, draft.url.path)
        self.assertIn("Relire le brouillon", self.client.get("/agents?product=1").text)
        with self.store.connect() as db:
            for table in ("prospects", "outreach_drafts"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1)
            for table in ("outreach_contacts", "outreach_permissions", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
