from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing import gmail_transport as gmail
from marketing import owner_visa
from marketing.secure_local import transform
from marketing.storage import Storage
from marketing.worker import tick


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.verify_visa = owner_visa.require_visa
        self.enterContext(patch.object(owner_visa, "require_visa"))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(self.root / "test.db")
        self.client = self.enterContext(TestClient(create_app(self.store.path), base_url="http://127.0.0.1"))
        self.token = re.search(r'name="token" value="([^"]+)"', self.client.get("/").text).group(1)
        self.sender = "sender@example.test"
        self.post("/contacts/channels", sender_email=self.sender, whatsapp_phone="+221700000000")

    def post(self, path, **values):
        return self.client.post(path, data={"token": self.token, **values})

    def prepare(self):
        sample = {"lignes": [{"attributaire": "Organisation de test", "url": "https://arcop.sn/test", "annee": 2023}]}
        preview = self.client.post("/prospects/import", data={"source_id": 1, "token": self.token},
                                   files={"file": ("attributions.json", json.dumps(sample), "application/json")})
        self.post(preview.url.path, action="confirm")
        self.post("/crm", prospect_id=1, profile_id=1, kind="followup", title="Relancer", due=date.today().isoformat())
        self.post("/crm/1/outreach/permissions", email="contact@example.test", kind="consent",
                  basis="Justificatif de test", recorded_on=date.today().isoformat())
        prepared = self.post("/crm/1/outreach/drafts", kind="intro", contact_id=1, observation_id=1)
        self.assertEqual(prepared.url.path, "/crm/1/outreach/1")
        with self.store.connect() as db:
            db.execute("INSERT INTO gmail_connection(id, email, refresh_secret) VALUES (1, ?, ?)",
                       (self.sender, b"fake-encrypted"))
        return prepared.url.path

    def dispatch(self, attest=True):
        return self.post("/integrations/gmail/send", opportunity_id=1, draft_id=1, version_id=1,
                         sender=self.sender, attest=attest)

    def test_gmail_sends_only_after_exact_approval_and_confirmation(self):
        draft = self.prepare()
        with patch.object(gmail, "access_token", return_value="fake-token"), \
                patch.object(gmail, "send_message", return_value="provider-test-id") as provider:
            self.assertEqual(self.dispatch(attest=False).status_code, 400)
            self.assertEqual(self.dispatch().status_code, 409)
            provider.assert_not_called()
            self.post(draft + "/review", version_id=1, action="approve", attest=True)
            result = self.dispatch()
            self.assertIn("Envoi Gmail consigné", result.text)
            self.assertIn("provider-test-id", result.text)
            _, sender, recipient, subject, body = provider.call_args.args
            self.assertEqual((sender, recipient), (self.sender, "contact@example.test"))
            self.assertIn("Appeldoffres", subject)
            self.assertIn("Source : https://arcop.sn/test", body)
            self.assertEqual(self.dispatch().status_code, 409)
            with ThreadPoolExecutor(max_workers=2) as workers:
                list(workers.map(tick, (self.store, self.store)))
            self.assertIn("Suite à notre message", self.client.get("/campaigns").text)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM worker_followups").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_drafts WHERE kind = 'followup'").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_sends").fetchone()[0], 1)
            provider.assert_called_once()

    def test_ambiguous_gmail_response_blocks_retry(self):
        draft = self.prepare()
        self.post(draft + "/review", version_id=1, action="approve", attest=True)
        with patch.object(gmail, "access_token", return_value="fake-token"), patch.object(
            gmail, "send_message", side_effect=gmail.ProviderProblem("Timeout", uncertain=True),
        ) as provider:
            self.assertEqual(self.dispatch().status_code, 409)
            self.assertEqual(self.dispatch().status_code, 409)
            self.assertEqual(self.post(draft + "/review", version_id=1, action="export").status_code, 409)
            provider.assert_called_once()

    def test_gmail_legacy_approval_cannot_send_without_owner_visa(self):
        draft = self.prepare()
        self.post(draft + "/review", version_id=1, action="approve", attest=True)
        with patch.object(owner_visa, "require_visa", side_effect=self.verify_visa), \
                patch.object(gmail, "access_token") as refresh, patch.object(gmail, "send_message") as provider:
            self.assertEqual(self.dispatch().status_code, 403)
            refresh.assert_not_called()
            provider.assert_not_called()

    def test_verifies_gmail_connection_without_sending(self):
        self.prepare()
        with patch.object(gmail, "access_token", return_value="preview-token"), patch.object(
            gmail, "provider_json", return_value={"email": self.sender, "email_verified": True},
        ) as provider, patch.object(gmail, "send_message") as send:
            result = self.post("/integrations/gmail/verify")
            self.assertIn("Accès Gmail renouvelé", result.text)
            provider.assert_called_once_with(gmail.PROFILE_URL, "preview-token")
            send.assert_not_called()

    def test_oauth_requires_matching_sender_and_stores_protected_refresh_token(self):
        (self.root / "google-client.json").write_text(
            '{"installed":{"client_id":"desktop-test.apps.googleusercontent.com","client_secret":"test"}}',
            encoding="utf-8",
        )
        integrations_policy = self.client.get("/integrations").headers["content-security-policy"]
        self.assertIn("form-action 'self' https://accounts.google.com;", integrations_policy)
        home_policy = self.client.get("/").headers["content-security-policy"]
        self.assertIn("form-action 'self';", home_policy)
        config = self.client.post("/integrations/gmail/connect", data={"token": self.token}, follow_redirects=False)
        query = parse_qs(urlsplit(config.headers["location"]).query)
        self.assertIn(gmail.SEND_SCOPE, query["scope"][0])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(self.client.get("/integrations/gmail/callback?state=unknown&code=test").status_code, 400)
        with patch.object(gmail, "transform", return_value=b"protected") as protected, patch.object(
            gmail, "provider_json", side_effect=[
                {"scope": gmail.SEND_SCOPE, "refresh_token": "fake-refresh", "access_token": "fake-access"},
                {"email": self.sender, "email_verified": True},
            ],
        ):
            response = self.client.get("/integrations/gmail/callback", params={"state": query["state"][0], "code": "test"})
            self.assertIn(f"Autorisé pour {self.sender}", response.text)
            protected.assert_called_once_with(b"fake-refresh", encrypt=True)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT refresh_secret FROM gmail_connection").fetchone()[0], b"protected")

    @unittest.skipUnless(os.name == "nt", "Windows uniquement")
    def test_windows_protects_refresh_credentials(self):
        sample = b"credential-fixture"
        encrypted = transform(sample, encrypt=True)
        self.assertNotIn(sample, encrypted)
        self.assertEqual(transform(encrypted, encrypt=False), sample)

    def test_whatsapp_verifies_declared_number_without_sending(self):
        details = {"business_id": "123456", "phone_id": "987654", "graph_version": "v27.0", "action": "verify"}
        with patch.dict(os.environ, {"MARKETING_WHATSAPP_TOKEN": "test-token"}), patch.object(
            gmail, "provider_json", return_value={"data": [{"id": "987654", "display_phone_number": "+221 70 000 00 00"}]},
        ) as provider:
            result = self.post("/integrations/whatsapp", **details)
            self.assertIn("vérifié auprès de Meta", result.text)
            url, token = provider.call_args.args
            self.assertIn("/123456/phone_numbers", url)
            self.assertEqual(token, "test-token")
