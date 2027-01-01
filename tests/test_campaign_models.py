import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.companies import HEADERS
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

    def test_cabinet_directory_selection_applies_existing_model_without_preparing_envois(self):
        with self.store.connect() as db:
            product = db.execute("INSERT INTO products(name) VALUES ('Cabinet 360')").lastrowid
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=sorted(HEADERS), delimiter=";")
        writer.writeheader()
        writer.writerows([
            {"onglet": "Cabinet 360 · Sénégal", "pays": "Sénégal", "nom": "Cabinet Delta",
             "categorie_secteur": "Expertise comptable", "source_contact": "ONECCA Sénégal · Fiche annuaire",
             "source_liste": "https://www.onecca.org/fr/annuaire/cabinet-delta/"},
            {"onglet": "Cabinet 360 · Sénégal", "pays": "Sénégal", "nom": "Cabinet Echo",
             "categorie_secteur": "Conseil fiscal déclaré", "source_contact": "Annuaire communiqué",
             "source_liste": "https://example.test/echo"},
        ])
        uploaded = self.client.post("/entreprises/import", data={"token": "test"},
                                    files={"file": ("Cabinet-360-Annuaire-UEMOA-Torodo.csv", out.getvalue().encode())},
                                    follow_redirects=False)
        self.assertEqual(uploaded.status_code, 303)
        path = f"/campaigns/modeles/{product}/selection"
        page = self.client.get(path)
        self.assertIn("Cabinet Delta", page.text)
        self.assertIn("Cabinet Echo", page.text)
        self.assertIn('id="campaign-recommendation" type="application/json">[1]', page.text)
        post = {"token": "test", "revision": -1, "selected_company": [1, 2]}
        self.assertEqual(self.client.post(path, data={**post, "token": "incorrect"}).status_code, 403)
        self.assertEqual(self.client.post(path, data={**post, "selected_company": [999]}).status_code, 400)
        saved = self.client.post(path, data=post)
        self.assertIn('id="saved-campaign-audience"', saved.text)
        self.assertIn("https://www.onecca.org/fr/annuaire/cabinet-delta/", saved.text)
        self.assertNotIn("https://example.test/echo", saved.text)
        self.assertEqual(self.client.post(path, data=post).status_code, 409)
        with self.store.connect() as db:
            for table in ("prospects", "outreach_drafts", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_consent_model_is_separate_from_the_product_presentation(self):
        with self.store.connect() as db:
            product = db.execute("INSERT INTO products(name) VALUES ('Cabinet 360')").lastrowid
        path = f"/campaigns/modeles/{product}"
        consent = path + "?modele=accord&vague=1"
        self.assertIn("Acceptez-vous que je vous adresse", self.client.get(consent).text)
        self.assertEqual(self.client.get("/campaigns/modeles/1?modele=accord").status_code, 404)
        text = {"token": "test", "revision": -1, "subject": "Accord · {{entreprise}}", "body": "Acceptez-vous ?"}
        self.assertEqual(self.client.post(consent, data={**text, "token": "wrong"}).status_code, 403)
        self.assertIn("Modèle enregistré", self.client.post(consent, data=text).text)
        self.assertIn("Accord · {{entreprise}}", self.client.get(consent).text)
        self.assertNotIn("Accord · {{entreprise}}", self.client.get(path).text)
        self.assertEqual(self.client.post(consent, data=text).status_code, 409)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_sends").fetchone()[0], 0)
