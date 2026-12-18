import tempfile
import stat
import unittest
from pathlib import Path
from triage_index.model import Item
from triage_index.db import Index
from triage_index.correlate import correlate
from triage_index.sources import github_item, bugzilla_item, differential_item, github_items, bugzilla_items, differential_items
from triage_index.http import ApiError

def item(platform, scope, number, title="net/example: fix missing library", **kw):
    return Item(platform=platform, scope=scope, platform_id=str(number), title=title,
                url=f"https://example.invalid/{platform}/{scope}/{number}", status="open", **kw)

class StorageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Index(Path(self.temp.name) / "index.sqlite")
    def tearDown(self):
        self.db.close()
        self.temp.cleanup()
    def test_new_database_private_permissions(self):
        self.assertEqual(stat.S_IMODE(self.db.path.stat().st_mode), 0o600)
    def test_malformed_long_reference_does_not_break_correlation(self):
        a = item("bugzilla", "freebsd", 1, title="Example",
                 description="PR: " + ("9" * 5000) + "\nDifferential Revision: D123")
        self.db.upsert([a, item("differential", "freebsd", "123", title="Review")])
        correlate(self.db)
        self.assertEqual(len(self.db.references()), 1)
        self.assertEqual(self.db.references()[0]["target_platform_id"], "123")
    def test_stable_upsert(self):
        first = item("bugzilla", "freebsd", 44)
        self.db.upsert([first])
        n = self.db.items()[0]["id"]
        self.db.update_local(n, internal_status="in-progress", internal_assignee="GenericRikka", internal_notes="testing")
        second = item("bugzilla", "freebsd", 44, title="revised title")
        second.status = "Closed"
        self.db.upsert([second])
        row = self.db.items()[0]
        self.assertEqual((row["id"], row["status"], row["title"]), (n, "Closed", "revised title"))
        self.assertEqual((row["internal_status"], row["internal_assignee"], row["internal_notes"]), ("in-progress", "GenericRikka", "testing"))
    def test_metadata_refresh_retains_cached_public_comments(self):
        self.db.upsert([item("bugzilla", "freebsd", 44, description="Public comment")])
        self.db.upsert([item("bugzilla", "freebsd", 44)])
        self.assertEqual(self.db.items()[0]["description"], "Public comment")
    def test_repository_scope(self):
        self.db.upsert([item("github", "freebsd/freebsd-src", 42), item("github", "freebsd/freebsd-ports", 42)])
        self.assertEqual(len(self.db.items()), 2)
    def test_transaction_rollback(self):
        self.db.upsert([item("bugzilla", "freebsd", 1)])
        with self.assertRaises((ValueError, TypeError)):
            self.db.upsert([item("bugzilla", "freebsd", 2), object()])
        self.assertEqual(len(self.db.items()), 1)
    def test_unresolved_reference_and_review(self):
        a = item("github", "freebsd/freebsd-ports", 12, description="PR: 293765\nSee https://reviews.freebsd.org/D12345")
        self.db.upsert([a])
        correlate(self.db)
        self.assertEqual(len(self.db.references()), 2)
        self.assertEqual(len(self.db.relationships()), 0)
        self.db.upsert([item("bugzilla", "freebsd", 293765), item("differential", "freebsd", "12345")])
        correlate(self.db)
        rel = self.db.relationships()
        self.assertEqual(sum(r["relationship_type"] == "cross-link" for r in rel), 2)
        candid = next(r for r in rel if r["relationship_type"] == "possible-duplicate")
        self.db.review(candid["id"], -1)
        correlate(self.db)
        self.assertEqual(next(r for r in self.db.relationships(include_rejected=True) if r["id"] == candid["id"])["verified"], -1)
        self.assertNotIn(candid["id"], [r["id"] for r in self.db.relationships()])
    def test_local_github_shorthand_not_bugzilla(self):
        self.db.upsert([item("github", "freebsd/freebsd-ports", 1, title="first", description="Fixes #42; PR #42"),
                        item("github", "freebsd/freebsd-ports", 42, title="second"),
                        item("bugzilla", "freebsd", 42, title="third"),
                        item("github", "freebsd/freebsd-src", 42, title="fourth")])
        correlate(self.db)
        refs = self.db.references()
        self.assertEqual({(r["target_platform"], r["target_scope"], r["target_platform_id"]) for r in refs}, {("github", "freebsd/freebsd-ports", "42")})
    def test_duplicate_declaration(self):
        self.db.upsert([item("bugzilla", "freebsd", 1, title="one", declared_duplicate="2"),
                        item("bugzilla", "freebsd", 2, title="two")])
        correlate(self.db)
        self.assertEqual(self.db.relationships()[0]["relationship_type"], "duplicate")
    def test_no_generic_titles(self):
        self.db.upsert([item("bugzilla", "freebsd", 1, title="Fix build"), item("github", "freebsd/freebsd-src", 1, title="Fix build")])
        correlate(self.db)
        self.assertEqual(self.db.relationships(), [])

