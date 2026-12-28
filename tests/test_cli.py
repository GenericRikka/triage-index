import contextlib
import io
import http.client
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from triage_index.cli import main
from triage_index.db import Index
from triage_index.http import ApiError, Client
from triage_index.model import Item

class CliTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "index.sqlite"
    def tearDown(self):
        self.temp.cleanup()
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--db", str(self.path), *args])
        return code, out.getvalue(), err.getvalue()
    def test_demo_workflow(self):
        self.assertEqual(self.cli("demo")[0],0)
        code, output, _ = self.cli("list","--json")
        self.assertEqual(code,0)
        data = json.loads(output)
        self.assertGreaterEqual(len(data),3)
        n = str(data[0]["id"])
        self.assertEqual(self.cli("assign",n,"GenericRikka")[0],0)
        self.assertEqual(self.cli("status",n,"needs-review")[0],0)
        self.assertEqual(self.cli("note",n,"Testing")[0],0)
        code, output, _ = self.cli("show",n,"--json")
        row=json.loads(output)
        self.assertEqual(row["internal_status"],"needs-review")
        self.assertEqual(row["internal_assignee"],"GenericRikka")
        self.assertIn("Testing",row["internal_notes"])
        self.assertEqual(self.cli("stats","--json")[0],0)
        self.assertEqual(self.cli("demo")[0],1)
        self.assertEqual(self.cli("sync","--platform","bugzilla")[0],1)
    def test_failed_scope_preserves_database_and_other_scope(self):
        with Index(self.path) as db:
            db.upsert([Item("bugzilla","freebsd","1","old","https://example.invalid/1","New")])
        def broken(*a):
            yield Item("bugzilla","freebsd","2","partial","https://example.invalid/2","New")
            raise ApiError("simulated failure")
        def github(*a):
            yield Item("github",a[1],"2","other","https://example.invalid/3","open")
        with patch("triage_index.cli.bugzilla_items", broken), patch("triage_index.cli.github_items", github), patch("triage_index.cli.differential_items", side_effect=ApiError("no test token")):
            code, _, err = self.cli("sync","--all","--repo","freebsd/freebsd-src","--limit","1")
        self.assertEqual(code, 1)
        self.assertIn("simulated failure",err)
        with Index(self.path) as db:
            self.assertEqual({(r["platform"],r["platform_id"]) for r in db.items()}, {("bugzilla","1"),("github","2")})
            self.assertGreaterEqual(len(db.stats()["last_sync"]),2)

    def test_github_title_shorthand_resolves_only_in_same_repository(self):
        scope = "freebsd/freebsd-src"
        with Index(self.path) as db:
            db.upsert([
                Item("github", scope, "1", "Fixes #42", "https://example.invalid/1", "open"),
                Item("github", scope, "2", "PR #42", "https://example.invalid/2", "open",
                     description="Fixes #42"),
                Item("github", scope, "3", "Bare #42", "https://example.invalid/3", "open"),
                Item("github", scope, "4", "Fixes #4", "https://example.invalid/4", "open"),
                Item("github", scope, "42", "Target", "https://example.invalid/42", "open"),
                Item("github", "freebsd/freebsd-ports", "42", "Other", "https://example.invalid/other", "open"),
                Item("bugzilla", "freebsd", "42", "PR #42", "https://example.invalid/bug", "open"),
            ])
            ids = {(r["platform"], r["scope"], r["platform_id"]): r["id"] for r in db.items()}
        root = Path(__file__).resolve().parents[1]
        def command(*args):
            result = subprocess.run([sys.executable, str(root / "triage-index"),
                                     "--db", str(self.path), *args],
                                    capture_output=True, text=True, check=True)
            return json.loads(result.stdout)
        command("correlate")
        refs = command("references", "--json")
        target = ids[("github", scope, "42")]
        self.assertEqual({(r["source_id"], r["target_id"]) for r in refs},
                         {(ids[("github", scope, "1")], target),
                          (ids[("github", scope, "2")], target)})
        self.assertEqual(len(refs), 2)
        self.assertEqual({r["evidence"] for r in refs}, {"Fixes #42"})
        relationships = command("relationships", "--json")
        links = {(r["source_id"], r["target_id"]) for r in relationships
                 if r["relationship_type"] == "cross-link"}
        self.assertEqual(links, {(ids[("github", scope, "1")], target),
                                 (ids[("github", scope, "2")], target)})

    def test_missing_database_does_not_create(self):
        self.assertEqual(self.cli("status","1","done")[0],1)
        self.assertFalse(self.path.exists())
    def test_table_output_sanitizes_terminal_sequences(self):
        with Index(self.path) as db:
            db.upsert([Item("github","freebsd/freebsd-src","3","Bad\x1b[31m title\nline","https://example.invalid/3","open")])
        code, out, _ = self.cli("list")
        self.assertEqual(code,0)
        self.assertNotIn("\x1b",out)
        self.assertIn("title",out)
    def test_invalid_args(self):
        with self.assertRaises(SystemExit) as exc:
            with contextlib.redirect_stderr(io.StringIO()):
                main(["--db",str(self.path),"sync","--limit","0"])
        self.assertEqual(exc.exception.code,2)

class TransportTest(unittest.TestCase):
    def test_refuses_http(self):
        with self.assertRaises(ApiError):
            Client().get("http://example.invalid/")
    def test_rejects_non_json(self):
        class FakeResponse:
            headers = {}
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return b"<html>Access challenge</html>"
        client=Client()
        with patch.object(client.opener, "open", return_value=FakeResponse()):
            with self.assertRaisesRegex(ApiError,"non-JSON"):
                client.get("https://example.invalid/")

    def test_truncated_response(self):
        client=Client()
        with patch.object(client.opener, "open", side_effect=http.client.IncompleteRead(b"partial")):
            with self.assertRaises(ApiError):
                client.get("https://example.invalid/")
