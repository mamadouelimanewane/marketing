from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.storage import Storage


class CampaignModelTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "test.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="test"),
                                                   base_url="http://localhost"))

    def test_preview_accepts_minimal_list_without_creating_messages(self):
        imported = self.client.post("/campaigns/modeles/1/clientele", data={"token": "test"},
                                    files={"file": ("liste.csv", "entreprise\nKora\nKÔRA\nXaalis\n".encode())})
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.json(), {"records": [
            {"entreprise": "Kora", "pays": "", "preuve": ""},
            {"entreprise": "Xaalis", "pays": "", "preuve": ""},
        ], "duplicates": 1, "incomplete": 0})
        with self.store.connect() as db:
            for table in ("prospects", "outreach_drafts", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_model_revision_and_optional_proof(self):
        self.assertIn("les marchés publics pour", self.client.get("/campaigns/modeles/1").text)
        saved = {"token": "test", "revision": -1, "subject": "À {{entreprise}}", "body": "{{preuve}}"}
        self.assertIn("Modèle enregistré", self.client.post("/campaigns/modeles/1", data=saved).text)
        self.assertEqual(self.client.post("/campaigns/modeles/1", data=saved).status_code, 409)
        text = "nom;pays;fait_source;url_source\nAtelier A;Mali;Un avis public;https://example.test/avis\nAtelier B;Togo;À confirmer;\n"
        imported = self.client.post("/campaigns/modeles/1/clientele", data={"token": "test"},
                                    files={"file": ("liste.csv", text.encode())}).json()
        self.assertEqual(imported["incomplete"], 1)
        self.assertIn("https://example.test/avis", imported["records"][0]["preuve"])
        self.assertEqual(imported["records"][1]["preuve"], "")