class FakeClient:
    def __init__(self, replies):
        self.replies = iter(replies); self.calls = []
    def get(self, url, params=None, headers=None):
        self.calls.append((url, params, headers))
        return next(self.replies)
    def post(self, url, data, headers=None):
        self.calls.append((url, data, headers))
        return next(self.replies)

def gh(n=2, merged=False):
    return {"number": n, "title": "test PR", "html_url": f"https://github.com/freebsd/freebsd-src/pull/{n}", "state": "closed" if merged else "open",
            "base": {"repo": {"private": False}}, "merged_at": "2026-12-17T01:00:00Z" if merged else None, "updated_at": "2026-12-18T00:00:00Z", "body": "PR: 123456"}
def bz(n=3, groups=None):
    return {"id": n, "summary": "test bug", "status": "In Progress", "groups": groups or [], "product": "Ports & Packages", "last_change_time": "2026-12-18T00:00:00Z"}
def diff(n=4, public=True):
    return {"id": n, "fields": {"title": "test revision", "status": {"value": "accepted", "name": "Accepted"}, "policy": {"view": "public" if public else "users"}, "dateModified": 1797552000}}

class SourceTest(unittest.TestCase):
    def test_native_statuses(self):
        self.assertEqual(github_item(gh(merged=True), "freebsd/freebsd-src").status, "merged")
        self.assertEqual(bugzilla_item(bz()).status, "In Progress")
        self.assertEqual(differential_item(diff()).status, "Accepted")
    def test_private_excluded(self):
        self.assertIsNone(bugzilla_item(bz(groups=["private"])))
        self.assertIsNone(differential_item(diff(public=False)))
        private = gh()
        private["base"]["repo"]["private"] = True
        self.assertIsNone(github_item(private, "freebsd/freebsd-src"))
        private.pop("base")
        self.assertIsNone(github_item(private, "freebsd/freebsd-src"))
    def test_bounded_github(self):
        c = FakeClient([([gh(1), gh(2)], {"Link": '<https://api.github.com/repos/freebsd/freebsd-src/pulls?page=2>; rel="next"'})])
        records = list(github_items(c, "freebsd/freebsd-src", None, 2, None))
        self.assertEqual(len(records), 2)
        self.assertEqual(len(c.calls), 1)
    def test_github_page_size_stable(self):
        c = FakeClient([([gh(i) for i in range(1,101)], {"Link": '<https://api.github.com/repos/freebsd/freebsd-src/pulls?page=2>; rel="next"'}),
                        ([gh(i) for i in range(101,201)], {})])
        result = list(github_items(c,"freebsd/freebsd-src",None,101,None))
        self.assertEqual(len(result),101)
        self.assertEqual(result[-1].platform_id,"101")
        self.assertEqual(c.calls[1][1]["per_page"],100)
    def test_bugzilla_pagination_and_private(self):
        c = FakeClient([({"bugs": [bz(i) for i in range(1, 101)]}, {}), ({"bugs": [bz(101, ["private"]), bz(102)]}, {})])
        rows = list(bugzilla_items(c, None, 102, None, False))
        self.assertEqual(len(rows), 101)
        self.assertEqual(c.calls[1][1]["offset"], 100)
    def test_bugzilla_comments_only_public(self):
        c = FakeClient([({"bugs":[bz(1)]},{}),
                        ({"bugs":{"1":{"comments":[{"text":"Public description", "is_private":False},
                        {"text":"Private description", "is_private":True},
                        {"text":"Unknown visibility"}]}}},{})])
        rows = list(bugzilla_items(c,None,1,None,True))
        self.assertEqual(rows[0].description,"Public description")
    def test_github_since(self):
        old = gh(2)
        old["updated_at"] = "2026-11-01T00:00:00Z"
        c = FakeClient([([gh(1),old],{})])
        rows = list(github_items(c,"freebsd/freebsd-src",None,10,"2026-12-01T00:00:00Z"))
        self.assertEqual([x.platform_id for x in rows],["1"])
    def test_conduit_cursor(self):
        c = FakeClient([({"result": {"data": [diff(1)], "cursor": {"after": "next"}}, "error_code": None}, {}),
                        ({"result": {"data": [diff(2)], "cursor": {"after": None}}, "error_code": None}, {})])
        rows = list(differential_items(c, "fake", 3, None))
        self.assertEqual(len(rows), 2)
        self.assertEqual(c.calls[1][1]["after"], "next")
        self.assertEqual(c.calls[0][1]["api.token"], "fake")
        self.assertEqual(c.calls[1][1]["limit"], c.calls[0][1]["limit"])
    def test_missing_conduit_token(self):
        with self.assertRaises(ApiError):
            list(differential_items(FakeClient([]), None, 10, None))
