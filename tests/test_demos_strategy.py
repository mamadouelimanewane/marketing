from contextlib import closing
from datetime import date
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.demo_guest import create_guest


class DemoStrategyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "test.db"
        self.admin = self.enterContext(TestClient(create_app(self.db), base_url="http://localhost"))
        self.token = re.search(r'name="token" value="([^"]+)"', self.admin.get("/").text).group(1)

    def post(self, path, **data):
        return self.admin.post(path, data={"token": self.token, **data})

    def make_opportunities(self):
        sample = {"lignes": [
            {"attributaire": "Organisation privée alpha", "url": "https://arcop.sn/notice-a", "annee": 2023},
            {"attributaire": "Organisation privée bêta", "url": "https://arcop.sn/notice-b", "annee": 2023},
        ]}
        preview = self.admin.post("/prospects/import", data={"source_id": 1, "token": self.token},
                                  files={"file": ("attributions.json", json.dumps(sample), "application/json")})
        self.post(preview.url.path, action="confirm")
        for prospect_id in (1, 2):
            self.post("/crm", prospect_id=prospect_id, profile_id=1, kind="demo",
                      title="Préparer le scénario", due=date.today().isoformat())

    def create_demo(self, opportunity, scenario, title):
        prepared = self.post(f"/crm/{opportunity}/demos", scenario=scenario, days=7, title=title,
                             objective="Tester le dossier fictif.", step_one="Ouvrir la référence fictive",
                             step_two="Contrôler le dossier", step_three="Confirmer le résultat")
        self.assertEqual(prepared.status_code, 200)
        return re.search(r'/open#([A-Za-z0-9_-]{43})', prepared.text).group(1)

    def test_two_demo_spaces_are_isolated_and_activation_requires_a_step(self):
        self.make_opportunities()
        invite_a = self.create_demo(1, "agriculture", "Parcelle test alpha")
        invite_b = self.create_demo(2, "health", "Simulation test bêta")
        preview = self.admin.get("/demos/1/presentation")
        self.assertIn("Parcelle Démo A", preview.text)
        self.assertNotIn(invite_a, preview.text)
        self.assertNotIn("Démo ouverte", self.admin.get("/crm/1").text)
        self.assertNotIn(invite_a.encode(), self.db.read_bytes())
        app = create_guest(self.db)
        guest_a = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8766"))
        guest_b = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8766"))
        opened_a = guest_a.post("/open", data={"token": invite_a})
        opened_b = guest_b.post("/open", data={"token": invite_b})
        self.assertIn("Parcelle Démo A", opened_a.text)
        self.assertIn("Patient Fictif 001", opened_b.text)
        self.assertNotIn("Organisation privée alpha", opened_a.text)
        self.assertNotIn("Simulation test bêta", opened_a.text)
        self.assertEqual(guest_b.get(opened_a.url.path).status_code, 404)
        self.assertEqual(guest_b.get(opened_a.url.path, headers={
            "Cookie": f"marketing_demo={guest_b.cookies.get('marketing_demo')}",
        }).status_code, 404)
        self.assertEqual(guest_a.get("/crm").status_code, 404)
        self.assertIn("Démo ouverte", self.admin.get("/crm/1").text)
        self.assertNotIn("Démo activée", self.admin.get("/crm/1").text)
        action = opened_a.url.path + "/steps"
        proof = re.search(r'name="proof" value="([^"]+)"', opened_a.text).group(1)
        self.assertEqual(guest_a.post(action + "/1", data={"proof": "bad"}).status_code, 404)
        self.assertEqual(guest_a.post(action + "/2", data={"proof": proof}).status_code, 409)
        self.assertIn("1/3", guest_a.post(action + "/1", data={"proof": proof}).text)
        guest_a.post(action + "/1", data={"proof": proof})
        self.assertEqual(self.admin.get("/crm/1").text.count("Démo activée"), 1)
        self.assertNotIn("Démo activée", self.admin.get("/crm/2").text)
        self.assertIn("Appeldoffres</th><td>2</td><td>0</td><td>0</td><td>2</td><td>1</td><td>0</td>",
                      self.admin.get("/pilotage").text)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE demo_spaces SET expires_at = 1 WHERE id = 1")
            db.commit()
        self.assertEqual(guest_a.get(opened_a.url.path).status_code, 404)
        self.assertEqual(guest_a.post(action + "/2", data={"proof": proof}).status_code, 404)
        self.assertEqual(guest_a.post("/open", data={"token": invite_a}).status_code, 404)
        rotated = self.post("/demos/1", action="rotate", days=3)
        new_code = re.search(r'/open#([A-Za-z0-9_-]{43})', rotated.text).group(1)
        self.assertNotEqual(invite_a, new_code)
        self.assertEqual(guest_a.post("/open", data={"token": invite_a}).status_code, 404)
        reopened = guest_a.post("/open", data={"token": new_code})
        self.assertIn("1/3", reopened.text)
        new_proof = re.search(r'name="proof" value="([^"]+)"', reopened.text).group(1)
        self.assertIn("2/3", guest_a.post(action + "/2", data={"proof": new_proof}).text)
        self.assertIn("3/3", guest_a.post(action + "/3", data={"proof": new_proof}).text)
        self.post("/demos/1", action="revoke")
        daily = self.admin.get("/pilotage").text
        self.assertIn("Appeldoffres</th><td>2</td><td>0</td><td>0</td><td>2</td><td>1</td><td>1</td>", daily)
        self.assertNotIn("Parcelle test alpha", daily)
        self.assertEqual(guest_a.post("/open", data={"token": new_code}).status_code, 404)
        self.assertEqual(guest_a.get(opened_a.url.path).status_code, 404)
        self.assertEqual(guest_b.get(opened_b.url.path).status_code, 200)

    def test_new_agriculture_product_generates_distinct_geographic_plans(self):
        self.post("/products", name="Parcelles Nouveau")
        fields = {"country": "SN", "scope": "local", "area": "Thiès", "sector": "auto",
                  "audience": "b2b", "age": "25-44", "budget": "entry", "brief": "Suivre les récoltes des coopératives.",
                  "channels": ["web", "facebook"], "sources": []}
        first = self.post("/products/2/strategy", **fields)
        self.assertIn("Agriculture · Thiès, Sénégal", first.text)
        self.assertIn("ANCAR Sénégal", first.text)
        self.assertIn("Facebook", first.text)
        self.assertIn("essai court", first.text)
        self.assertIn("échange exploratoire", first.text)
        self.assertEqual(self.post("/products/2/strategy", **fields).url, first.url)
        second = self.post("/products/2/strategy", **{**fields, "country": "CI", "area": "Abidjan", "budget": "premium"})
        self.assertIn("Abidjan, Côte d’Ivoire", second.text)
        self.assertIn("ANADER Côte d’Ivoire", second.text)
        self.assertIn("besoins de support", second.text)
        self.assertNotIn("ANCAR Sénégal", re.search(r'<section class="panel" id="plan">([\s\S]*?)</section>', second.text).group(1))
        profile = self.post("/products/2/strategy/2/profile")
        self.assertIn("Coopératives et exploitations agricoles · Abidjan", profile.text)
        regional = self.post("/products/2/strategy", **{**fields, "scope": "region", "audience": "b2c"})
        self.assertIn("Afrique de l’Ouest", regional.text)
        self.assertEqual(self.post("/products/2/strategy/3/profile").status_code, 409)

    def test_directory_shares_addresses_without_granting_permission(self):
        self.make_opportunities()
        email = self.post("/contacts", prospect_id=1, channel="email", address="test@example.test",
                          source_note="Coordonnée transmise en entretien.")
        self.assertIn("test@example.test", email.text)
        self.assertIn("À documenter", email.text)
        self.assertIn("test@example.test", self.admin.get("/crm/1/outreach").text)
        duplicate = self.post("/contacts", prospect_id=2, channel="email", address="TEST@example.test",
                              source_note="Autre organisation.")
        self.assertEqual(duplicate.status_code, 400)
        phone = self.post("/contacts", prospect_id=1, channel="whatsapp", address="+221 70 000 00 00",
                          source_note="Fiche professionnelle.")
        self.assertIn("+221700000000", phone.text)
        settings = self.post("/contacts/channels", sender_email="m@example.test", whatsapp_phone="+221 71 000 00 00")
        self.assertIn("m@example.test", settings.text)
