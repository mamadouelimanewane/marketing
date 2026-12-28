from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.scanner import scan


class ScannerTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Jonctions Windows")
    def test_rejects_windows_junction_to_a_directory_outside_the_selection(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "selected"
            private = parent / "other"
            root.mkdir()
            private.mkdir()
            (private / "readme.md").write_text("Ce document appartient à un autre dossier.")
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(root / "docs"), str(private)],
                           check=True, capture_output=True)
            _, findings = scan(str(root), "docs/readme.md")
            self.assertIsNone(findings[0].digest)
            self.assertIn("jonction", findings[0].status)

    def test_scans_selected_files_and_excludes_sensitive_paths_and_content(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "docs").mkdir()
            (root / "routes").mkdir()
            (root / "README.md").write_text("# Présentation du projet\n", encoding="utf-8")
            (root / "routes" / "catalogue.py").write_text('@router.get("/catalogue")\n', encoding="utf-8")
            (root / "package.json").write_text('{\n "version": "1.2.3"\n}', encoding="utf-8")
            (root / "docs" / "guide.md").write_text("api_key = 'sample-value'\n", encoding="utf-8")
            (root / "docs" / "private.md").write_text("document interne", encoding="utf-8")
            (root / "docs" / "ignored.md").write_text("Document non sélectionné", encoding="utf-8")
            (root / ".env").write_text("PASSWORD=example", encoding="utf-8")
            os.link(root / "README.md", root / "docs" / "hardlink.md")
            _, found = scan(directory, "\n".join((
                "README.md", ".env", "../README.md", "docs/private.md", "docs/guide.md",
                "routes/catalogue.py", "package.json", "docs/hardlink.md",
            )))
            self.assertIsNone(found[0].digest)
            self.assertTrue(all(item.digest is None for item in found[1:5]))
            self.assertEqual(found[5].excerpts[0].text, "Route déclarée /catalogue")
            self.assertEqual(found[6].excerpts[0].line, 2)
            self.assertIsNone(found[7].digest)
            self.assertNotIn("sample-value", repr(found))
            self.assertNotIn("ignored", repr(found))


class PortfolioTests(unittest.TestCase):
    def test_scan_review_revision_and_ownership_checks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "portfolio.db"
            readme = root / "README.md"
            content = "La fiche de test permet de conserver des preuves.\n"
            readme.write_text(content, encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "sample.md").write_text("password = TEST_VALUE_SHOULD_NOT_PERSIST")

            with TestClient(create_app(db_path), base_url="http://localhost") as client:
                dashboard = client.get("/")
                self.assertIn("Appeldoffres", dashboard.text)
                token = re.search(r'name="token" value="([^"]+)"', dashboard.text).group(1)
                self.assertEqual(client.get("/", headers={"Host": "external.invalid"}).status_code, 400)
                self.assertEqual(client.post("/products", data={"name": "Test", "token": "x"}).status_code, 403)
                self.assertEqual(client.post("/products", data={"name": "Second", "token": token}).url.path,
                                 "/products/2")
                scan_data = {"root": directory, "files": "README.md\ndocs/sample.md", "token": token}
                result = client.post("/products/1/scan", data=scan_data)
                self.assertIn(content.strip(), result.text)
                self.assertIn("Secret potentiel", result.text)
                self.assertNotIn("TEST_VALUE_SHOULD_NOT_PERSIST", result.text)
                self.assertEqual(readme.read_text(encoding="utf-8"), content)
                self.assertEqual(client.post("/products/1/scan", data={
                    **scan_data, "files": ".env",
                }).status_code, 400)
                approval = {"claim": "Conserver des preuves", "action": "approve", "token": token}
                self.assertEqual(client.post("/products/2/evidence/1", data=approval).status_code, 409)
                approved = client.post("/products/1/evidence/1", data=approval)
                self.assertIn("Validée · Conserver des preuves", approved.text)
                self.assertIn("1 validée(s)", client.get("/").text)
                readme.write_text("Documentation révisée pour le test.\n", encoding="utf-8")
                self.assertIn("Modifié", client.post("/products/1/scan", data=scan_data).text)
                self.assertNotIn("1 validée(s)", client.get("/").text)
                self.assertIn("Validée · Conserver des preuves", client.get("/products/1?revision=1").text)
                self.assertEqual(client.post("/products/1/evidence/1", data=approval).status_code, 409)
                client.post("/products/1/evidence/2", data=approval)
                client.post("/products/1/evidence/2", data={"action": "withdraw", "token": token})
                self.assertNotIn("1 validée(s)", client.get("/").text)

                profile = {"token": token, "name": "Pilote", "stage": "Bêta", "markets": "Sénégal"}
                rejected = client.post("/products/1/profile", data={
                    **profile, "demo_url": "javascript:alert(1)",
                })
                self.assertEqual(rejected.status_code, 400)
                self.assertIn("Pilote", client.post("/products/1/profile", data=profile).text)

            with TestClient(create_app(db_path), base_url="http://localhost") as reopened:
                self.assertNotIn("Appeldoffres", reopened.get("/").text)
                self.assertIn("Pilote", reopened.get("/").text)
            with closing(sqlite3.connect(db_path)) as db:
                actions = db.execute("SELECT action FROM audit").fetchall()
                self.assertIn(("Validation retirée",), actions)
            self.assertNotIn(b"TEST_VALUE_SHOULD_NOT_PERSIST", db_path.read_bytes())
