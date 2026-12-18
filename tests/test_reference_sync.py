import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from triage_index.cli import main
from triage_index.correlate import correlate
from triage_index.db import Index
from triage_index.http import ApiError
from triage_index.reference_sync import plan_targets, fetch_targets
from triage_index.sources import lookup_items
from test_index import FakeClient, bz, diff, gh, item

class LookupTest(unittest.TestCase):
    def test_bugzilla_batch_exact_public_only(self):
        client = FakeClient([({"bugs": [bz(10), bz(11, ["private"])], "faults": []}, {})])
        results = lookup_items(client, "bugzilla", "freebsd", ["10", "11", "12"], None)
        self.assertEqual(list(results), ["10"])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][1]["id"], "10,11,12")
        self.assertNotIn("last_change_time", client.calls[0][1])

    def test_lookup_rejects_unexpected_id(self):
        client = FakeClient([({"bugs": [bz(20)]}, {})])
        with self.assertRaises(ApiError):
            lookup_items(client, "bugzilla", "freebsd", ["10"], None)

    def test_differential_exact_ids_and_policy(self):
        client = FakeClient([({"result": {"data": [diff(12), diff(13, False)],
                                          "cursor": {"after": None}}, "error_code": None}, {})])
        results = lookup_items(client, "differential", "freebsd", ["12", "13"], "token")
        self.assertEqual(list(results), ["12"])
        params = client.calls[0][1]
        self.assertEqual(params["constraints[ids][0]"], "12")
        self.assertEqual(params["constraints[ids][1]"], "13")
        self.assertEqual(params["api.token"], "token")

    def test_differential_missing_token(self):
        client = FakeClient([])
        with self.assertRaises(ApiError):
            lookup_items(client, "differential", "freebsd", ["12"], None)
        self.assertEqual(client.calls, [])

    def test_github_single_exact(self):
        client = FakeClient([(gh(20, merged=True), {})])
        results = lookup_items(client, "github", "freebsd/freebsd-src", ["20"], None)
        self.assertEqual(results["20"].status, "merged")
        self.assertTrue(client.calls[0][0].endswith("/pulls/20"))

    def test_github_404(self):
        class Missing:
            def get(self, *args, **kwargs):
                raise ApiError("HTTP 404", status=404)
        self.assertEqual(lookup_items(Missing(), "github", "freebsd/freebsd-src", ["20"], None), {})

    def test_unsupported_scope_and_malformed_id(self):
        client = FakeClient([])
        for platform, scope, ids in [("github", "freebsd/private-repo", ["20"]),
                                     ("bugzilla", "freebsd", ["../20"])]:
            with self.assertRaises(ValueError):
                lookup_items(client, platform, scope, ids, None)
        self.assertEqual(client.calls, [])

class ReferenceSyncTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "index.sqlite"
        with Index(self.path) as db:
            db.upsert([
                item("github", "freebsd/freebsd-src", 1, title="one",
                     description="PR: 123456\nhttps://reviews.freebsd.org/D42"),
                item("github", "freebsd/freebsd-ports", 1, title="two",
                     description="PR: 123456\nhttps://github.com/freebsd/freebsd-src/pull/42"),
                item("github", "freebsd/freebsd-doc", 1, title="three",
                     description="PR: 123456\nhttps://github.com/freebsd/other/pull/42"),
            ])
            correlate(db)
    def tearDown(self):
        self.temp.cleanup()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--db", str(self.path), *args])
        return code, out.getvalue(), err.getvalue()

    def test_plan_deduplicates_and_prioritizes(self):
        with Index(self.path) as db:
            plan = plan_targets(db, limit=1)
        self.assertEqual(plan["selected"][0]["target_platform_id"], "123456")
        self.assertEqual(plan["selected"][0]["incoming"], 3)
        self.assertEqual(plan["unsupported"], 1)
        self.assertEqual(plan["unique"], 4)

    def test_dry_run_no_network_or_attempts(self):
        with patch("triage_index.cli.Client", side_effect=AssertionError("network not allowed")):
            code, out, _ = self.cli("sync", "--references", "--limit", "1", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("123456", out)
        with Index(self.path) as db:
            self.assertEqual(db.reference_fetches(), [])

    def test_single_pass_dedup_and_local_state(self):
        client = FakeClient([({"bugs": [dict(bz(123456), see_also=["https://reviews.freebsd.org/D99"])]}, {})])
        with Index(self.path) as db:
            db.update_local(1, internal_status="in-progress", internal_assignee="GenericRikka")
        with patch("triage_index.cli.Client", return_value=client):
            code, out, err = self.cli("sync", "--references", "--limit", "1")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(client.calls), 1)
        with Index(self.path) as db:
            self.assertEqual(len(db.items()), 4)
            self.assertEqual(db.get(1)["internal_assignee"], "GenericRikka")
            self.assertEqual(db.get(1)["internal_status"], "in-progress")
            self.assertEqual(len(db.relationships()), 3)
            self.assertTrue(any(r["target_platform_id"] == "99" and r["target_id"] is None for r in db.references()))
            self.assertEqual(db.reference_fetches()[0]["result"], "ok")

    def test_unavailable_cooldown(self):
        client = FakeClient([({"bugs": []}, {})])
        with patch("triage_index.cli.Client", return_value=client):
            self.assertEqual(self.cli("sync", "--references", "--platform", "bugzilla")[0], 0)
            code, out, _ = self.cli("sync", "--references", "--platform", "bugzilla")
        self.assertEqual(code, 0)
        self.assertEqual(len(client.calls), 1)
        self.assertIn("cooldown", out)
        with Index(self.path) as db:
            self.assertEqual(db.reference_fetches()[0]["result"], "unavailable")
            self.assertEqual(db.reference_fetches()[0]["attempt_count"], 1)

    def test_error_stops_platform_other_platform_continues(self):
        def fake_lookup(client, platform, scope, ids, token, comments=False):
            if platform == "bugzilla":
                raise ApiError("HTTP 429", status=429)
            if platform == "differential":
                return {ids[0]:item(platform, scope, ids[0], title="different")}
            return {ids[0]:item(platform, scope, ids[0], title="different")}
        with patch("triage_index.cli.Client", return_value=FakeClient([])), patch("triage_index.reference_sync.lookup_items", side_effect=fake_lookup):
            code, out, err = self.cli("sync", "--references")
        self.assertEqual(code, 1)
        self.assertIn("429", err)
        with Index(self.path) as db:
            self.assertEqual(len(db.items()), 5)
            self.assertEqual({r["result"] for r in db.reference_fetches()}, {"error","ok"})

    def test_batched_limit_and_platform_stop(self):
        with Index(self.path) as db:
            rows = [{"target_platform":"bugzilla","target_scope":"freebsd",
                     "target_platform_id":str(100+i)} for i in range(41)]
            rows.append({"target_platform":"github","target_scope":"freebsd/freebsd-src",
                         "target_platform_id":"42"})
            calls = []
            def lookup(client, platform, scope, ids, token, comments=False):
                calls.append((platform, list(ids)))
                if platform == "bugzilla" and len(calls) == 2:
                    raise ApiError("HTTP 429", status=429)
                return {n:item(platform,scope,n,title=f"target {n}") for n in ids}
            with patch("triage_index.reference_sync.lookup_items", side_effect=lookup):
                result = fetch_targets(db, FakeClient([]), rows, {})
            self.assertEqual([len(ids) for _,ids in calls], [20,20,1])
            self.assertEqual(result, {"attempted":41,"retrieved":21,"unavailable":0,"errors":20,"skipped":1})
            self.assertEqual(len(db.reference_fetches()),41)

    def test_cooldown_expires(self):
        with Index(self.path) as db:
            db.log_reference_fetch("bugzilla","freebsd","123456","unavailable")
            self.assertEqual(plan_targets(db,limit=1,platform="bugzilla")["selected"], [])
            with db.conn:
                db.conn.execute("UPDATE reference_fetches SET retry_after='2000-01-01T00:00:00Z'")
            self.assertEqual(plan_targets(db,limit=1,platform="bugzilla")["selected"][0]["target_platform_id"], "123456")

    def test_reject_date_filter_in_reference_mode(self):
        self.assertEqual(self.cli("sync","--references","--since","2026-01-01")[0], 1)
