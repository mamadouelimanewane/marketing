from datetime import date, timedelta
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing import owner_visa


class OutreachTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(owner_visa, "require_visa"))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.client = self.enterContext(TestClient(create_app(self.root / "test.db"), base_url="http://localhost"))
        self.token = re.search(r'name="token" value="([^"]+)"', self.client.get("/").text).group(1)
        self.today = date.today().isoformat()
        (self.root / "README.md").write_text("La fiche permet de vérifier les pièces nécessaires à un dossier.", encoding="utf-8")
        self.post("/products/1/scan", root=str(self.root), files="README.md")
        self.post("/products/1/evidence/1", claim="Vérifier la liste des pièces nécessaires", action="approve")
        file = {"lignes": [
            {"attributaire": "Société Démo", "url": "https://arcop.sn/resultat-a", "annee": 2023,
             "objet": "Travaux de démonstration", "reference": "A"},
            {"attributaire": "Autre organisation", "url": "https://arcop.sn/resultat-b", "annee": 2024,
             "objet": "Autre marché", "reference": "B"},
        ]}
        staged = self.client.post("/prospects/import", data={"source_id": 1, "token": self.token},
                                  files={"file": ("attributions.json", json.dumps(file), "application/json")})
        self.post(staged.url.path, action="confirm")
        self.post("/crm", prospect_id=1, profile_id=1, kind="research", title="Vérifier le besoin", due=self.today)
        self.workspace = "/crm/1/outreach"

    def post(self, path, **data):
        return self.client.post(path, data={"token": self.token, **data})

    def permission(self, workspace=None, **updates):
        values = {"email": "contact@example.test", "kind": "consent", "recorded_on": self.today,
                  "basis": "Accord donné pour ce produit lors de l’entretien.", **updates}
        return self.post((workspace or self.workspace) + "/permissions", **values)

    def generate(self, **updates):
        values = {"kind": "intro", "observation_id": 1, "capability_id": 1, "contact_id": 1, **updates}
        return self.post(self.workspace + "/drafts", **values)

    def review(self, path, action, version_id=1, attest=False):
        return self.post(path + "/review", action=action, version_id=version_id, attest=attest)

    def test_review_binds_content_and_recipient_followup_requires_manual_send(self):
        self.permission()
        self.assertEqual(self.generate(kind="followup").status_code, 400)
        result = self.generate()
        draft = result.url.path
        self.assertEqual(self.generate().url.path, draft)
        self.assertIn("Appeldoffres", result.text)
        self.assertIn("Société Démo", result.text)
        self.assertIn("publication de 2023", result.text)
        self.assertIn("https://arcop.sn/resultat-a", result.text)
        self.assertIn("Vérifier la liste des pièces nécessaires", result.text)
        self.assertEqual(self.review(draft, "export").status_code, 409)
        self.assertEqual(self.review(draft, "approve").status_code, 400)
        self.assertEqual(self.review(draft, "approve", attest=True).status_code, 200)
        self.assertEqual(self.review(draft, "sent", attest=True).status_code, 409)
        self.permission(email="direction@example.test")
        edit = self.post(draft + "/edit", version_id=1, subject="Échange sur Appeldoffres",
                         body="Texte relu pour la direction.", contact_id=2, observation_id=1, capability_id=1)
        self.assertIn("Version 2", edit.text)
        self.assertEqual(self.review(draft, "export").status_code, 409)
        self.assertEqual(self.review(draft, "export", version_id=2).status_code, 409)
        self.assertEqual(self.review(draft, "approve", version_id=2, attest=True).status_code, 200)
        result = self.review(draft, "export", version_id=2)
        self.assertIn("attachment", result.headers["content-disposition"])
        self.assertIn("À : direction@example.test", result.text)
        self.assertIn("Objet : Échange sur Appeldoffres", result.text)
        self.assertIn("Texte relu pour la direction.", result.text)
        self.assertNotIn("contact@example.test", result.text)
        self.assertIn("Envoi manuel consigné", self.review(draft, "sent", version_id=2, attest=True).text)
        self.review(draft, "sent", version_id=2, attest=True)
        self.assertIn("Contacté", self.client.get("/crm/1").text)
        self.assertEqual(self.client.get("/crm/1").text.count("Courriel manuel consigné"), 1)
        self.assertEqual(self.generate(kind="followup", contact_id=1).status_code, 400)
        followup = self.generate(kind="followup", contact_id=2, capability_id=0)
        self.assertIn("Je fais suite à mon courriel du", followup.text)
        self.assertIn("Suite à notre message sur Appeldoffres", followup.text)
        message = re.search(r'<pre class="draft-body">([\s\S]*?)</pre>', followup.text).group(1)
        self.assertNotIn("Vérifier la liste des pièces nécessaires", message)
        self.assertEqual(self.review(followup.url.path, "export", version_id=3).status_code, 409)
        self.assertIn("Envoi consigné", self.client.get("/campaigns?product=1").text)

    def test_scope_opposition_and_authorization_changes_prevent_export(self):
        self.assertEqual(self.generate(observation_id=2, contact_id=0).status_code, 400)
        unaddressed = self.generate(contact_id=0, capability_id=0)
        self.assertIn("Sélectionnez un destinataire enregistré", unaddressed.text)
        draft = unaddressed.url.path
        self.permission(expires_on=(date.today() - timedelta(days=1)).isoformat(),
                        recorded_on=(date.today() - timedelta(days=4)).isoformat())
        self.post(draft + "/edit", version_id=1, subject="Question", body="Un échange ?",
                  contact_id=1, observation_id=1)
        self.assertIn("a expiré", self.review(draft, "approve", version_id=2, attest=True).text)
        self.permission()
        self.review(draft, "approve", version_id=2, attest=True)
        self.assertEqual(self.review(draft, "export", version_id=2).status_code, 200)
        self.permission(basis="Nouvelle demande de démonstration, preuve mise à jour.")
        self.assertEqual(self.review(draft, "export", version_id=2).status_code, 409)
        self.review(draft, "approve", version_id=2, attest=True)

        profiles = self.post("/launches/cabinet")
        profile_id = int(re.search(r'id="profil-(\d+)"', profiles.text).group(1))
        self.post("/crm", prospect_id=1, profile_id=profile_id, kind="research", title="Revoir le besoin", due=self.today)
        other_workspace = "/crm/2/outreach"
        invalid = self.post(other_workspace + "/drafts", kind="intro", contact_id=1, observation_id=1, capability_id=1)
        self.assertIn("de ce produit", invalid.text)
        other = self.post(other_workspace + "/drafts", kind="intro", contact_id=1, observation_id=1)
        self.assertIn("Documentez l’autorisation de contact pour ce produit", other.text)
        self.assertIn("Cabinet 360", other.text)
        self.permission(workspace=other_workspace)
        self.review(other.url.path, "approve", version_id=3, attest=True)
        self.post(self.workspace + "/oppositions", email="contact@example.test",
                  reason="Demande d’arrêt reçue par courriel.")
        self.assertIn("en opposition", self.review(draft, "export", version_id=2).text)
        self.assertIn("en opposition", self.review(other.url.path, "export", version_id=3).text)
        self.assertEqual(self.permission(workspace=other_workspace).status_code, 400)
        self.post(self.workspace + "/oppositions", email="nouveau@example.test", reason="Opposition antérieure.")
        self.assertEqual(self.permission(email="nouveau@example.test").status_code, 400)

    def test_draft_permissions_return_to_review_and_queue_filters_by_state(self):
        draft = self.generate(contact_id=0).url.path
        pending = "/campaigns?product=1&state=pending"
        reviewed = "/campaigns?product=1&state=reviewed"
        self.assertIn(f'href="{draft}"', self.client.get(pending).text)
        self.assertNotIn(f'href="{draft}"', self.client.get(reviewed).text)
        self.assertEqual(self.client.get("/campaigns?state=unknown").status_code, 400)
        self.assertEqual(self.permission(draft_id=9999).status_code, 404)
        invalid = self.permission(draft_id=1, recorded_on="1900")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("Indiquez une date valide.", invalid.text)

        saved = self.permission(draft_id=1)
        self.assertEqual(saved.url.path, draft)
        self.assertIn("Autorisation enregistrée pour Appeldoffres", saved.text)
        self.assertIn("Choisir le destinataire", saved.text)
        self.assertNotIn('action="/integrations/gmail/send"', saved.text)
        self.assertEqual(self.review(draft, "approve", attest=True).status_code, 409)
        self.post(draft + "/edit", version_id=1, subject="Introduction", body="Un échange ?",
                  contact_id=1, observation_id=1)
        self.assertEqual(self.review(draft, "approve", version_id=2).status_code, 400)
        self.assertEqual(self.review(draft, "approve", version_id=2, attest=True).status_code, 200)
        self.assertNotIn(f'href="{draft}"', self.client.get(pending).text)
        self.assertIn(f'href="{draft}"', self.client.get(reviewed).text)

    def test_pilotage_counts_recorded_events_once_and_filters_by_product(self):
        self.permission()
        draft = self.generate().url.path
        daily = self.client.get("/pilotage?group=channel")
        self.assertEqual(daily.status_code, 200)
        self.assertIn(f'href="{draft}"', daily.text)
        self.assertIn('href="/crm/1#actions"', daily.text)
        self.assertIn("Aucun courriel consigné</th><td>1</td><td>0</td><td>0</td>", daily.text)

        self.review(draft, "approve", attest=True)
        self.assertNotIn(f'href="{draft}"', self.client.get("/pilotage").text)
        self.review(draft, "export")
        self.review(draft, "sent", attest=True)
        self.post("/crm/1/notes", text="Relire les éléments envoyés.")
        self.assertIn("Courriel envoyé manuellement</th><td>1</td><td>1</td><td>0</td>",
                      self.client.get("/pilotage?group=channel").text)
        for comment in ("Le prospect demande une démo.", "Le prospect confirme le rendez-vous."):
            result = self.post("/crm/1/notes", text=comment, reply=True)
            self.assertIn("Réponse du prospect consignée", result.text)
        channel = self.client.get("/pilotage?group=channel").text
        self.assertIn("Courriel envoyé manuellement</th><td>1</td><td>1</td><td>1</td>", channel)
        self.assertIn("Sénégal</th><td>1</td><td>1</td><td>1</td>", self.client.get("/pilotage?group=country").text)
        source = self.client.get("/pilotage?group=source").text
        self.assertNotIn("Source non attribuée</th>", source)
        self.assertIn("</th><td>1</td><td>1</td><td>1</td>", source)

        self.post("/crm/1/stage", stage="lost", revision=1, reason="Budget reporté")
        self.assertIn("Budget reporté", self.client.get("/pilotage?product=1").text)
        other = self.client.get("/pilotage?product=2").text
        self.assertNotIn("Budget reporté", other)
        self.assertNotIn("Société Démo", other)
        self.assertEqual(self.client.get("/pilotage?group=invalid").status_code, 400)

    def test_revoked_product_evidence_and_validation_block_release(self):
        self.permission()
        draft = self.generate().url.path
        self.review(draft, "approve", attest=True)
        self.review(draft, "revoke")
        self.assertEqual(self.review(draft, "export").status_code, 409)
        self.review(draft, "approve", attest=True)
        self.post("/products/1/evidence/1", action="withdraw")
        self.post("/products/1/evidence/1", action="approve", claim="Une capacité différente")
        self.assertIn("La capacité citée a changé", self.review(draft, "export").text)
        self.assertEqual(self.review(draft, "sent", attest=True).status_code, 409)

    def test_whatsapp_requires_permission_current_version_and_manual_handoff(self):
        path = "/crm/1/whatsapp"
        self.post("/contacts/channels", sender_email="gmail@example.test")
        self.post("/integrations/whatsapp/number", number="+221700000010")
        self.assertIn("gmail@example.test", self.client.get("/contacts").text)
        for prospect, number in ((1, "+221700000020"), (2, "+221700000030")):
            self.post("/contacts", prospect_id=prospect, channel="whatsapp", address=number, source_note="Fiche de test.")
        fields = {"contact_id": 1, "observation_id": 1, "capability_id": 1}
        self.assertEqual(self.post(path + "/drafts", kind="intro", **{**fields, "contact_id": 2}).status_code, 400)
        self.assertEqual(self.post(path + "/drafts", kind="followup", **fields).status_code, 400)
        generated = self.post(path + "/drafts", kind="intro", **fields)
        draft = generated.url.path
        self.assertEqual(self.post(path + "/drafts", kind="intro", **fields).url.path, draft)
        self.assertIn("Société Démo", generated.text)
        self.assertIn("Appeldoffres", generated.text)
        self.assertIn("publication de 2023", generated.text)
        self.assertIn("https://arcop.sn/resultat-a", generated.text)

        def review(action, version=1, attest=True):
            return self.post(draft + "/review", action=action, version_id=version, attest=attest)

        self.assertEqual(review("approve").status_code, 409)
        self.assertEqual(review("sent").status_code, 409)
        permission = {"contact_id": 1, "recorded_on": self.today, "basis": "Accord WhatsApp donné à propos d’Appeldoffres."}
        self.assertEqual(self.post(path + "/permissions", **permission).status_code, 400)
        self.assertEqual(self.post(path + "/permissions", **permission, attest=True).status_code, 200)
        self.assertEqual(review("open").status_code, 409)
        self.assertEqual(review("approve", attest=False).status_code, 409)
        self.assertEqual(review("approve").status_code, 200)
        self.assertEqual(self.post(draft + "/edit", version_id=1, body="Bonjour, échange Appeldoffres à Dakar ?", **fields).status_code, 200)
        self.assertEqual(review("open").status_code, 409)
        self.assertEqual(review("open", version=2).status_code, 409)
        self.assertEqual(review("approve", version=2).status_code, 200)
        self.post(path + "/permissions", **permission, attest=True)
        self.assertEqual(review("open", version=2).status_code, 409)
        self.assertEqual(review("approve", version=2).status_code, 200)
        self.assertEqual(review("open", version=2, attest=False).status_code, 409)
        handoff = review("open", version=2)
        self.assertIn('href="https://wa.me/221700000020?text=Bonjour%2C+', handoff.text)
        self.assertNotIn("Envoi manuel consigné", handoff.text)
        self.assertEqual(review("open", version=2).status_code, 409)
        self.assertIn("Envoi manuel consigné", review("sent", version=2).text)
        self.assertEqual(review("sent", version=2).status_code, 409)
        self.assertIn("Contacté", self.client.get("/crm/1").text)

        followup = self.post(path + "/drafts", kind="followup", **fields).url.path
        self.assertEqual(self.post(followup + "/review", action="approve", version_id=3, attest=True).status_code, 200)
        self.post(path + "/oppositions", contact_id=1, reason="Le destinataire a demandé l’arrêt.")
        blocked = self.post(followup + "/review", action="open", version_id=3, attest=True)
        self.assertEqual(blocked.status_code, 409)
        self.assertNotIn('href="https://wa.me/', blocked.text)
