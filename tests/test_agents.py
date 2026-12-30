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
from marketing.launch_catalogue import GRAVITY_PORTFOLIO, LAUNCHES
from marketing.prospect_storage import ProspectStorage
from marketing.source_catalogue import GRAVITY_SOURCES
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

    def test_portfolio_profiles_market_scope_and_batched_drafts(self):
        health = self.store.add_product("Sunu Clinique")
        retail = self.store.add_product("Atelier Mode")
        profiles = ProspectStorage(self.store)
        health_profile = profiles.save_profile({
            "product_id": health, "country": "CI", "name": "Cliniques privées", "priority": "Exploratoire",
            "organizations": "Cliniques à Abidjan", "user_role": "Accueil", "decision_role": "Direction des soins",
            "signal": "Ouverture d’un site", "question": "Comment gérez-vous les rendez-vous ?", "sources": [],
        })
        retail_profile = profiles.save_profile({
            "product_id": retail, "country": "SN", "name": "Boutiques", "priority": "Exploratoire",
            "organizations": "Boutiques de vêtements à Dakar", "user_role": "Vendeur", "decision_role": "Gérance",
            "signal": "Ouverture d’une boutique", "question": "Comment suivez-vous les commandes ?", "sources": [],
        })
        catalogue = io.StringIO()
        writer = csv.DictWriter(catalogue, fieldnames=sorted(HEADERS), delimiter=";")
        writer.writeheader()
        writer.writerows([
            {"nom": "Clinique Démo", "pays": "Côte d’Ivoire", "categorie_secteur": "Santé"},
            {"nom": "Cabinet Démo", "pays": "Côte d’Ivoire", "categorie_secteur": "Santé"},
            {"nom": "Création Démo", "pays": "Sénégal", "categorie_secteur": "Textile"},
        ])
        self.client.post("/entreprises/import", data={"token": self.token},
                         files={"file": ("portefeuille.csv", catalogue.getvalue().encode(), "text/csv")})
        self.assertEqual(self.post("/agents/missions", product_id=health, profile_id=retail_profile,
                                   country="CI", sector="Santé").status_code, 400)
        self.assertIn("Direction des soins", self.client.get(f"/agents?product={health}&country=CI").text)
        health_mission = self.post("/agents/missions", product_id=health, profile_id=health_profile,
                                   country="CI", sector="Santé")
        retail_mission = self.post("/agents/missions", product_id=retail, profile_id=retail_profile,
                                    country="SN", sector="Textile")
        self.assertIn("Ouverture d’un site", health_mission.text)
        self.assertNotIn("Création Démo", health_mission.text)
        self.assertNotIn("Clinique Démo", retail_mission.text)
        with self.store.connect() as db:
            selected = [row["id"] for row in db.execute(
                "SELECT id FROM agent_results WHERE mission_id = 1 ORDER BY id").fetchall()]
            retail_result = db.execute("SELECT id FROM agent_results WHERE mission_id = 2").fetchone()["id"]
        decision = health_mission.url.path + f"/results/{selected[0]}/decision"
        self.post(decision, action="dismiss")
        self.assertEqual(self.post(health_mission.url.path + "/batch", result_ids=selected).status_code, 400)
        self.post(decision, action="restore")
        self.assertEqual(self.post(health_mission.url.path + "/batch", result_ids=[selected[0], retail_result]).status_code, 404)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_drafts").fetchone()[0], 0)
        for _ in range(2):
            batch = self.post(health_mission.url.path + "/batch", result_ids=selected)
            self.assertEqual(batch.status_code, 200)
            self.assertIn("Brouillons de cette mission", batch.text)
        retail_batch = self.post(retail_mission.url.path + "/batch", result_ids=[retail_result])
        self.assertEqual(retail_batch.status_code, 200)
        with self.store.connect() as db:
            scoped = db.execute("""
                SELECT o.product_id, o.profile_id, v.body FROM outreach_versions v
                JOIN outreach_drafts d ON d.id = v.draft_id JOIN opportunities o ON o.id = d.opportunity_id
                ORDER BY o.id
            """).fetchall()
            self.assertEqual([(r["product_id"], r["profile_id"]) for r in scoped],
                             [(health, health_profile)] * 2 + [(retail, retail_profile)])
            self.assertIn("Comment gérez-vous les rendez-vous ?", scoped[0]["body"])
            self.assertIn("Comment suivez-vous les commandes ?", scoped[2]["body"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_contacts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_sends").fetchone()[0], 0)
        self.assertNotIn("Clinique Démo", self.client.get(f"/agents?product={health}&country=SN").text)

    def test_market_source_works_without_openai_for_a_non_tender_product(self):
        product = self.store.add_product("Cabinet 360")
        item = {"type": "Attribution publiée", "entreprise": "Conseil Démo", "secteur": "Comptabilité",
                "date": "2025-04-17", "reference": "REF-FICTIVE", "source": "Registre public de test",
                "objet": "Audit comptable", "url": "https://registres.example.test/audit"}
        with patch.dict(os.environ, {"TORODO_OPENAI_API_KEY": ""}):
            mission = self.post("/agents/missions", product_id=product, country="SN",
                                sector="comptabilité", mode="market")
            self.assertIn("La recherche est planifiée", mission.text)
            with patch("marketing.agent_market.read_page", return_value=([item, {
                **item, "entreprise": "Sans preuve", "url": "",
            }], None)):
                results = self.post(mission.url.path + "/run")
        self.assertEqual(results.status_code, 200)
        self.assertIn("Conseil Démo", results.text)
        self.assertIn("2 attributions examinées", results.text)
        self.assertNotIn("Sans preuve", results.text)
        draft = self.post(results.url.path + "/results/1", action="draft")
        self.assertIn("Validation en attente", draft.text)
        self.assertIn("Cabinet 360", draft.text)
        with self.store.connect() as db:
            proof = db.execute("SELECT signal, publication_year, reference, upstream FROM prospect_observations").fetchone()
            self.assertEqual([proof["signal"], proof["publication_year"], proof["reference"], proof["upstream"]],
                             ["attribution", "2025", "REF-FICTIVE", "Registre public de test"])

    def test_gravity_portfolio_registers_sources_products_and_profiles_idempotently(self):
        manual_id = self.store.add_product("LexPremium")
        with self.store.connect() as db:
            db.execute("UPDATE products SET value = 'Présentation relue.' WHERE id = ?", (manual_id,))
            for source in GRAVITY_SOURCES:
                db.execute("DELETE FROM prospect_sources WHERE slug = ?", (source[0],))
        self.assertEqual(self.client.post("/launches/gravity", data={"token": "invalide"}).status_code, 403)
        for _ in range(2):
            installed = self.post("/launches/gravity")
            self.assertEqual(installed.status_code, 200)
            count = len(GRAVITY_PORTFOLIO)
            self.assertIn(f"{count}/{count} fiches configurées", installed.text)
        products = {row["name"]: row for row in self.store.catalogue()}
        self.assertEqual(len(products), 1 + len(GRAVITY_PORTFOLIO))
        self.assertEqual(products["LexPremium"]["value"], "Présentation relue.")
        self.assertEqual(products["InfraSénégal"]["stage"], "Prototype")
        for key in GRAVITY_PORTFOLIO:
            preset = LAUNCHES[key]
            current, = ProspectStorage(self.store).profiles(products[preset.name]["id"], "SN")
            self.assertEqual(current["name"], preset.profile)
            self.assertEqual(tuple(current["sources"]), preset.sources)
        app = self.client.get(f'/agents?product={products["Dentiste Lite"]["id"]}&country=SN')
        self.assertIn("Cabinets dentaires et centres d’odontologie", app.text)
        self.assertIn("Ordre des chirurgiens-dentistes", app.text)
        self.assertNotIn("Consignation maritime et logistique portuaire", app.text)
        with self.store.connect() as db:
            for table in ("prospects", "outreach_drafts", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
