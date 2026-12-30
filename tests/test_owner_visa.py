from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url

from marketing.app import create_app
from marketing import owner_visa
from marketing.storage import Storage


class OwnerVisaTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "test.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="test"),
                                                   base_url="http://localhost"))
        self.request = Request({"type": "http", "scheme": "http", "path": "/visa", "root_path": "",
                                "headers": [(b"host", b"localhost")]})

    def challenge(self, action, version=1):
        return self.client.post("/visa/challenge", data={
            "token": "test", "action": action, "opportunity": 1, "draft": 1, "version": version,
        })

    def test_locked_until_enrollment_and_no_replay_or_cross_version(self):
        self.assertEqual(self.challenge("gmail:send").status_code, 403)
        setup = self.challenge("register").json()
        with patch.object(owner_visa, "verify_registration_response", return_value=SimpleNamespace(
                credential_id=b"credential", credential_public_key=b"public-key", sign_count=0,
        )) as registration:
            response = self.client.post("/visa/register", data={
                "token": "test", "visa_ticket": setup["ticket"], "visa_assertion": '{"test":true}',
            })
            self.assertTrue(response.json()["activated"])
            self.assertTrue(registration.call_args.kwargs["require_user_verification"])
        self.assertEqual(self.challenge("register").status_code, 409)
        proposed = self.challenge("email:export").json()
        self.assertEqual(proposed["options"]["userVerification"], "required")
        visa = (proposed["ticket"], '{"test":true}')
        with self.assertRaises(HTTPException):
            owner_visa.require_visa(self.store, self.request, "email:export", 1, 1, 2, *visa)
        with self.assertRaises(HTTPException):
            owner_visa.require_visa(self.store, self.request, "email:approve", 1, 1, 1, *visa)
        with patch.object(owner_visa, "verify_authentication_response",
                          return_value=SimpleNamespace(credential_id=b"credential", new_sign_count=1)) as verify:
            owner_visa.require_visa(self.store, self.request, "email:export", 1, 1, 1, *visa)
            self.assertTrue(verify.call_args.kwargs["require_user_verification"])
            self.assertEqual(bytes_to_base64url(verify.call_args.kwargs["expected_challenge"]), proposed["options"]["challenge"])
            with self.assertRaises(HTTPException):
                owner_visa.require_visa(self.store, self.request, "email:export", 1, 1, 1, *visa)
            verify.assert_called_once()
